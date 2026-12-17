import ipaddress
from decimal import Decimal
from urllib.parse import urlsplit

from django.conf import settings
from rest_framework import serializers
from rest_framework.validators import UniqueValidator

from .models import PaymentApplication, PaymentEvent, PaymentIntent, Refund, SavedCard
from .security import canonical_json

CURRENCIES = ['KES', 'USD', 'NGN', 'GHS', 'ZAR']


def validate_public_https(value):
    parsed = urlsplit(value)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.fragment:
        raise serializers.ValidationError('Use a public HTTPS URL without credentials or fragments.')
    host = parsed.hostname.lower()
    if host == 'localhost' or host.endswith(('.localhost', '.local', '.internal')):
        raise serializers.ValidationError('Use a public host.')
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address and not address.is_global:
        raise serializers.ValidationError('Use a public host.')
    return value


def validate_return_url(value):
    if not value:
        return value
    if settings.PAY_ALLOW_INSECURE_URLS and urlsplit(value).scheme in ('http', 'https'):
        return value
    return validate_public_https(value)


def validate_metadata(value):
    if len(canonical_json(value)) > 4000:
        raise serializers.ValidationError('Metadata must be under 4000 characters.')
    return value


class PaymentApplicationSerializer(serializers.ModelSerializer):
    reference_prefix = serializers.RegexField(r'^[A-Z][A-Z0-9]{1,6}-$', max_length=8, validators=[UniqueValidator(queryset=PaymentApplication.objects.all())])
    callback_url = serializers.URLField(max_length=500, validators=[validate_public_https])

    class Meta:
        model = PaymentApplication
        fields = ['id', 'name', 'code', 'reference_prefix', 'callback_url', 'is_active', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate(self, attrs):
        if self.instance:
            for field in ('code', 'reference_prefix'):
                if field in attrs and attrs[field] != getattr(self.instance, field):
                    raise serializers.ValidationError({field: 'Register a new system to change its code or prefix.'})
        return attrs


class IntentCreateSerializer(serializers.Serializer):
    order_id = serializers.CharField(max_length=128)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal('1.00'))
    currency = serializers.ChoiceField(choices=CURRENCIES, default='KES')
    email = serializers.EmailField(max_length=254)
    customer_ref = serializers.CharField(max_length=128, required=False)
    save_card = serializers.BooleanField(default=False)
    return_url = serializers.URLField(max_length=500, required=False, allow_blank=True, default='', validators=[validate_return_url])
    metadata = serializers.DictField(required=False, default=dict, validators=[validate_metadata])


class ChargeCreateSerializer(serializers.Serializer):
    order_id = serializers.CharField(max_length=128)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal('1.00'))
    currency = serializers.ChoiceField(choices=CURRENCIES, default='KES')
    card_id = serializers.UUIDField()
    customer_ref = serializers.CharField(max_length=128, required=False)
    metadata = serializers.DictField(required=False, default=dict, validators=[validate_metadata])


class RefundCreateSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal('0.01'), required=False)
    reason = serializers.CharField(min_length=5, max_length=500)


class SavedCardSerializer(serializers.ModelSerializer):
    customer_ref = serializers.CharField(source='customer.external_ref', read_only=True)

    class Meta:
        model = SavedCard
        fields = ['id', 'customer_ref', 'brand', 'card_type', 'bank', 'country_code', 'last4', 'exp_month', 'exp_year', 'is_active', 'created_at', 'last_used_at']


class OpsSavedCardSerializer(SavedCardSerializer):
    system = serializers.CharField(source='application.code', read_only=True)

    class Meta(SavedCardSerializer.Meta):
        fields = SavedCardSerializer.Meta.fields + ['system', 'email']


class PaymentIntentSerializer(serializers.ModelSerializer):
    customer_ref = serializers.SerializerMethodField()
    payment_event_id = serializers.SerializerMethodField()

    class Meta:
        model = PaymentIntent
        fields = ['id', 'order_id', 'reference', 'kind', 'amount', 'currency', 'email', 'customer_ref', 'card', 'save_card', 'return_url', 'metadata', 'status', 'authorization_url', 'access_code', 'provider_message', 'expires_at', 'created_at', 'payment_event_id']

    def get_customer_ref(self, obj) -> str | None:
        return obj.customer.external_ref if obj.customer else None

    def get_payment_event_id(self, obj) -> str | None:
        try:
            return str(obj.payment_event.pk)
        except PaymentEvent.DoesNotExist:
            return None


class RefundSerializer(serializers.ModelSerializer):
    class Meta:
        model = Refund
        fields = ['id', 'amount', 'reason', 'status', 'requested_by', 'provider_message', 'created_at', 'updated_at']


class PaymentEventSerializer(serializers.ModelSerializer):
    order_id = serializers.CharField(source='intent.order_id', read_only=True)
    refunds = RefundSerializer(many=True, read_only=True)

    class Meta:
        model = PaymentEvent
        fields = ['id', 'receipt', 'provider', 'channel', 'reference', 'order_id', 'amount', 'refunded_amount', 'currency', 'direction', 'payment_status', 'status', 'payer_email', 'payer_name', 'card', 'card_brand', 'card_last4', 'intent', 'transaction_at', 'received_at', 'processed_at', 'requires_review', 'metadata', 'refunds']
