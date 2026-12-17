from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import AuditLog, Dispatch, DispatchAttempt, LedgerChange, NotificationRecord, PaymentEvent, Refund


@receiver(post_save, sender=PaymentEvent)
@receiver(post_save, sender=Refund)
@receiver(post_save, sender=Dispatch)
@receiver(post_save, sender=DispatchAttempt)
@receiver(post_save, sender=NotificationRecord)
@receiver(post_save, sender=AuditLog)
def track_ledger_change(sender, instance, raw=False, **kwargs):
    if raw:
        return
    if sender is PaymentEvent:
        event_id = instance.pk
    elif sender is DispatchAttempt:
        event_id = instance.dispatch.event_id
    elif sender is AuditLog:
        event_id = instance.object_id if instance.object_type == 'payment_event' else None
    else:
        event_id = instance.event_id
    if event_id:
        LedgerChange.objects.create(event_id=event_id)
