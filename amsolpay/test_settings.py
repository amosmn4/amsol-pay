import os

os.environ.setdefault('SECRET_KEY', 'test-secret-key')
os.environ.setdefault('FIELD_ENCRYPTION_KEY', 'Cm-saND1fvKoNyo6vRPOkOCwjiZmRVuufXoXWCqqaQ4=')

from .settings import *  # noqa: E402,F401,F403

DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}
PAYSTACK_SECRET_KEY = 'sk_test_unit'
PAYSTACK_WEBHOOK_IP_MODE = 'enforce'
PAY_CLIENT_IP_HEADER = ''
PAY_DISPATCH_ENABLED = True
PAY_ALLOW_INSECURE_URLS = False
OPS_BRIDGE_KEY = 'ops-bridge-key-for-tests-0123456789abcdef'
CELERY_TASK_ALWAYS_EAGER = True
REST_FRAMEWORK = {**REST_FRAMEWORK, 'DEFAULT_THROTTLE_CLASSES': []}  # noqa: F405
LOGGING = {'version': 1, 'disable_existing_loggers': True, 'root': {'handlers': [], 'level': 'CRITICAL'}}
