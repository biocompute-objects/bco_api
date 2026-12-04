"""
Django settings for BioCompute Database project.
"""

import os
from datetime import timedelta
import configparser
import django
from django.core.exceptions import ImproperlyConfigured
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# --- SECURITY SETTINGS --- #
# Load the server .secrets file. If the file exists, every required key must be
# present: a typo must not silently drop a server into the insecure local
# defaults below. The defaults apply only when there is no .secrets file at all
# (local development and CI).
SECRETS_FILE = os.path.join(BASE_DIR, ".secrets")
secrets = configparser.ConfigParser()

if os.path.exists(SECRETS_FILE):
    secrets.read(SECRETS_FILE)
    try:
        DEBUG = secrets.getboolean("SERVER", "DEBUG")
        SERVER_VERSION = secrets["SERVER"]["SERVER_VERSION"]
        ANON_KEY = secrets["DJANGO_KEYS"]["ANON_KEY"]
        ALLOWED_HOSTS = secrets["SERVER"]["ALLOWED_HOSTS"].split(',')
        SECRET_KEY = secrets["DJANGO_KEYS"]["SECRET_KEY"]
        HOSTNAME = secrets["SERVER"]["HOSTNAME"]
        DATABASE=secrets["SERVER"]["DATABASE"]
        HUMAN_READABLE_HOSTNAME = secrets["SERVER"]["HUMAN_READABLE_HOSTNAME"]
        PUBLIC_HOSTNAME = secrets["SERVER"]["PUBLIC_HOSTNAME"]
        EMAIL_BACKEND = secrets["SERVER"]["EMAIL_BACKEND"]
    except (KeyError, configparser.Error, ValueError) as exc:
        raise ImproperlyConfigured(
            f"{SECRETS_FILE} is missing or has an invalid value for {exc}"
        ) from exc
    CORS_ORIGIN_ALLOW_ALL = True
    CORS_ORIGIN_WHITELIST = ["*"]

else:
    SECRET_KEY="^2uql114+yy0d$xv6+lm8*#1=uxs_oa0zw0bvu^fpi4tc9x0i"
    ANON_KEY="627626823549f787c3ec763ff687169206626149"
    DEBUG=True
    ALLOWED_HOSTS="*"
    SERVER_VERSION="24.08.08"
    HOSTNAME="127.0.0.1:8000"
    HUMAN_READABLE_HOSTNAME="Local Test BCODB"
    PUBLIC_HOSTNAME="http://127.0.0.1:8000"
    SERVER_URL="http://localhost:3000"
    DATABASE="db.sqlite3"
    EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend"
    CORS_ORIGIN_ALLOW_ALL = True
    CORS_ORIGIN_WHITELIST = ["http://localhost:3000"]


def _optional(key, default=None):
    """An optional [SERVER] key from .secrets; `default` when absent or blank."""
    value = secrets.get("SERVER", key, fallback=None)
    return value.strip() if value and value.strip() else default


def _optional_list(key, default):
    value = _optional(key)
    if value is None:
        return default
    return [item.strip() for item in value.split(",") if item.strip()]


# Portal (portal_userdb) token issuers this server trusts. A portal token is
# verified by calling back to `<iss>/users/auth/verify/`, so only list portals
# whose user database should be accepted here. Trailing slashes are ignored.
TRUSTED_PORTAL_ISSUERS = [
    issuer.rstrip("/")
    for issuer in _optional_list(
        "TRUSTED_PORTAL_ISSUERS",
        [
            "http://localhost:8080",
            "https://test.portal.biochemistry.gwu.edu",
            "https://biocomputeobject.org",
        ],
    )
]

# Serving under a URL prefix (e.g. /argosdb). nginx strips the prefix before
# proxying; Django adds it back to the URLs it generates.
FORCE_SCRIPT_NAME = _optional("FORCE_SCRIPT_NAME")

# Separate cookie names/paths so two instances on one hostname don't collide.
_COOKIE_PREFIX = _optional("COOKIE_PREFIX", "")
_COOKIE_PATH = _optional("COOKIE_PATH", "/")
SESSION_COOKIE_NAME = f"{_COOKIE_PREFIX}sessionid"
CSRF_COOKIE_NAME = f"{_COOKIE_PREFIX}csrftoken"
SESSION_COOKIE_PATH = _COOKIE_PATH
CSRF_COOKIE_PATH = _COOKIE_PATH


# Use the REST framework
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        'authentication.services.CustomJSONWebTokenAuthentication',
        "rest_framework.authentication.TokenAuthentication",
        'rest_framework.authentication.SessionAuthentication',
        'rest_framework.authentication.BasicAuthentication',
    ],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_SCHEMA_CLASS": "rest_framework.schemas.coreapi.AutoSchema",
}

JWT_AUTH = {
    "JWT_RESPONSE_PAYLOAD_HANDLER": "authentication.services.CustomJSONWebTokenAuthentication",
    "JWT_EXPIRATION_DELTA": timedelta(seconds=604800),
    "JWT_REFRESH_EXPIRATION_DELTA": timedelta(days=14),
    "JWT_ALLOW_REFRESH": True,
}

# Password validation
# https://docs.djangoproject.com/en/3.0/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
]

# --- APPLICATION --- #
# Application definition

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.admindocs",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "drf_yasg",
    "rest_framework",
    "rest_framework.authtoken",
    'rest_framework_jwt',
    'rest_framework_jwt.blacklist',
    "rest_framework_swagger",
    "reset_migrations",
    "authentication",
    "biocompute",
    "prefix"
]

# Source: https://dzone.com/articles/how-to-fix-django-cors-error
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

SWAGGER_SETTINGS = {
    "SECURITY_DEFINITIONS": {
        "Bearer": {"type": "apiKey", "name": "Authorization", "in": "header"}
    },
    "DEEP_LINKING": True,
}

REDOC_SETTINGS = {"LAZY_RENDERING": False}

WSGI_APPLICATION = "config.wsgi.application"

# Database
# https://docs.djangoproject.com/en/3.0/ref/settings/#databases

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": DATABASE,
    }
}

# Internationalization
# https://docs.djangoproject.com/en/3.0/topics/i18n/

LANGUAGE_CODE = "en-us"

TIME_ZONE = "UTC"

USE_I18N = True

USE_L10N = True

USE_TZ = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/3.0/howto/static-files/

STATIC_URL = _optional("STATIC_URL", "/api/static/")
# The repo has no static/ directory; listing a missing one breaks collectstatic.
STATICFILES_DIRS = [
    d for d in [os.path.join(BASE_DIR, 'static')] if os.path.isdir(d)
]
STATIC_ROOT = _optional("STATIC_ROOT")

# ----- CUSTOM VARIABLES AND METHODS ----- #
# Load request and validation templates (definitions).
# Note that we will get TWO loads of settings.py if we start without runserver --noreload
# There is only set of definitions for requests, but for validations, we may have sub-folders.
# First, the request definitions.

# Make the object naming accessible as a dictionary.

# emailing notifications
EMAIL_BACKEND = EMAIL_BACKEND
EMAIL_HOST = "localhost"
EMAIL_PORT = 25
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"
