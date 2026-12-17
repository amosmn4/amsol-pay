import hashlib
import ipaddress
import json
import logging
import secrets

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder

logger = logging.getLogger(__name__)

SENSITIVE_KEYS = {'authorization_code', 'access_code'}


def key_digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def create_credentials():
    api_key = 'apay_' + secrets.token_urlsafe(36)
    signing_secret = secrets.token_urlsafe(48)
    return api_key, key_digest(api_key), signing_secret


def canonical_json(value):
    return json.dumps(value, cls=DjangoJSONEncoder, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def fingerprint(value):
    raw = value if isinstance(value, bytes) else canonical_json(value).encode()
    return hashlib.sha256(raw).hexdigest()


def redact(value):
    if isinstance(value, dict):
        return {key: '[redacted]' if key in SENSITIVE_KEYS else redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def client_ip(request):
    header = settings.PAY_CLIENT_IP_HEADER
    if header:
        value = request.META.get('HTTP_' + header.upper().replace('-', '_'), '')
        candidate = value.split(',')[-1].strip()
        if candidate:
            return candidate
    return request.META.get('REMOTE_ADDR', '')


def webhook_source_allowed(ip):
    mode = settings.PAYSTACK_WEBHOOK_IP_MODE
    if mode == 'off':
        return True
    try:
        address = ipaddress.ip_address(ip)
        allowed = any(address in ipaddress.ip_network(value, strict=False) for value in settings.PAYSTACK_WEBHOOK_ALLOWED_IPS)
    except ValueError:
        allowed = False
    if not allowed:
        logger.warning('Paystack webhook from unlisted address %s (mode=%s)', ip, mode)
    return allowed or mode != 'enforce'
