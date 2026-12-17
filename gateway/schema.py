from drf_spectacular.extensions import OpenApiAuthenticationExtension
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, OpenApiWebhook, extend_schema
from rest_framework import serializers

from .serializers import CURRENCIES, PaymentApplicationSerializer, RefundCreateSerializer


class ApplicationKeyScheme(OpenApiAuthenticationExtension):
    target_class = 'gateway.auth.ApplicationKeyAuthentication'
    name = 'ApiKey'

    def get_security_definition(self, auto_schema):
        return {
            'type': 'apiKey', 'in': 'header', 'name': 'Authorization',
            'description': 'Send `Authorization: Api-Key <key>`. The key is issued once when Amsol Ops registers the system.',
        }


class OpsBridgeScheme(OpenApiAuthenticationExtension):
    target_class = 'gateway.auth.OpsBridgeAuthentication'
    name = 'AimsKey'

    def get_security_definition(self, auto_schema):
        return {
            'type': 'apiKey', 'in': 'header', 'name': 'Authorization',
            'description': 'Send `Authorization: Aims-Key <OPS_BRIDGE_KEY>`. Only the Amsol Ops server holds this key.',
        }


IDEMPOTENCY_HEADER = OpenApiParameter(
    'Idempotency-Key', OpenApiTypes.STR, OpenApiParameter.HEADER, required=True,
    description='Unique per operation, at most 128 characters. Repeating it returns the original result. Reusing it with different details returns 400.',
)


class ErrorDetailSerializer(serializers.Serializer):
    detail = serializers.CharField()


ERRORS = {
    400: OpenApiResponse(OpenApiTypes.OBJECT, description='Validation failed. The body maps each field, or `non_field_errors`, to a list of messages, or carries a single `detail`.'),
    401: OpenApiResponse(ErrorDetailSerializer, description='Missing or invalid credentials.'),
    403: OpenApiResponse(ErrorDetailSerializer, description='The credentials are valid but not allowed here.'),
    404: OpenApiResponse(ErrorDetailSerializer, description='Not found, or it belongs to another system.'),
}


def errors(*codes):
    return {code: ERRORS[code] for code in codes}


class ActorSerializer(serializers.Serializer):
    id = serializers.CharField(required=False)
    email = serializers.EmailField(required=False)


class OpsEnvelopeSerializer(serializers.Serializer):
    actor = ActorSerializer(required=False, help_text='The Amsol Ops user making the change. Recorded in the audit history.')


class ApplicationCreateEnvelopeSerializer(OpsEnvelopeSerializer):
    data = PaymentApplicationSerializer()


class ApplicationUpdateEnvelopeSerializer(OpsEnvelopeSerializer):
    data = PaymentApplicationSerializer(partial=True, help_text='Only the fields to change. `code` and `reference_prefix` cannot change.')


class CredentialsSerializer(serializers.Serializer):
    api_key = serializers.CharField(help_text='Shown once. Store it in the system as its Amsol Pay API key.')
    signing_secret = serializers.CharField(help_text='Shown once. The system uses it to verify webhook signatures.')


class ApplicationWithCredentialsSerializer(PaymentApplicationSerializer, CredentialsSerializer):
    class Meta(PaymentApplicationSerializer.Meta):
        fields = PaymentApplicationSerializer.Meta.fields + ['api_key', 'signing_secret']


class ReasonSerializer(serializers.Serializer):
    reason = serializers.CharField(min_length=5, max_length=1000)


class ReasonEnvelopeSerializer(OpsEnvelopeSerializer):
    data = ReasonSerializer()


class EventActionDataSerializer(RefundCreateSerializer):
    reason = serializers.CharField(min_length=5, max_length=1000, help_text='Required for every action. Refund reasons are limited to 500 characters.')
    idempotency_key = serializers.CharField(max_length=128, required=False, help_text='Refund only. Generated when omitted.')


class EventActionEnvelopeSerializer(OpsEnvelopeSerializer):
    data = EventActionDataSerializer()


class AcknowledgeSerializer(serializers.Serializer):
    acknowledged = serializers.ListField(child=serializers.IntegerField(min_value=1), max_length=100, help_text='The `sequence` values to mark as read.')


class AcknowledgedSerializer(serializers.Serializer):
    acknowledged = serializers.IntegerField(help_text='How many changes were newly acknowledged.')


class SnapshotIntentSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    order_id = serializers.CharField()
    kind = serializers.ChoiceField(choices=['checkout', 'saved_card'])
    amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    currency = serializers.CharField()
    status = serializers.ChoiceField(choices=['created', 'pending', 'succeeded', 'failed', 'abandoned'])
    customer_ref = serializers.CharField(allow_null=True)
    created_at = serializers.DateTimeField()
    expires_at = serializers.DateTimeField()


class SnapshotRefundSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    reason = serializers.CharField()
    status = serializers.ChoiceField(choices=['requested', 'pending', 'processed', 'failed'])
    requested_by = serializers.CharField()
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()


class SnapshotAttemptSerializer(serializers.Serializer):
    number = serializers.IntegerField()
    response_status = serializers.IntegerField(allow_null=True)
    error_message = serializers.CharField()
    started_at = serializers.DateTimeField()
    completed_at = serializers.DateTimeField(allow_null=True)


class SnapshotDispatchSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    kind = serializers.ChoiceField(choices=['payment', 'refund'])
    status = serializers.ChoiceField(choices=['pending', 'sending', 'delivered', 'failed'])
    attempt_count = serializers.IntegerField()
    attempt_limit = serializers.IntegerField()
    last_error = serializers.CharField()
    delivered_at = serializers.DateTimeField(allow_null=True)
    attempts = SnapshotAttemptSerializer(many=True)


class SnapshotNotificationSerializer(serializers.Serializer):
    source = serializers.CharField(help_text='webhook, reconcile, charge or refund_api')
    payload = serializers.DictField(help_text='The provider data, with authorization and access codes redacted.')
    received_at = serializers.DateTimeField()


class SnapshotHistorySerializer(serializers.Serializer):
    action = serializers.CharField()
    actor = serializers.CharField()
    details = serializers.DictField()
    created_at = serializers.DateTimeField()


class LedgerSnapshotSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    receipt = serializers.CharField(help_text='The Paystack transaction ID.')
    provider = serializers.CharField()
    paybill = serializers.CharField(help_text='Always empty. Kept so the M-Pesa and card feeds share one format.')
    reference = serializers.CharField()
    amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    refunded_amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    currency = serializers.CharField()
    direction = serializers.CharField()
    channel = serializers.CharField()
    payment_status = serializers.ChoiceField(choices=['succeeded', 'pending', 'failed', 'refunded'])
    status = serializers.ChoiceField(choices=['unallocated', 'pending', 'succeeded', 'failed'], help_text='Delivery status to the owning system.')
    destination = serializers.CharField()
    destination_name = serializers.CharField()
    application = serializers.UUIDField()
    application_code = serializers.CharField()
    payer_name = serializers.CharField()
    payer_phone = serializers.CharField(help_text='Always empty for cards.')
    payer_email = serializers.CharField()
    card_brand = serializers.CharField()
    card_last4 = serializers.CharField()
    requires_review = serializers.BooleanField()
    error_message = serializers.CharField()
    metadata = serializers.DictField(help_text='Review flags such as `intent_amount_mismatch`, `intent_expired` and `dispute`.')
    source = serializers.CharField()
    transaction_at = serializers.DateTimeField(allow_null=True)
    received_at = serializers.DateTimeField()
    processed_at = serializers.DateTimeField(allow_null=True)
    raw_payload = serializers.DictField()
    intent_detail = SnapshotIntentSerializer()
    refunds = SnapshotRefundSerializer(many=True)
    dispatches = SnapshotDispatchSerializer(many=True)
    notifications = SnapshotNotificationSerializer(many=True)
    history = SnapshotHistorySerializer(many=True)


class LedgerChangeSerializer(serializers.Serializer):
    sequence = serializers.CharField(help_text='Send it back in `acknowledged` once stored.')
    event_id = serializers.UUIDField()
    snapshot = LedgerSnapshotSerializer()


class LedgerChangesSerializer(serializers.Serializer):
    source = serializers.CharField(default='amsol-pay')
    changes = LedgerChangeSerializer(many=True)


class CallbackCardSerializer(serializers.Serializer):
    id = serializers.UUIDField(allow_null=True)
    brand = serializers.CharField()
    last4 = serializers.CharField()


class CallbackRefundSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    status = serializers.ChoiceField(choices=['processed', 'failed'])
    reason = serializers.CharField()


class SystemCallbackSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=['payment', 'refund'])
    delivery_id = serializers.UUIDField()
    event_id = serializers.UUIDField()
    receipt = serializers.CharField()
    paybill = serializers.CharField(help_text='Always empty for cards.')
    reference = serializers.CharField()
    order_id = serializers.CharField()
    amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    refunded_amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    currency = serializers.ChoiceField(choices=CURRENCIES)
    channel = serializers.CharField()
    provider = serializers.CharField()
    direction = serializers.CharField()
    payment_status = serializers.ChoiceField(choices=['succeeded', 'pending', 'failed', 'refunded'])
    system = serializers.CharField()
    payer_phone = serializers.CharField()
    payer_name = serializers.CharField()
    payer_email = serializers.CharField()
    customer_ref = serializers.CharField(allow_null=True)
    card = CallbackCardSerializer(allow_null=True)
    transaction_at = serializers.DateTimeField(allow_null=True)
    received_at = serializers.DateTimeField()
    intent_id = serializers.UUIDField()
    refund = CallbackRefundSerializer(allow_null=True)
    metadata = serializers.DictField()
    order_metadata = serializers.DictField(help_text='The metadata the system sent when it created the intent.')


system_payment_callback = OpenApiWebhook(
    name='SystemCallback',
    decorator=extend_schema(
        summary='Payment or refund delivered to a system',
        description=(
            'Amsol Pay POSTs this to the system\'s `callback_url` with the headers `X-AIMS-Event-ID`, `X-AIMS-Timestamp`, '
            '`X-AIMS-Signature` and `Idempotency-Key`. Reply with any 2xx status once it is stored.'
        ),
        request=SystemCallbackSerializer,
        responses={200: OpenApiResponse(description='Accepted. Any 2xx status counts as delivered.')},
    ),
)


def add_provider_webhook(result, generator, request, public):
    result['paths']['/api/v1/webhooks/paystack/'] = {'post': {
        'operationId': 'webhooks_paystack_create',
        'summary': 'Receive a Paystack event',
        'description': (
            'Called by Paystack only. The request must come from a listed Paystack address and carry a valid '
            '`X-Paystack-Signature` (HMAC-SHA512 of the raw body with the Paystack secret key). `charge.success` is '
            're-verified with Paystack before anything is recorded. `refund.processed`, `refund.failed` and '
            '`charge.dispute.create` are also handled. A repeated body is acknowledged without being processed again.'
        ),
        'tags': ['Provider webhooks'],
        'security': [],
        'parameters': [{'name': 'X-Paystack-Signature', 'in': 'header', 'required': True, 'schema': {'type': 'string'}}],
        'requestBody': {'required': True, 'content': {'application/json': {'schema': {
            'type': 'object', 'required': ['event', 'data'],
            'properties': {'event': {'type': 'string', 'example': 'charge.success'}, 'data': {'type': 'object'}},
        }}}},
        'responses': {
            '200': {'description': 'Processed, ignored or already processed. Body: `{"ok": true}`.'},
            '400': {'description': 'The body is not a Paystack event.'},
            '401': {'description': 'The signature is missing or wrong.'},
            '403': {'description': 'The source address is not a Paystack address.'},
            '500': {'description': 'Processing failed. Paystack retries.'},
            '503': {'description': 'Paystack could not confirm the transaction. Paystack retries.'},
        },
    }}
    return result
