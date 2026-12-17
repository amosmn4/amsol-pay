# Amsol Pay

Amsol Pay is the card payment service for all Amsol systems. It holds the only Paystack secret key, handles checkout, saved cards, refunds and disputes, and tells each connected system about its own payments through signed webhooks. Amsol Ops (the Amsol Pay module) registers systems and reads the ledger.

M-Pesa stays in the Water-System payment gateway for now. The API and webhook format match that gateway, so a system integrates both the same way and M-Pesa can move here later.

## How a payment flows

1. The system creates an intent: `POST /api/v1/intents/`.
2. The customer pays on Paystack checkout, using `authorization_url` for a redirect or `access_code` for the inline popup.
3. Paystack sends a webhook. Amsol Pay checks the signature and source IP, then confirms the transaction with `GET /transaction/verify`. The webhook body alone is never trusted.
4. The payment is recorded in the ledger and delivered to the system's `callback_url` as a signed webhook.
5. A scheduled job re-verifies intents that are still pending after 10 minutes, so a missed webhook is still recorded.

## System API

Every request needs `Authorization: Api-Key <key>`. Requests that create something also need an `Idempotency-Key` header of at most 128 characters. Repeating a request with the same key returns the original result. Reusing a key with different details returns 400.

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/v1/intents/` | Start a card checkout. Body: `order_id`, `amount`, `currency` (default KES), `email`, optional `customer_ref`, `save_card`, `return_url`, `metadata`. |
| GET | `/api/v1/intents/?order_id=` | List your intents. |
| GET | `/api/v1/intents/{id}/?refresh=true` | Intent status. `refresh` checks Paystack if the intent is still pending. |
| POST | `/api/v1/charges/` | Charge a saved card. Body: `order_id`, `amount`, `currency`, `card_id`, optional `customer_ref`, `metadata`. Returns 402 when the card is declined. |
| GET | `/api/v1/customers/{customer_ref}/cards/` | The customer's active saved cards: brand, last 4 digits and expiry only. |
| DELETE | `/api/v1/cards/{id}/` | Remove a saved card. It is also deactivated at Paystack. |
| GET | `/api/v1/events/` and `/api/v1/events/{id}/` | Your ledger entries, with their refunds. |
| POST | `/api/v1/events/{id}/refunds/` | Refund all or part of a payment. Body: optional `amount`, `reason`. |

To save a card, pass `customer_ref` and `save_card: true`. The card is stored only if Paystack marks its authorization as reusable. The authorization code is encrypted at rest and is never returned by the API, the ledger or the webhooks.

## Webhooks to systems

Webhooks use the same signature scheme as the Water-System gateway:

```
X-AIMS-Event-ID: <event id>
X-AIMS-Timestamp: <unix seconds>
X-AIMS-Signature: hex(HMAC-SHA256(signing_secret, timestamp + "." + raw_body))
Idempotency-Key: <event id for payments, delivery id for refunds>
```

The body includes `type` (`payment` or `refund`), `event_id`, `order_id`, `reference`, `amount`, `refunded_amount`, `currency`, `provider`, `channel`, `payment_status`, `customer_ref`, `card` (id, brand, last4), `refund`, `metadata` and `order_metadata`.

The receiving system must:
- verify the signature over the raw body
- reject timestamps older than 300 seconds
- ignore an `Idempotency-Key` it has already processed
- reply with any 2xx status

Failed deliveries are retried up to 8 times, backing off from 30 seconds to 1 hour. Amsol Ops can replay a delivery after that.

A payment whose amount or currency differs from its intent is held with status `unallocated` for review. It is delivered only after Amsol Ops releases it.

## Amsol Ops bridge

Every request needs `Authorization: Aims-Key <OPS_BRIDGE_KEY>`. The paths mirror the Water-System gateway bridge, so the Amsol Pay module can use one client for both, pointed at two base URLs.

| Method | Path | Purpose |
|---|---|---|
| GET, POST | `/api/v1/aims/changes/` | Ledger change feed (up to 100 rows) and acknowledgement (`{"acknowledged": [...]}`). |
| GET, POST | `/api/v1/aims/applications/` | List or register systems. Credentials are returned only once. |
| PATCH, POST | `/api/v1/aims/applications/{id}/` | Update a system (PATCH) or rotate its credentials (POST). |
| POST | `/api/v1/aims/events/{id}/{retry\|release\|resolve\|refund}/` | Ledger actions. Body: `{"data": {"reason": ...}, "actor": {"email": ...}}`. |
| GET | `/api/v1/aims/cards/?application=&search=` | Saved cards across systems. Search by last 4 digits, email or customer reference. |
| POST | `/api/v1/aims/cards/{id}/deactivate/` | Remove a saved card. Body: `{"data": {"reason": ...}}`. |

## Running locally

```
python -m venv venv
venv/Scripts/python -m pip install -r requirements.txt
cp .env.example .env
venv/Scripts/python manage.py migrate
venv/Scripts/python manage.py runserver 8031
venv/Scripts/celery -A amsolpay worker -l INFO
venv/Scripts/celery -A amsolpay beat -l INFO
```

To run the tests: `venv/Scripts/python manage.py test gateway --settings=amsolpay.test_settings`

## Deployment

It deploys to `/opt/bitnami/projects/amsol_pay` on the Water-System host. It uses its own PostgreSQL database and Redis DB 3.

1. Copy `deploy/systemd/*.service` to `/etc/systemd/system/` and enable `amsol-pay-web`, `amsol-pay-worker` and `amsol-pay-beat`.
2. Install `deploy/nginx-amsol-pay.conf` for `pay.amsol.africa`. It sets the `X-Real-IP` header, which `PAY_CLIENT_IP_HEADER` reads.
3. In the Paystack dashboard, set the webhook URL to `https://pay.amsol.africa/api/v1/webhooks/paystack/`.
4. Run exactly one beat process.
