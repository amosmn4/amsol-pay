import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / '.env')


def env_list(name, default=''):
    return [value.strip() for value in os.getenv(name, default).split(',') if value.strip()]


def env_bool(name, default='false'):
    return os.getenv(name, default).strip().lower() == 'true'


SECRET_KEY = os.environ['SECRET_KEY']
FIELD_ENCRYPTION_KEY = os.environ['FIELD_ENCRYPTION_KEY']
DEBUG = env_bool('DEBUG')
ALLOWED_HOSTS = env_list('ALLOWED_HOSTS', 'localhost,127.0.0.1')

INSTALLED_APPS = [
    'django.contrib.contenttypes',
    'django.contrib.auth',
    'rest_framework',
    'drf_spectacular',
    'encrypted_model_fields',
    'gateway',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'amsolpay.urls'
WSGI_APPLICATION = 'amsolpay.wsgi.application'

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': os.getenv('DB_NAME', 'amsol_pay'),
        'USER': os.getenv('DB_USER', 'amsol_pay'),
        'PASSWORD': os.getenv('DB_PASSWORD', ''),
        'HOST': os.getenv('DB_HOST', 'localhost'),
        'PORT': os.getenv('DB_PORT', '5432'),
        'CONN_MAX_AGE': 60,
    }
}

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Africa/Nairobi'
USE_I18N = False
USE_TZ = True
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [],
    'DEFAULT_PERMISSION_CLASSES': ['rest_framework.permissions.IsAuthenticated'],
    'DEFAULT_RENDERER_CLASSES': ['rest_framework.renderers.JSONRenderer'],
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 50,
    'UNAUTHENTICATED_USER': None,
    'DEFAULT_THROTTLE_CLASSES': ['rest_framework.throttling.AnonRateThrottle'],
    'DEFAULT_THROTTLE_RATES': {'anon': os.getenv('PAY_ANON_RATE', '600/minute')},
}

SPECTACULAR_SETTINGS = {
    'TITLE': 'Amsol Pay API',
    'VERSION': '1.0.0',
    'DESCRIPTION': (BASE_DIR / 'gateway' / 'api_overview.md').read_text(encoding='utf-8'),
    'OAS_VERSION': '3.1.0',
    'SERVERS': [{'url': os.getenv('PAY_PUBLIC_URL', 'https://pay.amsol.africa'), 'description': 'Amsol Pay'}],
    'COMPONENT_SPLIT_REQUEST': True,
    'SERVE_INCLUDE_SCHEMA': False,
    'TAGS': [
        {'name': 'Payments', 'description': 'Card checkout through Paystack.'},
        {'name': 'Saved cards', 'description': 'Cards customers chose to keep, and charges against them.'},
        {'name': 'Ledger', 'description': 'Confirmed payments and refunds for your system.'},
        {'name': 'Provider webhooks', 'description': 'Events Paystack sends to Amsol Pay.'},
        {'name': 'Amsol Ops bridge', 'description': 'Used by the Amsol Ops server only.'},
    ],
    'WEBHOOKS': ['gateway.schema.system_payment_callback'],
    'POSTPROCESSING_HOOKS': ['drf_spectacular.hooks.postprocess_schema_enums', 'gateway.schema.add_provider_webhook'],
}

SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = 'DENY'

CELERY_BROKER_URL = os.getenv('CELERY_BROKER_URL', 'redis://localhost:6379/3')
CELERY_TASK_IGNORE_RESULT = True
CELERY_TIMEZONE = TIME_ZONE
CELERY_BEAT_SCHEDULE = {
    'pay-dispatch': {'task': 'gateway.tasks.dispatch_events', 'schedule': 5.0},
    'pay-reconcile-intents': {'task': 'gateway.tasks.reconcile_intents', 'schedule': 120.0},
    'pay-reconcile-refunds': {'task': 'gateway.tasks.reconcile_refunds', 'schedule': 300.0},
    'pay-prune-ledger-changes': {'task': 'gateway.tasks.prune_ledger_changes', 'schedule': 86400.0},
}

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {'console': {'class': 'logging.StreamHandler'}},
    'root': {'handlers': ['console'], 'level': os.getenv('LOG_LEVEL', 'INFO')},
}

PAYSTACK_SECRET_KEY = '' if os.getenv('PAYSTACK_SECRET_KEY', '').startswith('{') else os.getenv('PAYSTACK_SECRET_KEY', '')
PAYSTACK_BASE_URL = os.getenv('PAYSTACK_BASE_URL', 'https://api.paystack.co').rstrip('/')
PAYSTACK_TIMEOUT = int(os.getenv('PAYSTACK_TIMEOUT', '20'))
PAYSTACK_WEBHOOK_IP_MODE = os.getenv('PAYSTACK_WEBHOOK_IP_MODE', 'enforce').strip().lower()
PAYSTACK_WEBHOOK_ALLOWED_IPS = env_list('PAYSTACK_WEBHOOK_ALLOWED_IPS', '52.31.139.75,52.49.173.169,52.214.14.220')
PAY_CLIENT_IP_HEADER = os.getenv('PAY_CLIENT_IP_HEADER', '').strip()

PAY_DISPATCH_ENABLED = env_bool('PAY_DISPATCH_ENABLED', 'true')
PAY_MAX_ATTEMPTS = int(os.getenv('PAY_MAX_ATTEMPTS', '8'))
PAY_INTENT_TTL_MINUTES = int(os.getenv('PAY_INTENT_TTL_MINUTES', '60'))
PAY_ALLOW_INSECURE_URLS = env_bool('PAY_ALLOW_INSECURE_URLS')
PAY_LEDGER_CHANGE_RETENTION_DAYS = int(os.getenv('PAY_LEDGER_CHANGE_RETENTION_DAYS', '30'))
OPS_BRIDGE_KEY = os.getenv('OPS_BRIDGE_KEY', '')
