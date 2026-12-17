import uuid

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.renderers import OpenApiJsonRenderer2
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from drf_spectacular.views import SpectacularAPIView
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .auth import OpsBridgeAuthentication
from .models import AuditLog, Dispatch, LedgerChange, PaymentApplication, PaymentEvent, SavedCard
from .schema import (
    AcknowledgedSerializer, AcknowledgeSerializer, ApplicationCreateEnvelopeSerializer, ApplicationUpdateEnvelopeSerializer,
    ApplicationWithCredentialsSerializer, CredentialsSerializer, EventActionEnvelopeSerializer, LedgerChangesSerializer,
    LedgerSnapshotSerializer, ReasonEnvelopeSerializer, errors,
)
from .security import create_credentials
from .serializers import OpsSavedCardSerializer, PaymentApplicationSerializer, RefundCreateSerializer
from .services import event_history, queue_dispatch, record_history, request_refund
from .views import deactivate_card

REASON = serializers.CharField(min_length=5, max_length=1000)


def iso(value):
    return value.isoformat() if value else None


def ledger_snapshot(event):
    intent = event.intent
    history = AuditLog.objects.filter(object_type='payment_event', object_id=str(event.pk))
    return {
        'id': str(event.pk), 'receipt': event.receipt, 'provider': event.provider, 'paybill': '',
        'reference': event.reference, 'amount': str(event.amount), 'refunded_amount': str(event.refunded_amount),
        'currency': event.currency, 'direction': event.direction, 'channel': event.channel,
        'payment_status': event.payment_status, 'status': event.status, 'destination': event.destination,
        'destination_name': event.destination_name, 'application': str(event.application_id),
        'application_code': event.application.code, 'payer_name': event.payer_name, 'payer_phone': '',
        'payer_email': event.payer_email, 'card_brand': event.card_brand, 'card_last4': event.card_last4,
        'requires_review': event.requires_review, 'error_message': event.error_message, 'metadata': event.metadata,
        'source': event.source, 'transaction_at': iso(event.transaction_at), 'received_at': iso(event.received_at),
        'processed_at': iso(event.processed_at), 'raw_payload': event.raw_payload,
        'intent_detail': {
            'id': str(intent.pk), 'order_id': intent.order_id, 'kind': intent.kind, 'amount': str(intent.amount),
            'currency': intent.currency, 'status': intent.status, 'customer_ref': intent.customer.external_ref if intent.customer else None,
            'created_at': iso(intent.created_at), 'expires_at': iso(intent.expires_at),
        },
        'refunds': [{
            'id': str(refund.pk), 'amount': str(refund.amount), 'reason': refund.reason, 'status': refund.status,
            'requested_by': refund.requested_by, 'created_at': iso(refund.created_at), 'updated_at': iso(refund.updated_at),
        } for refund in event.refunds.all()],
        'dispatches': [{
            'id': str(dispatch.pk), 'kind': dispatch.kind, 'status': dispatch.status, 'attempt_count': dispatch.attempt_count,
            'attempt_limit': dispatch.attempt_limit, 'last_error': dispatch.last_error, 'delivered_at': iso(dispatch.delivered_at),
            'attempts': [{
                'number': attempt.number, 'response_status': attempt.response_status, 'error_message': attempt.error_message,
                'started_at': iso(attempt.started_at), 'completed_at': iso(attempt.completed_at),
            } for attempt in dispatch.attempts.all()],
        } for dispatch in event.dispatches.all()],
        'notifications': [{'source': note.source, 'payload': note.payload, 'received_at': iso(note.received_at)} for note in event.notifications.all()],
        'history': [{'action': row.action, 'actor': row.actor, 'details': row.details, 'created_at': iso(row.created_at)} for row in history],
    }


def actor_label(request):
    actor = request.data.get('actor') if isinstance(request.data, dict) else None
    if isinstance(actor, dict):
        return f"ops:{actor.get('email') or actor.get('id') or 'unknown'}"[:255]
    return 'ops'


class OpsView(APIView):
    authentication_classes = [OpsBridgeAuthentication]
    permission_classes = [IsAuthenticated]


class OpsSchemaView(OpsView, SpectacularAPIView):
    renderer_classes = [OpenApiJsonRenderer2]

    @extend_schema(
        tags=['Amsol Ops bridge'], summary='OpenAPI schema', description='This document, as OpenAPI 3.1 JSON. Amsol Ops renders it in the Amsol Pay API docs tab.',
        responses={200: OpenApiResponse(OpenApiTypes.OBJECT), **errors(401)},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class OpsChangesView(OpsView):
    @extend_schema(
        tags=['Amsol Ops bridge'], summary='Read the ledger change feed',
        description='Up to 100 unacknowledged changes, oldest first, each with the full current snapshot of its payment.',
        responses={200: LedgerChangesSerializer, **errors(401)},
    )
    def get(self, request):
        rows = list(LedgerChange.objects.filter(acknowledged_at__isnull=True).order_by('id')[:100])
        events = PaymentEvent.objects.select_related('application', 'intent__customer').prefetch_related(
            'refunds', 'dispatches__attempts', 'notifications',
        ).in_bulk({row.event_id for row in rows})
        snapshots = {event_id: ledger_snapshot(event) for event_id, event in events.items()}
        return Response({'source': 'amsol-pay', 'changes': [
            {'sequence': str(row.pk), 'event_id': str(row.event_id), 'snapshot': snapshots[row.event_id]} for row in rows
        ]})

    @extend_schema(
        tags=['Amsol Ops bridge'], summary='Acknowledge changes', request=AcknowledgeSerializer,
        responses={200: AcknowledgedSerializer, **errors(400, 401)},
    )
    def post(self, request):
        ids = serializers.ListField(child=serializers.IntegerField(min_value=1), max_length=100).run_validation(request.data.get('acknowledged'))
        count = LedgerChange.objects.filter(pk__in=ids, acknowledged_at__isnull=True).update(acknowledged_at=timezone.now())
        return Response({'acknowledged': count})


class OpsApplicationsView(OpsView):
    @extend_schema(tags=['Amsol Ops bridge'], summary='List systems', responses={200: PaymentApplicationSerializer(many=True), **errors(401)})
    def get(self, request):
        return Response(PaymentApplicationSerializer(PaymentApplication.objects.all(), many=True).data)

    @extend_schema(
        tags=['Amsol Ops bridge'], summary='Register a system',
        description='Creates the system and returns its API key and signing secret. They are shown only in this response.',
        request=ApplicationCreateEnvelopeSerializer, responses={201: ApplicationWithCredentialsSerializer, **errors(400, 401)},
    )
    @transaction.atomic
    def post(self, request):
        serializer = PaymentApplicationSerializer(data=request.data.get('data', {}))
        serializer.is_valid(raise_exception=True)
        api_key, digest, secret = create_credentials()
        application = serializer.save(api_key_hash=digest, signing_secret=secret)
        record_history('payment_application', application.pk, 'application_created', {'code': application.code}, actor_label(request))
        return Response({**serializer.data, 'api_key': api_key, 'signing_secret': secret}, status=201)


class OpsApplicationView(OpsView):
    @extend_schema(
        tags=['Amsol Ops bridge'], summary='Update a system', request=ApplicationUpdateEnvelopeSerializer,
        responses={200: PaymentApplicationSerializer, **errors(400, 401, 404)},
    )
    @transaction.atomic
    def patch(self, request, pk):
        application = get_object_or_404(PaymentApplication.objects.select_for_update(), pk=pk)
        serializer = PaymentApplicationSerializer(application, data=request.data.get('data', {}), partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        record_history('payment_application', pk, 'application_updated', serializer.data, actor_label(request))
        return Response(serializer.data)

    @extend_schema(
        tags=['Amsol Ops bridge'], summary='Rotate system credentials', operation_id='aims_applications_rotate_credentials',
        description='Issues a new API key and signing secret. The old ones stop working at once.',
        request=None, responses={200: CredentialsSerializer, **errors(401, 404)},
    )
    @transaction.atomic
    def post(self, request, pk):
        application = get_object_or_404(PaymentApplication.objects.select_for_update(), pk=pk)
        api_key, digest, secret = create_credentials()
        application.api_key_hash, application.signing_secret = digest, secret
        application.save(update_fields=['api_key_hash', 'signing_secret', 'updated_at'])
        record_history('payment_application', pk, 'application_keys_rotated', {}, actor_label(request))
        return Response({'api_key': api_key, 'signing_secret': secret})


class OpsEventActionView(OpsView):
    @extend_schema(
        tags=['Amsol Ops bridge'], summary='Act on a payment',
        description=(
            '`retry` replays deliveries that used up their attempts. `release` delivers a payment held as `unallocated`. '
            '`resolve` clears the review flag. `refund` refunds all or part of the payment through Paystack. '
            'Returns the updated ledger snapshot.'
        ),
        parameters=[OpenApiParameter('action', str, OpenApiParameter.PATH, enum=['retry', 'release', 'resolve', 'refund'])],
        request=EventActionEnvelopeSerializer, responses={200: LedgerSnapshotSerializer, **errors(400, 401, 404)},
    )
    def post(self, request, pk, action):
        data = request.data.get('data', {}) if isinstance(request.data, dict) else {}
        actor = actor_label(request)
        if action == 'refund':
            serializer = RefundCreateSerializer(data=data)
            serializer.is_valid(raise_exception=True)
            key = str(data.get('idempotency_key') or uuid.uuid4())[:128]
            request_refund(pk, serializer.validated_data, key, actor)
        elif action in ('retry', 'release', 'resolve'):
            reason = REASON.run_validation(data.get('reason'))
            with transaction.atomic():
                event = get_object_or_404(PaymentEvent.objects.select_for_update(), pk=pk)
                getattr(self, action)(event)
                event_history(event, 'ops_' + action, {'reason': reason}, actor)
        else:
            raise ValidationError('Unsupported payment action.')
        event = PaymentEvent.objects.select_related('application', 'intent__customer').get(pk=pk)
        return Response(ledger_snapshot(event))

    def retry(self, event):
        failed = Dispatch.objects.select_for_update().filter(event=event, status='failed')
        if not failed.exists():
            raise ValidationError('Only exhausted deliveries can be replayed.')
        for dispatch in failed:
            dispatch.status = 'pending'
            dispatch.next_retry_at = timezone.now()
            dispatch.attempt_limit = dispatch.attempt_count + settings.PAY_MAX_ATTEMPTS
            dispatch.save(update_fields=['status', 'next_retry_at', 'attempt_limit'])
        if event.status == 'failed':
            event.status = 'pending'
            event.save(update_fields=['status'])

    def release(self, event):
        if event.status != 'unallocated':
            raise ValidationError('Only payments held for review can be released.')
        event.status = 'pending'
        event.requires_review = False
        event.save(update_fields=['status', 'requires_review'])
        queue_dispatch(event)

    def resolve(self, event):
        if event.status == 'unallocated':
            raise ValidationError('Release or refund a held payment instead.')
        event.requires_review = False
        event.save(update_fields=['requires_review'])


class OpsCardsView(OpsView):
    @extend_schema(
        tags=['Amsol Ops bridge'], summary='Search saved cards', description='Up to 100 cards across all systems, newest first.',
        parameters=[
            OpenApiParameter('application', OpenApiTypes.UUID, description='Only cards of this system.'),
            OpenApiParameter('search', str, description='Exact last four digits or customer reference, or part of the email.'),
        ],
        responses={200: OpsSavedCardSerializer(many=True), **errors(401)},
    )
    def get(self, request):
        cards = SavedCard.objects.select_related('application', 'customer')
        application = request.query_params.get('application')
        if application:
            cards = cards.filter(application_id=application)
        search = str(request.query_params.get('search', '')).strip()
        if search:
            cards = cards.filter(Q(last4=search) | Q(email__icontains=search) | Q(customer__external_ref=search))
        return Response(OpsSavedCardSerializer(cards[:100], many=True).data)


class OpsCardDeactivateView(OpsView):
    @extend_schema(
        tags=['Amsol Ops bridge'], summary='Remove a saved card', description='Deactivates the card here and at Paystack.',
        request=ReasonEnvelopeSerializer, responses={200: OpsSavedCardSerializer, **errors(400, 401, 404)},
    )
    def post(self, request, pk):
        card = get_object_or_404(SavedCard.objects.select_related('application', 'customer'), pk=pk, is_active=True)
        REASON.run_validation((request.data.get('data') or {}).get('reason'))
        deactivate_card(card, actor_label(request))
        return Response(OpsSavedCardSerializer(card).data)
