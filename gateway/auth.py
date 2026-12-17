from django.conf import settings
from django.utils.crypto import constant_time_compare
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission

from .models import PaymentApplication
from .security import key_digest


class Principal:
    is_authenticated = True
    is_anonymous = False

    def __init__(self, label):
        self.label = label


class ApplicationKeyAuthentication(BaseAuthentication):
    def authenticate(self, request):
        header = get_authorization_header(request).split()
        if not header or header[0].lower() != b'api-key':
            return None
        if len(header) != 2:
            raise AuthenticationFailed('Invalid application credentials.')
        try:
            digest = key_digest(header[1].decode('utf-8'))
        except UnicodeDecodeError:
            raise AuthenticationFailed('Invalid application credentials.')
        application = PaymentApplication.objects.filter(api_key_hash=digest, is_active=True).first()
        if not application:
            raise AuthenticationFailed('Invalid application credentials.')
        return Principal(f'system:{application.code}'), application

    def authenticate_header(self, request):
        return 'Api-Key'


class OpsBridgeAuthentication(BaseAuthentication):
    def authenticate(self, request):
        parts = get_authorization_header(request).split()
        secret = settings.OPS_BRIDGE_KEY
        if len(parts) != 2 or parts[0].lower() != b'aims-key' or len(secret) < 32 or not constant_time_compare(parts[1], secret.encode()):
            raise AuthenticationFailed('Invalid Amsol Ops bridge credentials.')
        return Principal('ops'), None

    def authenticate_header(self, request):
        return 'Aims-Key'


class IsApplication(BasePermission):
    def has_permission(self, request, view):
        return isinstance(request.auth, PaymentApplication)
