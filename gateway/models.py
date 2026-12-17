import uuid

from django.db import models
from django.db.models import Q
from encrypted_model_fields.fields import EncryptedCharField


class PaymentApplication(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100)
    code = models.SlugField(max_length=50, unique=True)
    reference_prefix = models.CharField(max_length=8, unique=True)
    callback_url = models.URLField(max_length=500)
    api_key_hash = models.CharField(max_length=64, unique=True, editable=False)
    signing_secret = EncryptedCharField(max_length=255)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.code


class Customer(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(PaymentApplication, on_delete=models.PROTECT, related_name='customers')
    external_ref = models.CharField(max_length=128)
    email = models.EmailField(max_length=254)
    paystack_customer_code = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['application', 'external_ref'], name='pay_unique_customer_ref')]


class SavedCard(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(PaymentApplication, on_delete=models.PROTECT, related_name='cards')
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, related_name='cards')
    authorization_code = EncryptedCharField(max_length=255)
    signature = models.CharField(max_length=128)
    email = models.EmailField(max_length=254)
    brand = models.CharField(max_length=32, blank=True)
    card_type = models.CharField(max_length=32, blank=True)
    bank = models.CharField(max_length=100, blank=True)
    country_code = models.CharField(max_length=4, blank=True)
    last4 = models.CharField(max_length=4)
    exp_month = models.CharField(max_length=2, blank=True)
    exp_year = models.CharField(max_length=4, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['customer', 'signature'], name='pay_unique_card_signature')]


class PaymentIntent(models.Model):
    KINDS = [('checkout', 'Checkout'), ('saved_card', 'Saved card')]
    STATUSES = [('created', 'Created'), ('pending', 'Pending'), ('succeeded', 'Succeeded'), ('failed', 'Failed'), ('abandoned', 'Abandoned')]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    application = models.ForeignKey(PaymentApplication, on_delete=models.PROTECT, related_name='intents')
    idempotency_key = models.CharField(max_length=128)
    order_id = models.CharField(max_length=128)
    reference = models.CharField(max_length=64, unique=True)
    kind = models.CharField(max_length=12, choices=KINDS, default='checkout')
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3, default='KES')
    email = models.EmailField(max_length=254)
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT, null=True, blank=True, related_name='intents')
    card = models.ForeignKey(SavedCard, on_delete=models.PROTECT, null=True, blank=True, related_name='intents')
    save_card = models.BooleanField(default=False)
    return_url = models.URLField(max_length=500, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=10, choices=STATUSES, default='created')
    authorization_url = models.URLField(max_length=500, blank=True)
    access_code = models.CharField(max_length=128, blank=True)
    provider_message = models.CharField(max_length=500, blank=True)
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['application', 'idempotency_key'], name='pay_unique_intent_key')]
        indexes = [models.Index(fields=['status', 'created_at'])]


class PaymentEvent(models.Model):
    STATUSES = [('unallocated', 'Held for review'), ('pending', 'Pending delivery'), ('succeeded', 'Delivered'), ('failed', 'Delivery failed')]
    PAYMENT_STATUSES = [('succeeded', 'Succeeded'), ('pending', 'Pending'), ('failed', 'Failed'), ('refunded', 'Refunded')]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    receipt = models.CharField(max_length=64, unique=True)
    provider = models.CharField(max_length=20, default='paystack')
    channel = models.CharField(max_length=10, default='card')
    reference = models.CharField(max_length=64)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    refunded_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    currency = models.CharField(max_length=3, default='KES')
    direction = models.CharField(max_length=3, default='in')
    payment_status = models.CharField(max_length=12, choices=PAYMENT_STATUSES, default='succeeded')
    destination = models.CharField(max_length=12, default='external')
    destination_name = models.CharField(max_length=100)
    application = models.ForeignKey(PaymentApplication, on_delete=models.PROTECT, related_name='events')
    intent = models.OneToOneField(PaymentIntent, on_delete=models.PROTECT, related_name='payment_event')
    card = models.ForeignKey(SavedCard, on_delete=models.SET_NULL, null=True, blank=True, related_name='events')
    payer_email = models.EmailField(max_length=254, blank=True)
    payer_name = models.CharField(max_length=255, blank=True)
    card_brand = models.CharField(max_length=32, blank=True)
    card_last4 = models.CharField(max_length=4, blank=True)
    transaction_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    source = models.CharField(max_length=20)
    raw_payload = models.JSONField(default=dict)
    metadata = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=12, choices=STATUSES, default='pending')
    requires_review = models.BooleanField(default=False)
    error_message = models.TextField(blank=True)

    class Meta:
        ordering = ['-received_at', '-id']
        indexes = [models.Index(fields=['status']), models.Index(fields=['application', 'received_at'])]


class Refund(models.Model):
    STATUSES = [('requested', 'Requested'), ('pending', 'Pending'), ('processed', 'Processed'), ('failed', 'Failed')]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event = models.ForeignKey(PaymentEvent, on_delete=models.PROTECT, related_name='refunds')
    idempotency_key = models.CharField(max_length=128)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    reason = models.CharField(max_length=500)
    requested_by = models.CharField(max_length=255)
    status = models.CharField(max_length=10, choices=STATUSES, default='requested')
    provider_refund_id = models.CharField(max_length=64, blank=True, db_index=True)
    provider_message = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['created_at']
        constraints = [models.UniqueConstraint(fields=['event', 'idempotency_key'], name='pay_unique_refund_key')]


class ProviderWebhook(models.Model):
    fingerprint = models.CharField(max_length=64, unique=True)
    event_type = models.CharField(max_length=64)
    source_ip = models.CharField(max_length=64, blank=True)
    payload = models.JSONField(default=dict)
    processed = models.BooleanField(default=False)
    error_message = models.TextField(blank=True)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-received_at']


class NotificationRecord(models.Model):
    event = models.ForeignKey(PaymentEvent, on_delete=models.PROTECT, related_name='notifications')
    source = models.CharField(max_length=20)
    fingerprint = models.CharField(max_length=64)
    payload = models.JSONField(default=dict)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['received_at']
        constraints = [models.UniqueConstraint(fields=['event', 'source', 'fingerprint'], name='pay_unique_notification')]


class Dispatch(models.Model):
    KINDS = [('payment', 'Payment'), ('refund', 'Refund')]
    STATUSES = [('pending', 'Pending'), ('sending', 'Sending'), ('delivered', 'Delivered'), ('failed', 'Failed')]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event = models.ForeignKey(PaymentEvent, on_delete=models.PROTECT, related_name='dispatches')
    kind = models.CharField(max_length=10, choices=KINDS, default='payment')
    refund = models.ForeignKey(Refund, on_delete=models.PROTECT, null=True, blank=True, related_name='dispatches')
    status = models.CharField(max_length=10, choices=STATUSES, default='pending')
    attempt_count = models.PositiveIntegerField(default=0)
    attempt_limit = models.PositiveIntegerField(default=8)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    locked_until = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']
        indexes = [models.Index(fields=['status', 'next_retry_at'])]
        constraints = [
            models.UniqueConstraint(fields=['event'], condition=Q(kind='payment'), name='pay_unique_payment_dispatch'),
            models.UniqueConstraint(fields=['refund', 'kind'], condition=Q(refund__isnull=False), name='pay_unique_refund_dispatch'),
        ]


class DispatchAttempt(models.Model):
    dispatch = models.ForeignKey(Dispatch, on_delete=models.CASCADE, related_name='attempts')
    number = models.PositiveIntegerField()
    request_payload = models.JSONField(default=dict)
    response_status = models.PositiveIntegerField(null=True, blank=True)
    response_body = models.TextField(blank=True)
    error_message = models.TextField(blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['number']
        constraints = [models.UniqueConstraint(fields=['dispatch', 'number'], name='pay_unique_attempt_number')]


class AuditLog(models.Model):
    actor = models.CharField(max_length=255, blank=True)
    action = models.CharField(max_length=64)
    object_type = models.CharField(max_length=32)
    object_id = models.CharField(max_length=64)
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']
        indexes = [models.Index(fields=['object_type', 'object_id'])]


class LedgerChange(models.Model):
    event = models.ForeignKey(PaymentEvent, on_delete=models.CASCADE, related_name='ledger_changes')
    created_at = models.DateTimeField(auto_now_add=True)
    acknowledged_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        ordering = ['id']
