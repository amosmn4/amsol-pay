import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from . import paystack
from .dispatch import process_dispatch
from .models import Dispatch, LedgerChange, PaymentIntent, Refund
from .services import apply_refund_result, reconcile_intent

logger = logging.getLogger(__name__)


@shared_task
def dispatch_events(limit=50):
    now = timezone.now()
    due = Dispatch.objects.filter(
        Q(status='pending', next_retry_at__lte=now) | Q(status='sending', locked_until__lte=now),
    ).order_by('created_at').values_list('pk', flat=True)[:limit]
    for dispatch_id in list(due):
        process_dispatch(dispatch_id)


@shared_task
def reconcile_intents(limit=100):
    now = timezone.now()
    stale = PaymentIntent.objects.filter(
        status__in=('created', 'pending'), created_at__lte=now - timedelta(minutes=10), created_at__gte=now - timedelta(days=7),
    ).order_by('created_at')[:limit]
    for intent in stale:
        reconcile_intent(intent)
    PaymentIntent.objects.filter(status__in=('created', 'pending'), created_at__lt=now - timedelta(days=7)).update(
        status='abandoned', provider_message='Expired without a confirmed payment.',
    )


@shared_task
def reconcile_refunds(limit=50):
    pending = Refund.objects.filter(status='pending', updated_at__lte=timezone.now() - timedelta(minutes=10)).exclude(provider_refund_id='')[:limit]
    for refund in pending:
        try:
            data = paystack.fetch_refund(refund.provider_refund_id)
        except paystack.PaystackError as error:
            logger.warning('Could not fetch refund %s: %s', refund.provider_refund_id, error)
            continue
        if data.get('status') in ('processed', 'failed'):
            apply_refund_result(refund.pk, data['status'], data, 'reconcile')


@shared_task
def prune_ledger_changes():
    cutoff = timezone.now() - timedelta(days=settings.PAY_LEDGER_CHANGE_RETENTION_DAYS)
    LedgerChange.objects.filter(acknowledged_at__lt=cutoff).delete()
