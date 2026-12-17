import hashlib
import hmac
import ipaddress
import socket
from datetime import timedelta
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import Dispatch, DispatchAttempt, PaymentEvent
from .security import canonical_json
from .services import event_history


def public_callback(url):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('The callback must be a public HTTPS URL.')
    addresses = socket.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(entry[4][0]).is_global for entry in addresses):
        raise ValueError('The callback host must resolve to public addresses.')


def card_summary(event):
    if not event.card_last4:
        return None
    return {'id': str(event.card_id) if event.card_id else None, 'brand': event.card_brand, 'last4': event.card_last4}


def callback_payload(dispatch):
    event = dispatch.event
    intent = event.intent
    refund = dispatch.refund
    return {
        'type': dispatch.kind, 'delivery_id': str(dispatch.pk), 'event_id': str(event.pk),
        'receipt': event.receipt, 'paybill': '', 'reference': event.reference, 'order_id': intent.order_id,
        'amount': str(event.amount), 'refunded_amount': str(event.refunded_amount), 'currency': event.currency,
        'channel': event.channel, 'provider': event.provider, 'direction': event.direction,
        'payment_status': event.payment_status, 'system': event.application.code,
        'payer_phone': '', 'payer_name': event.payer_name, 'payer_email': event.payer_email,
        'customer_ref': intent.customer.external_ref if intent.customer else None, 'card': card_summary(event),
        'transaction_at': event.transaction_at.isoformat() if event.transaction_at else None,
        'received_at': event.received_at.isoformat(), 'intent_id': str(intent.pk),
        'refund': {'id': str(refund.pk), 'amount': str(refund.amount), 'status': refund.status, 'reason': refund.reason} if refund else None,
        'metadata': event.metadata, 'order_metadata': intent.metadata,
    }


def sign(secret, timestamp, body):
    return hmac.new(secret.encode(), timestamp.encode() + b'.' + body, hashlib.sha256).hexdigest()


@transaction.atomic
def claim_dispatch(dispatch_id):
    dispatch = Dispatch.objects.select_for_update().get(pk=dispatch_id)
    now = timezone.now()
    if dispatch.status == 'sending' and dispatch.locked_until and dispatch.locked_until > now:
        return None
    if dispatch.status not in ('pending', 'sending') or (dispatch.next_retry_at and dispatch.next_retry_at > now):
        return None
    if dispatch.attempt_count >= dispatch.attempt_limit:
        dispatch.status = 'failed'
        dispatch.next_retry_at = None
        dispatch.save(update_fields=['status', 'next_retry_at'])
        return None
    dispatch.attempts.filter(completed_at=None).update(completed_at=now, error_message='Worker lease expired before completion.')
    dispatch.status = 'sending'
    dispatch.attempt_count += 1
    dispatch.locked_until = now + timedelta(minutes=2)
    dispatch.next_retry_at = None
    dispatch.save(update_fields=['status', 'attempt_count', 'locked_until', 'next_retry_at'])
    return DispatchAttempt.objects.create(dispatch=dispatch, number=dispatch.attempt_count)


@transaction.atomic
def finish_dispatch(attempt, success, error='', response_status=None, response_body=''):
    dispatch = Dispatch.objects.select_for_update().get(pk=attempt.dispatch_id)
    event = PaymentEvent.objects.select_for_update().get(pk=dispatch.event_id)
    if dispatch.attempt_count != attempt.number:
        return
    now = timezone.now()
    attempt.response_status = response_status
    attempt.response_body = (response_body or '')[:4096]
    attempt.error_message = error[:4096]
    attempt.completed_at = now
    attempt.save(update_fields=['response_status', 'response_body', 'error_message', 'completed_at'])
    dispatch.locked_until = None
    dispatch.last_error = error[:4096]
    dispatch.status = 'delivered' if success else 'pending' if dispatch.attempt_count < dispatch.attempt_limit else 'failed'
    dispatch.next_retry_at = now + timedelta(seconds=min(30 * 2 ** (dispatch.attempt_count - 1), 3600)) if dispatch.status == 'pending' else None
    dispatch.delivered_at = now if success else None
    dispatch.save(update_fields=['locked_until', 'last_error', 'status', 'next_retry_at', 'delivered_at'])
    if dispatch.kind == 'payment' and (success or dispatch.status == 'failed'):
        event.status = 'succeeded' if success else 'failed'
        event.error_message = error[:4096]
        event.processed_at = now
        event.save(update_fields=['status', 'error_message', 'processed_at'])
    event_history(event, 'dispatch_delivered' if success else 'dispatch_failed', {
        'kind': dispatch.kind, 'attempt': attempt.number, 'response_status': response_status, 'error': error[:500],
    })


def process_dispatch(dispatch_id):
    if not settings.PAY_DISPATCH_ENABLED:
        return
    attempt = claim_dispatch(dispatch_id)
    if not attempt:
        return
    dispatch = Dispatch.objects.select_related('event__application', 'event__intent__customer', 'refund').get(pk=attempt.dispatch_id)
    application = dispatch.event.application
    payload = callback_payload(dispatch)
    attempt.request_payload = {'destination': application.callback_url, 'body': payload}
    attempt.save(update_fields=['request_payload'])
    try:
        if not application.is_active:
            raise ValueError('The destination system is inactive.')
        public_callback(application.callback_url)
        timestamp = str(int(timezone.now().timestamp()))
        body = canonical_json(payload).encode('utf-8')
        idempotency = str(dispatch.event_id) if dispatch.kind == 'payment' else str(dispatch.pk)
        headers = {
            'Content-Type': 'application/json', 'X-AIMS-Event-ID': str(dispatch.event_id),
            'X-AIMS-Timestamp': timestamp, 'X-AIMS-Signature': sign(application.signing_secret, timestamp, body),
            'Idempotency-Key': idempotency, 'User-Agent': 'AmsolPay/1.0',
        }
        response = requests.post(application.callback_url, data=body, headers=headers, timeout=15, allow_redirects=False)
        success = 200 <= response.status_code < 300
        finish_dispatch(attempt, success, '' if success else f'Callback returned HTTP {response.status_code}', response.status_code, response.text)
    except Exception as error:
        finish_dispatch(attempt, False, str(error))
