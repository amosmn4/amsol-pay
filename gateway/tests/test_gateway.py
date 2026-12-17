import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

from django.conf import settings
from django.db import connection
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from gateway.models import Dispatch, LedgerChange, PaymentApplication, PaymentEvent, PaymentIntent, ProviderWebhook, Refund, SavedCard
from gateway.paystack import PaystackError
from gateway.security import create_credentials
from gateway.services import apply_transaction, create_checkout_intent
from gateway.tasks import dispatch_events, reconcile_intents

PAYSTACK_IP = '52.31.139.75'
INIT = {'authorization_url': 'https://checkout.paystack.com/abc123', 'access_code': 'abc123', 'reference': 'x'}


def make_application(code='amsol-jobs', prefix='AJ-'):
    api_key, digest, secret = create_credentials()
    application = PaymentApplication.objects.create(
        name=code.replace('-', ' ').title(), code=code, reference_prefix=prefix,
        callback_url=f'https://{code}.example.com/payments/webhook', api_key_hash=digest, signing_secret=secret,
    )
    return application, api_key, secret


def transaction_data(intent, **changes):
    data = {
        'id': 4099260516, 'status': 'success', 'reference': intent.reference, 'amount': int(intent.amount * 100),
        'currency': intent.currency, 'paid_at': '2026-12-02T10:00:00.000Z', 'gateway_response': 'Approved',
        'customer': {'email': intent.email, 'customer_code': 'CUS_test', 'first_name': 'Jane', 'last_name': 'Wanjiru'},
        'authorization': {
            'authorization_code': 'AUTH_supersecret', 'signature': 'SIG_card_1', 'reusable': True, 'brand': 'visa',
            'last4': '4081', 'exp_month': '12', 'exp_year': '2030', 'bank': 'TEST BANK', 'card_type': 'visa ', 'country_code': 'KE',
        },
    }
    return {**data, **changes}


class GatewayTestCase(TestCase):
    def setUp(self):
        self.application, self.api_key, self.secret = make_application()
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f'Api-Key {self.api_key}')

    def intent(self, **changes):
        data = {'order_id': 'TOP-1', 'amount': Decimal('1500.00'), 'currency': 'KES', 'email': 'employer@example.com', 'metadata': {}, **changes}
        with patch('gateway.paystack.initialize', return_value=INIT):
            return create_checkout_intent(self.application, data, 'key-' + data['order_id'])[0]

    def webhook(self, event, data, ip=PAYSTACK_IP, signature=None):
        body = json.dumps({'event': event, 'data': data}).encode()
        signature = signature or hmac.new(settings.PAYSTACK_SECRET_KEY.encode(), body, hashlib.sha512).hexdigest()
        return APIClient().post('/api/v1/webhooks/paystack/', data=body, content_type='application/json', HTTP_X_PAYSTACK_SIGNATURE=signature, REMOTE_ADDR=ip)

    def paid_event(self, **changes):
        intent = self.intent(**changes)
        return apply_transaction(transaction_data(intent), 'webhook')

    def ops_client(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Aims-Key {settings.OPS_BRIDGE_KEY}')
        return client


class IntentTests(GatewayTestCase):
    body = {'order_id': 'TOP-9', 'amount': '2500', 'email': 'employer@example.com', 'return_url': 'https://amsoljobs.africa/employer/billing'}

    def test_requires_api_key_and_idempotency_key(self):
        self.assertIn(APIClient().post('/api/v1/intents/', self.body, format='json').status_code, (401, 403))
        self.assertEqual(self.client.post('/api/v1/intents/', self.body, format='json').status_code, 400)

    @patch('gateway.paystack.initialize', return_value=INIT)
    def test_initializes_card_checkout_once_per_idempotency_key(self, initialize):
        first = self.client.post('/api/v1/intents/', self.body, format='json', HTTP_IDEMPOTENCY_KEY='topup-9')
        self.assertEqual(first.status_code, 201, first.data)
        self.assertTrue(first.data['reference'].startswith('AJ-'))
        self.assertEqual((first.data['authorization_url'], first.data['status']), (INIT['authorization_url'], 'pending'))
        replay = self.client.post('/api/v1/intents/', self.body, format='json', HTTP_IDEMPOTENCY_KEY='topup-9')
        self.assertEqual((replay.status_code, replay.data['id']), (200, first.data['id']))
        changed = self.client.post('/api/v1/intents/', {**self.body, 'amount': '3000'}, format='json', HTTP_IDEMPOTENCY_KEY='topup-9')
        self.assertEqual(changed.status_code, 400)
        initialize.assert_called_once()
        args = initialize.call_args[0]
        self.assertEqual((args[0], args[1], args[2], args[5]['system']), ('employer@example.com', Decimal('2500.00'), 'KES', 'amsol-jobs'))

    @patch('gateway.paystack.initialize', side_effect=PaystackError('Invalid key', 401))
    def test_provider_failure_is_reported_and_recorded(self, initialize):
        response = self.client.post('/api/v1/intents/', self.body, format='json', HTTP_IDEMPOTENCY_KEY='topup-10')
        self.assertEqual(response.status_code, 502)
        self.assertEqual(PaymentIntent.objects.get().status, 'failed')

    def test_rejects_insecure_return_url_and_saving_without_customer(self):
        bad = self.client.post('/api/v1/intents/', {**self.body, 'return_url': 'http://10.0.0.5/x'}, format='json', HTTP_IDEMPOTENCY_KEY='a')
        self.assertEqual(bad.status_code, 400)
        with patch('gateway.paystack.initialize', return_value=INIT):
            unsaved = self.client.post('/api/v1/intents/', {**self.body, 'save_card': True}, format='json', HTTP_IDEMPOTENCY_KEY='b')
        self.assertEqual(unsaved.status_code, 400)


class WebhookTests(GatewayTestCase):
    def test_rejects_unsigned_or_foreign_requests(self):
        intent = self.intent()
        self.assertEqual(self.webhook('charge.success', {'reference': intent.reference}, signature='bad').status_code, 401)
        self.assertEqual(self.webhook('charge.success', {'reference': intent.reference}, ip='203.0.113.7').status_code, 403)
        self.assertFalse(PaymentEvent.objects.exists())

    def test_charge_is_verified_recorded_once_and_queued_for_delivery(self):
        intent = self.intent()
        with patch('gateway.paystack.verify', return_value=transaction_data(intent)) as verify:
            self.assertEqual(self.webhook('charge.success', {'reference': intent.reference, 'id': 1}).status_code, 200)
            self.assertEqual(self.webhook('charge.success', {'reference': intent.reference, 'id': 1}).status_code, 200)
            self.assertEqual(self.webhook('charge.success', {'reference': intent.reference, 'id': 1, 'retry': True}).status_code, 200)
        self.assertEqual(verify.call_count, 2)
        event = PaymentEvent.objects.get()
        intent.refresh_from_db()
        self.assertEqual((event.amount, event.status, event.card_last4, intent.status), (Decimal('1500.00'), 'pending', '4081', 'succeeded'))
        self.assertEqual(Dispatch.objects.filter(event=event, kind='payment').count(), 1)
        self.assertEqual(event.raw_payload['authorization']['authorization_code'], '[redacted]')
        self.assertNotIn('AUTH_supersecret', json.dumps(ProviderWebhook.objects.first().payload))

    def test_webhook_body_alone_never_creates_a_payment(self):
        intent = self.intent()
        with patch('gateway.paystack.verify', return_value=transaction_data(intent, status='abandoned')):
            self.webhook('charge.success', {'reference': intent.reference, 'amount': 150000, 'status': 'success'})
        self.assertFalse(PaymentEvent.objects.exists())
        intent.refresh_from_db()
        self.assertEqual(intent.status, 'pending')

    def test_provider_outage_asks_paystack_to_retry(self):
        intent = self.intent()
        with patch('gateway.paystack.verify', side_effect=PaystackError('timeout')):
            self.assertEqual(self.webhook('charge.success', {'reference': intent.reference}).status_code, 503)
        self.assertFalse(ProviderWebhook.objects.get().processed)

    def test_amount_mismatch_is_held_until_released(self):
        intent = self.intent()
        event = apply_transaction(transaction_data(intent, amount=100000), 'webhook')
        self.assertEqual((event.status, event.requires_review), ('unallocated', True))
        self.assertFalse(Dispatch.objects.exists())
        response = self.ops_client().post(f'/api/v1/aims/events/{event.pk}/release/', {'data': {'reason': 'Customer confirmed partial'}, 'actor': {'email': 'ops@amsol.africa'}}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(Dispatch.objects.filter(event=event, kind='payment').exists())

    def test_dispute_flags_payment_for_review(self):
        event = self.paid_event()
        self.webhook('charge.dispute.create', {'id': 77, 'status': 'awaiting-merchant-feedback', 'transaction': {'id': int(event.receipt)}})
        event.refresh_from_db()
        self.assertTrue(event.requires_review)
        self.assertEqual(event.metadata['dispute']['id'], '77')


class SavedCardTests(GatewayTestCase):
    def card(self):
        intent = self.intent(order_id='TOP-C', customer_ref='emp-1', save_card=True)
        apply_transaction(transaction_data(intent, id=500), 'webhook')
        return SavedCard.objects.get()

    def test_card_is_saved_only_on_request_and_its_code_never_leaves(self):
        self.paid_event(order_id='TOP-A')
        self.assertFalse(SavedCard.objects.exists())
        card = self.card()
        self.assertEqual((card.last4, card.customer.external_ref, card.authorization_code), ('4081', 'emp-1', 'AUTH_supersecret'))
        with connection.cursor() as cursor:
            cursor.execute('SELECT authorization_code FROM gateway_savedcard')
            self.assertNotIn('AUTH_supersecret', cursor.fetchone()[0])
        listed = self.client.get('/api/v1/customers/emp-1/cards/')
        self.assertEqual(listed.data[0]['last4'], '4081')
        self.assertNotIn('AUTH_supersecret', json.dumps(listed.data))
        self.assertNotIn('AUTH_supersecret', json.dumps(self.ops_client().get('/api/v1/aims/changes/').data))

    def test_saved_card_charge_records_payment(self):
        card = self.card()

        def charge(email, amount, currency, code, reference, metadata):
            return transaction_data(PaymentIntent.objects.get(reference=reference), id=501)

        with patch('gateway.paystack.charge_authorization', side_effect=charge) as charge_mock:
            response = self.client.post('/api/v1/charges/', {'order_id': 'UNL-1', 'amount': '500', 'card_id': str(card.pk), 'customer_ref': 'emp-1'}, format='json', HTTP_IDEMPOTENCY_KEY='unl-1')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['status'], 'succeeded')
        self.assertEqual(charge_mock.call_args[0][3], 'AUTH_supersecret')
        event = PaymentEvent.objects.get(receipt='501')
        self.assertEqual((event.card, event.amount), (card, Decimal('500.00')))

    def test_declined_or_foreign_cards_are_refused(self):
        card = self.card()
        with patch('gateway.paystack.charge_authorization', return_value={'status': 'failed', 'gateway_response': 'Insufficient Funds', 'reference': 'x'}):
            declined = self.client.post('/api/v1/charges/', {'order_id': 'UNL-2', 'amount': '500', 'card_id': str(card.pk)}, format='json', HTTP_IDEMPOTENCY_KEY='unl-2')
        self.assertEqual((declined.status_code, declined.data['provider_message']), (402, 'Insufficient Funds'))
        other, key, _ = make_application('other-shop', 'OS-')
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Api-Key {key}')
        self.assertEqual(client.post('/api/v1/charges/', {'order_id': 'X', 'amount': '500', 'card_id': str(card.pk)}, format='json', HTTP_IDEMPOTENCY_KEY='x').status_code, 404)
        self.assertEqual(client.get('/api/v1/customers/emp-1/cards/').data, [])

    @patch('gateway.paystack.deactivate_authorization', return_value={})
    def test_removing_a_card_deactivates_it_at_paystack(self, deactivate):
        card = self.card()
        self.assertEqual(self.client.delete(f'/api/v1/cards/{card.pk}/').status_code, 204)
        deactivate.assert_called_once_with('AUTH_supersecret')
        self.assertEqual(self.client.get('/api/v1/customers/emp-1/cards/').data, [])


class RefundTests(GatewayTestCase):
    @patch('gateway.paystack.create_refund', return_value={'id': 555, 'status': 'pending'})
    def test_partial_and_full_refunds_are_bounded_and_delivered(self, create_refund):
        event = self.paid_event(amount=Decimal('100.00'))
        url = f'/api/v1/events/{event.pk}/refunds/'
        first = self.client.post(url, {'amount': '40', 'reason': 'Duplicate unlock'}, format='json', HTTP_IDEMPOTENCY_KEY='r1')
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(self.client.post(url, {'amount': '70', 'reason': 'Too much now'}, format='json', HTTP_IDEMPOTENCY_KEY='r2').status_code, 400)
        self.webhook('refund.processed', {'id': 555, 'status': 'processed', 'amount': 4000, 'transaction_reference': event.reference})
        event.refresh_from_db()
        self.assertEqual((event.refunded_amount, event.payment_status), (Decimal('40.00'), 'succeeded'))
        self.assertTrue(Dispatch.objects.filter(event=event, kind='refund', refund__status='processed').exists())
        create_refund.return_value = {'id': 556, 'status': 'processed'}
        self.client.post(url, {'reason': 'Account closed'}, format='json', HTTP_IDEMPOTENCY_KEY='r3')
        event.refresh_from_db()
        self.assertEqual((event.refunded_amount, event.payment_status), (Decimal('100.00'), 'refunded'))
        self.assertEqual(Refund.objects.filter(status='processed').count(), 2)


@patch('gateway.dispatch.public_callback')
class DispatchTests(GatewayTestCase):
    @patch('gateway.dispatch.requests.post')
    def test_delivery_is_signed_with_the_system_secret(self, post, callback):
        post.return_value = Mock(status_code=200, text='ok')
        event = self.paid_event()
        dispatch_events()
        headers, body = post.call_args.kwargs['headers'], post.call_args.kwargs['data']
        expected = hmac.new(self.secret.encode(), headers['X-AIMS-Timestamp'].encode() + b'.' + body, hashlib.sha256).hexdigest()
        self.assertEqual(headers['X-AIMS-Signature'], expected)
        self.assertEqual(headers['Idempotency-Key'], str(event.pk))
        payload = json.loads(body)
        self.assertEqual((payload['type'], payload['order_id'], payload['provider'], payload['channel']), ('payment', 'TOP-1', 'paystack', 'card'))
        event.refresh_from_db()
        self.assertEqual(event.status, 'succeeded')

    @patch('gateway.dispatch.requests.post')
    def test_failures_back_off_then_can_be_replayed_by_ops(self, post, callback):
        post.return_value = Mock(status_code=500, text='down')
        event = self.paid_event()
        Dispatch.objects.update(attempt_limit=2)
        dispatch_events()
        dispatch = Dispatch.objects.get()
        self.assertEqual((dispatch.status, dispatch.attempt_count), ('pending', 1))
        self.assertGreater(dispatch.next_retry_at, timezone.now())
        Dispatch.objects.update(next_retry_at=timezone.now())
        dispatch_events()
        dispatch.refresh_from_db()
        event.refresh_from_db()
        self.assertEqual((dispatch.status, event.status), ('failed', 'failed'))
        self.assertEqual(self.ops_client().post(f'/api/v1/aims/events/{event.pk}/retry/', {'data': {'reason': 'System back online'}}, format='json').status_code, 200)
        post.return_value = Mock(status_code=204, text='')
        dispatch_events()
        event.refresh_from_db()
        self.assertEqual(event.status, 'succeeded')


class OpsBridgeTests(GatewayTestCase):
    def test_bridge_requires_the_shared_key(self):
        self.assertEqual(APIClient().get('/api/v1/aims/changes/').status_code, 401)
        self.assertEqual(self.client.get('/api/v1/aims/changes/').status_code, 401)

    def test_schema_is_served_to_ops_only_as_json(self):
        self.assertEqual(APIClient().get('/api/v1/aims/schema/').status_code, 401)
        self.assertEqual(self.client.get('/api/v1/aims/schema/').status_code, 401)
        response = self.ops_client().get('/api/v1/aims/schema/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('application/json', response['Content-Type'])
        schema = json.loads(response.content)
        self.assertIn('/api/v1/intents/', schema['paths'])
        self.assertIn('/api/v1/webhooks/paystack/', schema['paths'])
        self.assertIn('/api/v1/aims/changes/', schema['paths'])
        self.assertIn('SystemCallback', schema['webhooks'])

    def test_registration_rotation_and_change_feed(self):
        ops = self.ops_client()
        created = ops.post('/api/v1/aims/applications/', {'data': {'name': 'Water', 'code': 'water', 'reference_prefix': 'WS-', 'callback_url': 'https://water.example.com/hook'}}, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        self.assertTrue(created.data['api_key'].startswith('apay_'))
        duplicate = ops.post('/api/v1/aims/applications/', {'data': {'name': 'X', 'code': 'x', 'reference_prefix': 'WS-', 'callback_url': 'https://x.example.com/h'}}, format='json')
        self.assertEqual(duplicate.status_code, 400)
        rotated = ops.post(f"/api/v1/aims/applications/{created.data['id']}/", {}, format='json')
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Api-Key {created.data['api_key']}")
        self.assertEqual(client.get('/api/v1/intents/').status_code, 401)
        client.credentials(HTTP_AUTHORIZATION=f"Api-Key {rotated.data['api_key']}")
        self.assertEqual(client.get('/api/v1/intents/').status_code, 200)
        event = self.paid_event()
        feed = ops.get('/api/v1/aims/changes/').data
        snapshot = feed['changes'][0]['snapshot']
        self.assertEqual((snapshot['id'], snapshot['channel'], snapshot['provider'], snapshot['application_code']), (str(event.pk), 'card', 'paystack', 'amsol-jobs'))
        ids = [change['sequence'] for change in feed['changes']]
        self.assertEqual(ops.post('/api/v1/aims/changes/', {'acknowledged': ids}, format='json').data['acknowledged'], len(ids))
        self.assertFalse(LedgerChange.objects.filter(acknowledged_at__isnull=True).exists())

    def test_ops_can_refund_and_list_cards(self):
        intent = self.intent(customer_ref='emp-9', save_card=True)
        event = apply_transaction(transaction_data(intent), 'webhook')
        ops = self.ops_client()
        with patch('gateway.paystack.create_refund', return_value={'id': 9, 'status': 'pending'}):
            response = ops.post(f'/api/v1/aims/events/{event.pk}/refund/', {'data': {'amount': '100', 'reason': 'Goodwill refund'}, 'actor': {'email': 'ops@amsol.africa'}}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(Refund.objects.get().requested_by, 'ops:ops@amsol.africa')
        cards = ops.get('/api/v1/aims/cards/', {'search': 'emp-9'}).data
        self.assertEqual((cards[0]['system'], cards[0]['last4']), ('amsol-jobs', '4081'))


class ScopingAndReconcileTests(GatewayTestCase):
    def test_systems_only_see_their_own_records(self):
        event = self.paid_event()
        other, key, _ = make_application('other-shop', 'OS-')
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Api-Key {key}')
        self.assertEqual(client.get('/api/v1/events/').data['count'], 0)
        self.assertEqual(client.get(f'/api/v1/events/{event.pk}/').status_code, 404)
        self.assertEqual(client.get(f'/api/v1/intents/{event.intent_id}/').status_code, 404)
        self.assertEqual(client.post(f'/api/v1/events/{event.pk}/refunds/', {'reason': 'not mine at all'}, format='json', HTTP_IDEMPOTENCY_KEY='z').status_code, 404)

    def test_reconcile_recovers_missed_webhooks_and_expires_abandoned_checkouts(self):
        paid = self.intent(order_id='P')
        unpaid = self.intent(order_id='U')
        PaymentIntent.objects.update(created_at=timezone.now() - timedelta(minutes=20))
        PaymentIntent.objects.filter(pk=unpaid.pk).update(expires_at=timezone.now() - timedelta(minutes=1))

        def verify(reference):
            intent = PaymentIntent.objects.get(reference=reference)
            return transaction_data(intent, id=700 if intent.pk == paid.pk else 701, status='success' if intent.pk == paid.pk else 'abandoned')

        with patch('gateway.paystack.verify', side_effect=verify):
            reconcile_intents()
        paid.refresh_from_db()
        unpaid.refresh_from_db()
        self.assertEqual((paid.status, unpaid.status), ('succeeded', 'abandoned'))
        self.assertTrue(PaymentEvent.objects.filter(intent=paid).exists())
