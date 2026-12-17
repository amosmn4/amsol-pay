import json
import logging

from django.db import IntegrityError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema, extend_schema_view
from rest_framework import generics
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from . import paystack
from .auth import ApplicationKeyAuthentication, IsApplication
from .models import PaymentEvent, PaymentIntent, ProviderWebhook, SavedCard
from .schema import IDEMPOTENCY_HEADER, errors
from .security import client_ip, fingerprint, redact, webhook_source_allowed
from .serializers import (
    ChargeCreateSerializer, IntentCreateSerializer, PaymentEventSerializer, PaymentIntentSerializer,
    RefundCreateSerializer, RefundSerializer, SavedCardSerializer,
)
from .services import charge_saved_card, create_checkout_intent, process_webhook, reconcile_intent, record_history, request_refund

logger = logging.getLogger(__name__)


def idempotency_key(request):
    key = request.headers.get('Idempotency-Key', '').strip()
    if not key or len(key) > 128:
        raise ValidationError({'idempotency_key': 'Send an Idempotency-Key header of at most 128 characters.'})
    return key


class SystemView:
    authentication_classes = [ApplicationKeyAuthentication]
    permission_classes = [IsApplication]


@extend_schema_view(
    get=extend_schema(
        tags=['Payments'], summary='List intents', description='Your payment intents, newest first, 50 per page.',
        parameters=[OpenApiParameter('order_id', str, description='Only intents for this order.')], responses={200: PaymentIntentSerializer(many=True), **errors(401)},
    ),
    post=extend_schema(
        tags=['Payments'], summary='Start a card checkout',
        description=(
            'Creates an intent and initializes a Paystack checkout. Send the customer to `authorization_url`, or open the inline popup with `access_code`. '
            'Pass `customer_ref` and `save_card: true` to keep the card for later charges. The intent expires after the configured TTL (60 minutes by default).'
        ),
        parameters=[IDEMPOTENCY_HEADER], request=IntentCreateSerializer,
        responses={
            201: PaymentIntentSerializer, 200: OpenApiResponse(PaymentIntentSerializer, description='The same Idempotency-Key was used before. The original intent is returned.'),
            502: OpenApiResponse(PaymentIntentSerializer, description='Paystack refused the checkout. The intent is saved with status `failed` and `provider_message`.'),
            **errors(400, 401),
        },
    ),
)
class IntentListCreateView(SystemView, generics.ListAPIView):
    serializer_class = PaymentIntentSerializer

    def get_queryset(self):
        queryset = PaymentIntent.objects.filter(application=self.request.auth).select_related('customer')
        order_id = self.request.query_params.get('order_id')
        return queryset.filter(order_id=order_id) if order_id else queryset

    def post(self, request):
        key = idempotency_key(request)
        serializer = IntentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            intent, created = create_checkout_intent(request.auth, serializer.validated_data, key)
        except IntegrityError:
            raise ValidationError({'idempotency_key': 'A concurrent request used this key. Retry the request.'})
        status = 502 if intent.status == 'failed' and created else 201 if created else 200
        return Response(PaymentIntentSerializer(intent).data, status=status)


class IntentDetailView(SystemView, APIView):
    @extend_schema(
        tags=['Payments'], summary='Get an intent',
        parameters=[OpenApiParameter('refresh', OpenApiTypes.BOOL, description='When `true`, a pending intent is re-checked with Paystack first.')],
        responses={200: PaymentIntentSerializer, **errors(401, 404)},
    )
    def get(self, request, pk):
        intent = get_object_or_404(PaymentIntent.objects.select_related('customer'), pk=pk, application=request.auth)
        if request.query_params.get('refresh') in ('1', 'true'):
            intent = reconcile_intent(intent)
        return Response(PaymentIntentSerializer(intent).data)


class ChargeCreateView(SystemView, APIView):
    @extend_schema(
        tags=['Saved cards'], summary='Charge a saved card',
        description='Charges a card saved earlier without the customer present. A successful charge is recorded and delivered to your callback like any other payment.',
        parameters=[IDEMPOTENCY_HEADER], request=ChargeCreateSerializer,
        responses={
            201: PaymentIntentSerializer, 200: OpenApiResponse(PaymentIntentSerializer, description='The same Idempotency-Key was used before.'),
            402: OpenApiResponse(PaymentIntentSerializer, description='The card was declined or Paystack refused the charge. See `provider_message`.'),
            **errors(400, 401, 404),
        },
    )
    def post(self, request):
        key = idempotency_key(request)
        serializer = ChargeCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            intent, created = charge_saved_card(request.auth, serializer.validated_data, key)
        except IntegrityError:
            raise ValidationError({'idempotency_key': 'A concurrent request used this key. Retry the request.'})
        status = 402 if intent.status == 'failed' else 201 if created else 200
        return Response(PaymentIntentSerializer(intent).data, status=status)


@extend_schema_view(get=extend_schema(
    tags=['Ledger'], summary='List payments', description='Your confirmed payments with their refunds, newest first, 50 per page.',
    parameters=[
        OpenApiParameter('payment_status', str, enum=['succeeded', 'pending', 'failed', 'refunded']),
        OpenApiParameter('reference', str), OpenApiParameter('order_id', str),
    ],
    responses={200: PaymentEventSerializer(many=True), **errors(401)},
))
class EventListView(SystemView, generics.ListAPIView):
    serializer_class = PaymentEventSerializer

    def get_queryset(self):
        queryset = PaymentEvent.objects.filter(application=self.request.auth).select_related('intent').prefetch_related('refunds')
        for field in ('payment_status', 'reference'):
            value = self.request.query_params.get(field)
            if value:
                queryset = queryset.filter(**{field: value})
        order_id = self.request.query_params.get('order_id')
        return queryset.filter(intent__order_id=order_id) if order_id else queryset


class EventDetailView(SystemView, APIView):
    @extend_schema(tags=['Ledger'], summary='Get a payment', responses={200: PaymentEventSerializer, **errors(401, 404)})
    def get(self, request, pk):
        event = get_object_or_404(PaymentEvent.objects.select_related('intent').prefetch_related('refunds'), pk=pk, application=request.auth)
        return Response(PaymentEventSerializer(event).data)


class RefundCreateView(SystemView, APIView):
    @extend_schema(
        tags=['Ledger'], summary='Refund a payment',
        description='Refunds all of the remaining balance when `amount` is omitted, or part of it. The result is also delivered to your callback as a `refund` webhook.',
        parameters=[IDEMPOTENCY_HEADER], request=RefundCreateSerializer,
        responses={
            201: RefundSerializer, 200: OpenApiResponse(RefundSerializer, description='The same Idempotency-Key was used before.'),
            502: OpenApiResponse(RefundSerializer, description='Paystack refused the refund. It is saved with status `failed`.'),
            **errors(400, 401, 404),
        },
    )
    def post(self, request, pk):
        key = idempotency_key(request)
        serializer = RefundCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        refund, created = request_refund(pk, serializer.validated_data, key, f'system:{request.auth.code}', application=request.auth)
        status = 502 if refund.status == 'failed' and created else 201 if created else 200
        return Response(RefundSerializer(refund).data, status=status)


class CustomerCardsView(SystemView, APIView):
    @extend_schema(
        tags=['Saved cards'], summary="List a customer's cards",
        description='Active cards only. The authorization code never leaves Amsol Pay.', responses={200: SavedCardSerializer(many=True), **errors(401)},
    )
    def get(self, request, customer_ref):
        cards = SavedCard.objects.filter(application=request.auth, customer__external_ref=customer_ref, is_active=True).select_related('customer')
        return Response(SavedCardSerializer(cards, many=True).data)


def deactivate_card(card, actor):
    try:
        paystack.deactivate_authorization(card.authorization_code)
    except paystack.PaystackError as error:
        logger.warning('Paystack could not deactivate card %s: %s', card.pk, error)
    card.is_active = False
    card.save(update_fields=['is_active'])
    record_history('saved_card', card.pk, 'card_removed', {'system': card.application.code, 'last4': card.last4}, actor)


class CardDetailView(SystemView, APIView):
    @extend_schema(
        tags=['Saved cards'], summary='Remove a saved card', description='Deactivates the card here and at Paystack.',
        responses={204: OpenApiResponse(description='Removed.'), **errors(401, 404)},
    )
    def delete(self, request, pk):
        card = get_object_or_404(SavedCard.objects.select_related('application'), pk=pk, application=request.auth, is_active=True)
        deactivate_card(card, f'system:{request.auth.code}')
        return Response(status=204)


@csrf_exempt
@require_POST
def paystack_webhook(request):
    ip = client_ip(request)
    if not webhook_source_allowed(ip):
        return JsonResponse({'ok': False}, status=403)
    body = request.body
    if not paystack.signature_is_valid(body, request.headers.get('X-Paystack-Signature', '')):
        logger.warning('Rejected Paystack webhook with an invalid signature from %s', ip)
        return JsonResponse({'ok': False}, status=401)
    try:
        payload = json.loads(body)
        event_type = str(payload['event'])[:64]
        data = payload.get('data') or {}
    except (ValueError, KeyError, TypeError):
        return JsonResponse({'ok': False}, status=400)
    record, _ = ProviderWebhook.objects.get_or_create(fingerprint=fingerprint(body), defaults={
        'event_type': event_type, 'source_ip': ip, 'payload': redact(payload),
    })
    if record.processed:
        return JsonResponse({'ok': True})
    try:
        process_webhook(event_type, data if isinstance(data, dict) else {})
    except paystack.PaystackError as error:
        ProviderWebhook.objects.filter(pk=record.pk).update(error_message=str(error)[:2000])
        return JsonResponse({'ok': False}, status=503)
    except Exception as error:
        logger.exception('Paystack webhook %s failed', record.pk)
        ProviderWebhook.objects.filter(pk=record.pk).update(error_message=f'{error.__class__.__name__}: {error}'[:2000])
        return JsonResponse({'ok': False}, status=500)
    ProviderWebhook.objects.filter(pk=record.pk).update(processed=True, error_message='')
    return JsonResponse({'ok': True})
