import hashlib
import hmac
from decimal import Decimal

import requests
from django.conf import settings


class PaystackError(Exception):
    def __init__(self, message, status_code=None, data=None):
        super().__init__(message)
        self.status_code = status_code
        self.data = data or {}


def to_subunits(amount):
    value = Decimal(amount) * 100
    if value != value.to_integral_value():
        raise ValueError('Amounts must have at most two decimal places.')
    return int(value)


def from_subunits(value):
    return (Decimal(int(value)) / 100).quantize(Decimal('0.01'))


def signature_is_valid(body, signature):
    if not settings.PAYSTACK_SECRET_KEY or not signature:
        return False
    expected = hmac.new(settings.PAYSTACK_SECRET_KEY.encode(), body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, signature)


def request(method, path, payload=None):
    if not settings.PAYSTACK_SECRET_KEY:
        raise PaystackError('Paystack is not configured.')
    try:
        response = requests.request(
            method, settings.PAYSTACK_BASE_URL + path, json=payload, timeout=settings.PAYSTACK_TIMEOUT,
            headers={'Authorization': f'Bearer {settings.PAYSTACK_SECRET_KEY}', 'Content-Type': 'application/json'},
            allow_redirects=False,
        )
    except requests.RequestException as error:
        raise PaystackError(f'Paystack could not be reached: {error.__class__.__name__}')
    try:
        body = response.json()
    except ValueError:
        raise PaystackError('Paystack returned an unreadable response.', response.status_code)
    if response.status_code >= 400 or not body.get('status'):
        raise PaystackError(str(body.get('message') or 'Paystack rejected the request.')[:500], response.status_code, body.get('data'))
    return body.get('data') or {}


def initialize(email, amount, currency, reference, callback_url, metadata):
    payload = {
        'email': email, 'amount': to_subunits(amount), 'currency': currency, 'reference': reference,
        'metadata': metadata, 'channels': ['card'],
    }
    if callback_url:
        payload['callback_url'] = callback_url
    return request('POST', '/transaction/initialize', payload)


def verify(reference):
    return request('GET', f'/transaction/verify/{requests.utils.quote(reference, safe="")}')


def charge_authorization(email, amount, currency, authorization_code, reference, metadata):
    return request('POST', '/transaction/charge_authorization', {
        'email': email, 'amount': to_subunits(amount), 'currency': currency,
        'authorization_code': authorization_code, 'reference': reference, 'metadata': metadata,
    })


def create_refund(transaction_id, amount, note):
    return request('POST', '/refund', {'transaction': transaction_id, 'amount': to_subunits(amount), 'merchant_note': note[:255]})


def fetch_refund(refund_id):
    return request('GET', f'/refund/{requests.utils.quote(str(refund_id), safe="")}')


def deactivate_authorization(authorization_code):
    return request('POST', '/customer/deactivate_authorization', {'authorization_code': authorization_code})
