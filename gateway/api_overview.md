Amsol Pay is the card payment service for every Amsol system. It holds the only Paystack secret key, runs checkout, saved cards, refunds and disputes, and tells each connected system about its own payments through signed webhooks.

## Getting connected

1. In Amsol Ops, open Amsol Pay, then Payment systems, and register the system with its name, code, reference prefix and HTTPS callback URL.
2. Copy the API key and signing secret shown once after saving. Rotating them later issues new ones and stops the old ones at once.
3. Store the API key and signing secret on the system's server only. Never ship them to a browser or mobile app.

## Authentication

System endpoints need `Authorization: Api-Key <key>`. Amsol Ops bridge endpoints need `Authorization: Aims-Key <OPS_BRIDGE_KEY>` and are called by the Amsol Ops server only.

## Idempotency

Requests that create something (intents, charges, refunds) need an `Idempotency-Key` header of at most 128 characters. Use one key per business operation, for example the order ID plus an attempt number.

- Repeating a request with the same key returns the original result with status 200.
- Reusing a key with different details returns 400.
- Two requests racing with the same key return 400 for the loser. Retry it.

## How a card payment flows

1. The system creates an intent with `POST /api/v1/intents/`.
2. The customer pays on Paystack, through `authorization_url` (redirect) or `access_code` (inline popup).
3. Paystack calls Amsol Pay. The signature and source address are checked, then the transaction is confirmed with Paystack. The webhook body alone is never trusted.
4. The payment is written to the ledger and delivered to the system's `callback_url` as a signed webhook.
5. Intents still pending after 10 minutes are re-checked with Paystack, so a missed webhook is still recorded. Unpaid intents older than 7 days are marked `abandoned`.

## Amounts, dates and pages

- Amounts are decimal strings with two places, such as `"1500.00"`. Currencies: KES (default), USD, NGN, GHS, ZAR.
- Dates are ISO 8601 with the Africa/Nairobi offset.
- Lists return `count`, `next`, `previous` and `results`, 50 per page. Use `?page=2` for the next page.

## Errors

| Status | Meaning |
|---|---|
| 400 | Validation failed. The body maps each field to a list of messages, or holds `detail`. |
| 401 | Missing or invalid credentials. |
| 402 | A saved card was declined. |
| 404 | Not found, or it belongs to another system. |
| 502 | Paystack refused a checkout or refund. The record is saved with status `failed`. |

## Saved cards

Pass `customer_ref` and `save_card: true` when creating an intent. The card is kept only if Paystack marks it reusable. The authorization code is encrypted at rest and never returned by the API, the ledger or the webhooks. Systems see the brand, last four digits and expiry only.

## Webhooks to systems

Every payment and refund is POSTed to the system's `callback_url` with these headers:

```
X-AIMS-Event-ID: <event id>
X-AIMS-Timestamp: <unix seconds>
X-AIMS-Signature: hex(HMAC-SHA256(signing_secret, timestamp + "." + raw_body))
Idempotency-Key: <event id for payments, delivery id for refunds>
```

The receiving system must:

- verify the signature over the raw body, before parsing it
- reject timestamps older than 300 seconds
- ignore an `Idempotency-Key` it has already processed
- reply with any 2xx status

Python example:

```
import hashlib, hmac, time

def is_valid(secret, headers, raw_body):
    timestamp = headers["X-AIMS-Timestamp"]
    if abs(time.time() - int(timestamp)) > 300:
        return False
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, headers["X-AIMS-Signature"])
```

Node example:

```
const crypto = require("crypto");

function isValid(secret, headers, rawBody) {
  const timestamp = headers["x-aims-timestamp"];
  if (Math.abs(Date.now() / 1000 - Number(timestamp)) > 300) return false;
  const expected = crypto.createHmac("sha256", secret).update(`${timestamp}.${rawBody}`).digest("hex");
  const given = String(headers["x-aims-signature"] || "");
  return given.length === expected.length && crypto.timingSafeEqual(Buffer.from(expected), Buffer.from(given));
}
```

Failed deliveries are retried up to 8 times, backing off from 30 seconds to 1 hour. After that, Amsol Ops can replay the delivery.

## Payments held for review

A payment whose amount or currency differs from its intent is held with status `unallocated` and is not delivered. Amsol Ops reviews it, then releases it for delivery or refunds it. Disputes opened at Paystack flag the payment for review without stopping delivery.

## Amsol Ops bridge

The bridge endpoints mirror the M-Pesa gateway bridge, so Amsol Ops uses one client for both. Ops reads the ledger through the change feed, acknowledges what it stored, registers systems, and acts on payments and saved cards. Every action records the Amsol Ops user in the audit history.
