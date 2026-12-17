import logging
import secrets
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import NotFound, ValidationError

from . import paystack
from .models import AuditLog, Customer, Dispatch, NotificationRecord, PaymentApplication, PaymentEvent, PaymentIntent, Refund, SavedCard
from .security import fingerprint, redact

logger = logging.getLogger(__name__)

REFERENCE_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
INTENT_FIELDS = ('order_id', 'amount', 'currency', 'email', 'save_card', 'return_url', 'metadata')
CHARGE_FIELDS = ('order_id', 'amount', 'currency', 'metadata')


def record_history(object_type, object_id, action, details=None, actor=''):
    return AuditLog.objects.create(actor=actor or '', action=action, object_type=object_type, object_id=str(object_id), details=details or {})


def event_history(event, action, details=None, actor=''):
    return record_history('payment_event', event.pk, action, details, actor)


def record_notification(event, source, payload):
    return NotificationRecord.objects.get_or_create(event=event, source=source, fingerprint=fingerprint(payload), defaults={'payload': payload})[0]


def queue_dispatch(event, kind='payment', refund=None):
    return Dispatch.objects.get_or_create(event=event, kind=kind, refund=refund, defaults={
        'next_retry_at': timezone.now(), 'attempt_limit': settings.PAY_MAX_ATTEMPTS,
    })[0]


def new_reference(application):
    for _ in range(10):
        reference = application.reference_prefix + ''.join(secrets.choice(REFERENCE_ALPHABET) for _ in range(16))
        if not PaymentIntent.objects.filter(reference=reference).exists():
            return reference
    raise ValidationError('A payment reference could not be allocated. Try again.')


def provider_metadata(intent):
    return {'intent_id': str(intent.pk), 'system': intent.application.code, 'order_id': intent.order_id}


def ensure_same_request(existing, data, fields, extra=None):
    mismatched = [field for field in fields if field in data and getattr(existing, field) != data[field]]
    if mismatched or (extra and any(extra.values())):
        raise ValidationError({'idempotency_key': 'This key was already used with different payment details.'})
    return existing


def upsert_customer(application, external_ref, email):
    if not external_ref:
        return None
    customer, created = Customer.objects.get_or_create(application=application, external_ref=external_ref, defaults={'email': email})
    if not created and customer.email != email:
        customer.email = email
        customer.save(update_fields=['email', 'updated_at'])
    return customer


def create_checkout_intent(application, data, idempotency_key):
    with transaction.atomic():
        application = PaymentApplication.objects.select_for_update().get(pk=application.pk)
        existing = application.intents.select_related('customer').filter(idempotency_key=idempotency_key).first()
        if existing:
            customer_ref = existing.customer.external_ref if existing.customer else None
            ensure_same_request(existing, data, INTENT_FIELDS, {'customer_ref': data.get('customer_ref', customer_ref) != customer_ref})
            return existing, False
        customer = upsert_customer(application, data.get('customer_ref'), data['email'])
        if data.get('save_card') and not customer:
            raise ValidationError({'customer_ref': 'A customer reference is required to save a card.'})
        intent = PaymentIntent.objects.create(
            application=application, idempotency_key=idempotency_key, order_id=data['order_id'],
            reference=new_reference(application), kind='checkout', amount=data['amount'], currency=data['currency'],
            email=data['email'], customer=customer, save_card=data.get('save_card', False),
            return_url=data.get('return_url', ''), metadata=data.get('metadata', {}),
            expires_at=timezone.now() + timedelta(minutes=settings.PAY_INTENT_TTL_MINUTES),
        )
    try:
        result = paystack.initialize(intent.email, intent.amount, intent.currency, intent.reference, intent.return_url, provider_metadata(intent))
    except paystack.PaystackError as error:
        PaymentIntent.objects.filter(pk=intent.pk).update(status='failed', provider_message=str(error)[:500])
        record_history('payment_intent', intent.pk, 'provider_initialize_failed', {'message': str(error)[:500]})
        intent.refresh_from_db()
        return intent, True
    PaymentIntent.objects.filter(pk=intent.pk, status='created').update(
        status='pending', authorization_url=str(result.get('authorization_url') or '')[:500], access_code=str(result.get('access_code') or '')[:128],
    )
    intent.refresh_from_db()
    return intent, True


def charge_saved_card(application, data, idempotency_key):
    with transaction.atomic():
        application = PaymentApplication.objects.select_for_update().get(pk=application.pk)
        existing = application.intents.filter(idempotency_key=idempotency_key).first()
        if existing:
            ensure_same_request(existing, data, CHARGE_FIELDS, {'card_id': existing.card_id != data['card_id']})
            return existing, False
        card = SavedCard.objects.select_related('customer').filter(pk=data['card_id'], application=application, is_active=True).first()
        if not card or (data.get('customer_ref') and card.customer.external_ref != data['customer_ref']):
            raise NotFound('The saved card was not found for this customer.')
        intent = PaymentIntent.objects.create(
            application=application, idempotency_key=idempotency_key, order_id=data['order_id'],
            reference=new_reference(application), kind='saved_card', amount=data['amount'], currency=data['currency'],
            email=card.email, customer=card.customer, card=card, metadata=data.get('metadata', {}),
            expires_at=timezone.now() + timedelta(minutes=settings.PAY_INTENT_TTL_MINUTES),
        )
    try:
        result = paystack.charge_authorization(card.email, intent.amount, intent.currency, card.authorization_code, intent.reference, provider_metadata(intent))
    except paystack.PaystackError as error:
        PaymentIntent.objects.filter(pk=intent.pk).update(status='failed', provider_message=str(error)[:500])
        record_history('payment_intent', intent.pk, 'provider_charge_failed', {'message': str(error)[:500]})
        intent.refresh_from_db()
        return intent, True
    outcome = result.get('status')
    if outcome == 'success':
        apply_transaction(result, 'charge')
    elif outcome == 'failed':
        PaymentIntent.objects.filter(pk=intent.pk).update(status='failed', provider_message=str(result.get('gateway_response') or 'Declined')[:500])
    else:
        PaymentIntent.objects.filter(pk=intent.pk, status='created').update(status='pending', provider_message=str(result.get('gateway_response') or outcome or '')[:500])
    intent.refresh_from_db()
    return intent, True


def save_card(intent, authorization, customer_data):
    defaults = {
        'authorization_code': authorization['authorization_code'], 'email': customer_data.get('email') or intent.email,
        'brand': str(authorization.get('brand') or '')[:32], 'card_type': str(authorization.get('card_type') or '').strip()[:32],
        'bank': str(authorization.get('bank') or '')[:100], 'country_code': str(authorization.get('country_code') or '')[:4],
        'last4': str(authorization.get('last4') or '')[:4], 'exp_month': str(authorization.get('exp_month') or '')[:2],
        'exp_year': str(authorization.get('exp_year') or '')[:4], 'is_active': True,
    }
    card, created = SavedCard.objects.get_or_create(customer=intent.customer, signature=str(authorization['signature'])[:128], defaults={**defaults, 'application': intent.application})
    if not created:
        for field, value in defaults.items():
            setattr(card, field, value)
        card.save()
    code = str(customer_data.get('customer_code') or '')[:64]
    if code and intent.customer.paystack_customer_code != code:
        intent.customer.paystack_customer_code = code
        intent.customer.save(update_fields=['paystack_customer_code', 'updated_at'])
    record_history('saved_card', card.pk, 'card_saved' if created else 'card_refreshed', {'system': intent.application.code, 'last4': card.last4, 'brand': card.brand})
    return card


def mark_unpaid(intent, outcome, message):
    if intent.status not in ('created', 'pending'):
        return
    if outcome == 'failed' and intent.kind == 'saved_card' or intent.expires_at < timezone.now():
        intent.status = 'failed' if outcome == 'failed' else 'abandoned'
    intent.provider_message = str(message or outcome)[:500]
    intent.save(update_fields=['status', 'provider_message', 'updated_at'])


@transaction.atomic
def apply_transaction(data, source):
    intent = PaymentIntent.objects.select_for_update().select_related('application', 'customer', 'card').filter(reference=str(data.get('reference') or '')).first()
    if not intent:
        return None
    outcome = data.get('status')
    if outcome != 'success':
        if outcome in ('failed', 'abandoned', 'reversed'):
            mark_unpaid(intent, outcome, data.get('gateway_response'))
        return None
    receipt = str(data.get('id') or '')
    if not receipt:
        raise ValidationError('The Paystack transaction ID is missing.')
    payload = redact(data)
    existing = PaymentEvent.objects.filter(receipt=receipt).first() or PaymentEvent.objects.filter(intent=intent).first()
    if existing:
        record_notification(existing, source, payload)
        return existing
    authorization = data.get('authorization') or {}
    customer_data = data.get('customer') or {}
    card = intent.card
    if intent.save_card and intent.customer and authorization.get('reusable') and authorization.get('authorization_code') and authorization.get('signature'):
        card = save_card(intent, authorization, customer_data)
    amount = paystack.from_subunits(data.get('amount') or 0)
    currency = str(data.get('currency') or '').upper()
    flags = {}
    if amount != intent.amount or currency != intent.currency:
        flags['intent_amount_mismatch'] = True
    if intent.status in ('failed', 'abandoned') or intent.expires_at < timezone.now():
        flags['intent_expired'] = True
    held = bool(flags.get('intent_amount_mismatch'))
    paid_at = data.get('paid_at') or data.get('paidAt') or data.get('transaction_date')
    event = PaymentEvent.objects.create(
        receipt=receipt, reference=intent.reference, amount=amount, currency=currency or intent.currency,
        application=intent.application, destination_name=intent.application.name, intent=intent, card=card,
        payer_email=str(customer_data.get('email') or intent.email)[:254],
        payer_name=' '.join(filter(None, (customer_data.get('first_name'), customer_data.get('last_name'))))[:255],
        card_brand=str(authorization.get('brand') or '')[:32], card_last4=str(authorization.get('last4') or '')[:4],
        transaction_at=parse_datetime(str(paid_at)) if paid_at else None, source=source, raw_payload=payload,
        metadata=flags, status='unallocated' if held else 'pending', requires_review=held,
        error_message='The paid amount or currency differs from the payment intent. Review before release.' if held else '',
    )
    intent.status = 'succeeded'
    intent.provider_message = str(data.get('gateway_response') or '')[:500]
    intent.save(update_fields=['status', 'provider_message', 'updated_at'])
    if card and card.pk == intent.card_id:
        SavedCard.objects.filter(pk=card.pk).update(last_used_at=timezone.now())
    record_notification(event, source, payload)
    event_history(event, 'payment_received', {'system': intent.application.code, 'source': source, **flags})
    if event.status == 'pending':
        queue_dispatch(event)
    return event


def reconcile_intent(intent):
    if intent.status not in ('created', 'pending'):
        return intent
    try:
        data = paystack.verify(intent.reference)
    except paystack.PaystackError as error:
        if error.status_code in (400, 404) and intent.expires_at < timezone.now():
            PaymentIntent.objects.filter(pk=intent.pk, status__in=('created', 'pending')).update(status='abandoned', provider_message='Not found at Paystack after expiry.')
        else:
            logger.warning('Could not verify intent %s: %s', intent.reference, error)
        intent.refresh_from_db()
        return intent
    if str(data.get('reference')) == intent.reference:
        apply_transaction(data, 'reconcile')
    intent.refresh_from_db()
    return intent


def refundable_amount(event):
    reserved = event.refunds.filter(status__in=('requested', 'pending')).aggregate(total=Sum('amount'))['total'] or Decimal('0')
    return event.amount - event.refunded_amount - reserved


def request_refund(event_id, data, idempotency_key, actor, application=None):
    with transaction.atomic():
        event = get_object_or_404(PaymentEvent.objects.select_for_update(), pk=event_id)
        if application and event.application_id != application.pk:
            raise NotFound('Payment not found.')
        existing = event.refunds.filter(idempotency_key=idempotency_key).first()
        if existing:
            if ('amount' in data and data['amount'] != existing.amount) or data['reason'] != existing.reason:
                raise ValidationError({'idempotency_key': 'This key was already used with different refund details.'})
            return existing, False
        if event.payment_status != 'succeeded':
            raise ValidationError('Only successful payments can be refunded.')
        available = refundable_amount(event)
        amount = data.get('amount') or available
        if amount <= 0 or amount > available:
            raise ValidationError({'amount': f'The refundable balance is {available}.'})
        refund = Refund.objects.create(event=event, idempotency_key=idempotency_key, amount=amount, reason=data['reason'], requested_by=actor)
        event_history(event, 'refund_requested', {'refund': str(refund.pk), 'amount': str(amount), 'reason': data['reason']}, actor)
    try:
        result = paystack.create_refund(event.receipt, refund.amount, refund.reason)
    except paystack.PaystackError as error:
        Refund.objects.filter(pk=refund.pk).update(status='failed', provider_message=str(error)[:500])
        event_history(event, 'refund_rejected', {'refund': str(refund.pk), 'message': str(error)[:500]}, actor)
        refund.refresh_from_db()
        return refund, True
    Refund.objects.filter(pk=refund.pk, status='requested').update(
        status='pending', provider_refund_id=str(result.get('id') or '')[:64], provider_message=str(result.get('status') or '')[:500],
    )
    if result.get('status') == 'processed':
        apply_refund_result(refund.pk, 'processed', result, 'refund_api')
    refund.refresh_from_db()
    return refund, True


@transaction.atomic
def apply_refund_result(refund_id, outcome, data, source):
    refund = Refund.objects.select_for_update().get(pk=refund_id)
    if refund.status in ('processed', 'failed'):
        return refund
    event = PaymentEvent.objects.select_for_update().get(pk=refund.event_id)
    refund.status = outcome
    refund.provider_message = str(data.get('status') or outcome)[:500]
    if not refund.provider_refund_id and data.get('id'):
        refund.provider_refund_id = str(data['id'])[:64]
    refund.save(update_fields=['status', 'provider_message', 'provider_refund_id', 'updated_at'])
    if outcome == 'processed':
        event.refunded_amount += refund.amount
        if event.refunded_amount >= event.amount:
            event.payment_status = 'refunded'
        event.save(update_fields=['refunded_amount', 'payment_status'])
    record_notification(event, source, redact(data))
    event_history(event, 'refund_' + outcome, {'refund': str(refund.pk), 'amount': str(refund.amount)})
    queue_dispatch(event, 'refund', refund)
    return refund


def find_refund(data):
    provider_id = str(data.get('id') or '')
    if provider_id:
        refund = Refund.objects.filter(provider_refund_id=provider_id).first()
        if refund:
            return refund
    transaction_data = data.get('transaction') if isinstance(data.get('transaction'), dict) else {}
    reference = data.get('transaction_reference') or transaction_data.get('reference')
    receipt = transaction_data.get('id')
    events = PaymentEvent.objects.filter(receipt=str(receipt)) if receipt else PaymentEvent.objects.filter(reference=str(reference or ''))
    candidates = Refund.objects.filter(event__in=events, status__in=('requested', 'pending'))
    if data.get('amount') is not None:
        candidates = candidates.filter(amount=paystack.from_subunits(data['amount']))
    return candidates.order_by('created_at').first()


@transaction.atomic
def flag_dispute(data):
    transaction_data = data.get('transaction') if isinstance(data.get('transaction'), dict) else {}
    event = PaymentEvent.objects.select_for_update().filter(receipt=str(transaction_data.get('id') or '')).first()
    if not event:
        return None
    event.requires_review = True
    event.metadata = {**event.metadata, 'dispute': {'id': str(data.get('id') or ''), 'status': str(data.get('status') or ''), 'reason': str(data.get('category') or '')}}
    event.save(update_fields=['requires_review', 'metadata'])
    event_history(event, 'dispute_opened', event.metadata['dispute'])
    return event


def process_webhook(event_type, data):
    if event_type == 'charge.success':
        reference = str(data.get('reference') or '')
        verified = paystack.verify(reference)
        if str(verified.get('reference')) != reference:
            raise ValidationError('Verified transaction reference does not match the webhook.')
        return apply_transaction(verified, 'webhook')
    if event_type in ('refund.processed', 'refund.failed'):
        refund = find_refund(data)
        return apply_refund_result(refund.pk, event_type.split('.')[1], data, 'webhook') if refund else None
    if event_type == 'charge.dispute.create':
        return flag_dispute(data)
    return None
