from pathlib import Path

import logging
import os

import environ

# ------------------------------------------------------------
# Paths & env
# ------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent.parent.parent
# project root -> BASE_DIR

env = environ.Env()
ENV_FILE = BASE_DIR / ".env"
if ENV_FILE.exists():
    environ.Env.read_env(str(ENV_FILE))

# ------------------------------------------------------------
# Core security
# ------------------------------------------------------------
SECRET_KEY = env("SECRET_KEY", default="django-insecure-change-me")
# Encrypts vendors' and customers' bank and contact details. Falls back to
# a key derived from SECRET_KEY; see apps/common/services/field_crypto.py.
FIELD_ENCRYPTION_KEY = env("FIELD_ENCRYPTION_KEY", default="")
DEBUG = env.bool("DEBUG", default=False)
# Env-driven so a host can be added on the server without a code deploy. It
# was hardcoded, which meant setting ALLOWED_HOSTS in .env silently did
# nothing and any new hostname needed a release.
#
# A host missing here is rejected by Django with "Invalid HTTP_HOST header"
# (DisallowedHost, HTTP 400) before routing — it is not a 404 and never
# reaches a view. Hostnames only: Django strips the port before matching, so
# a "host:port" entry matches nothing.
ALLOWED_HOSTS = env.list(
    "ALLOWED_HOSTS",
    default=[
        "billmunshi.com",
        "www.billmunshi.com",
        "api.billmunshi.com",
        "34.51.42.227",
        "127.0.0.1",
        "localhost",
    ],
)
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "your_openai_api_key_here")

# Zoho Books Integration (Server-Based Application)
ZOHO_CLIENT_ID = env("ZOHO_CLIENT_ID", default="")
ZOHO_CLIENT_SECRET = env("ZOHO_CLIENT_SECRET", default="")  
ZOHO_REDIRECT_URL = env("ZOHO_REDIRECT_URL", default="")

# Cashfree Payment Gateway.
#
# The live credentials are a ``PaymentGatewayConfig`` row, editable in the
# Django admin, so keys can be rotated and the environment switched without
# a deploy. These are only the fallback a fresh deployment uses before that
# row exists — see apps.subscriptions.services.cashfree.get_gateway_config.
CASHFREE_APP_ID = env("CASHFREE_APP_ID", default="")
CASHFREE_SECRET_KEY = env("CASHFREE_SECRET_KEY", default="")
CASHFREE_WEBHOOK_SECRET = env("CASHFREE_WEBHOOK_SECRET", default="")
CASHFREE_ENVIRONMENT = env("CASHFREE_ENVIRONMENT", default="SANDBOX")
CASHFREE_API_VERSION = env("CASHFREE_API_VERSION", default="2026-01-01")
# 0 disables the webhook replay window. See webhook_timestamp_is_fresh for
# why it is off by default.
CASHFREE_WEBHOOK_TOLERANCE_SECONDS = env.int("CASHFREE_WEBHOOK_TOLERANCE_SECONDS", default=0)




# ------------------------------------------------------------
# Applications
# ------------------------------------------------------------
DJANGO_APPS = [
    "unfold",
    "unfold.contrib.filters",
    "unfold.contrib.forms",
    "unfold.contrib.inlines",
    "unfold.contrib.import_export",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sites",
]

THIRD_PARTY_APPS = [
    "rest_framework",
    "rest_framework_simplejwt.token_blacklist",
    "django_filters",
    "drf_spectacular",
    "corsheaders",
    "rest_framework_api_key",
    "waffle",
    "django_rq",
    "anymail",
]

LOCAL_APPS = [
    "apps.common",
    "apps.users",
    "apps.organizations",
    "apps.subscriptions",
    "apps.dashboard",
    "apps.support",
    "apps.api",  # your API router package
]

INTEGRATION_MODULES = [
    "apps.module.tally",
    "apps.module.zoho",
    "apps.module.banking",
    "apps.module.gst2a",
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS + INTEGRATION_MODULES

SITE_ID = 1

# ------------------------------------------------------------
# django-unfold admin theme
# ------------------------------------------------------------
# ---------------------------------------------------------------------------
# Admin sidebar helpers
# ---------------------------------------------------------------------------
# The navigation below used to hardcode URL strings like
# "/admin/zoho/zohovendorbill/". Those are derived from app_label and the
# lowercased model name, so a model rename turns them into silent 404s —
# which is exactly what happened to the Zoho links once already.
#
# ``_admin_url`` builds them through ``reverse_lazy`` instead: the URL is
# resolved from the registry at render time, so a rename surfaces as a
# loud NoReverseMatch in staging rather than a dead link in production.
#
# ``_can`` gates an item on the viewer actually holding view permission for
# that model. Without it every staff account sees every link and discovers
# the limits of its access by hitting a 403.
def _admin_url(app_label, model_name):
    # lazy() rather than reverse_lazy(): unfold stringifies every sidebar
    # link to work out which one is active, before it checks permissions.
    # A model another team has not registered yet (or has just removed)
    # would raise NoReverseMatch there and take the whole admin down, so
    # an unresolvable link degrades to "" and is hidden by _can below.
    from django.utils.functional import lazy

    def _resolve():
        from django.urls import NoReverseMatch, reverse
        try:
            return reverse(f"admin:{app_label}_{model_name}_changelist")
        except NoReverseMatch:
            return ""

    return lazy(_resolve, str)()


def _page_url(url_name):
    """reverse_lazy for an admin page that is not a model changelist.

    Imported inside the function for the same reason as ``_admin_url``:
    django.urls must not be imported while settings are still being built.
    """
    from django.urls import reverse_lazy
    return reverse_lazy(url_name)


def _brand(path):
    """Lazily resolve a brand asset under STATICFILES_DIRS/admin/brand/.

    Returned as a callable because unfold resolves SITE_ICON/SITE_FAVICONS
    per request; importing django.templatetags.static at settings-import
    time would pull in the app registry too early.
    """
    def _resolve(request=None):
        from django.templatetags.static import static
        return static(f"admin/brand/{path}")
    return _resolve


def _admin_stylesheet(request):
    """Styles for the two custom admin pages (root dashboard, system page).

    Unfold ships a pruned Tailwind build and this project has no Tailwind
    step, so those pages are written against the semantic classes in this
    file instead of utilities that may not exist. Resolved per request so
    django.templatetags.static is not imported while settings load.
    """
    from django.templatetags.static import static
    return static("admin/css/billmunshi_admin.css")


def _can(app_label, model_name):
    def _check(request):
        from django.apps import apps as _apps
        from django.contrib import admin as _admin
        try:
            model = _apps.get_model(app_label, model_name)
        except LookupError:
            return False
        # Another team owns some of these apps; a model that is not
        # registered has no changelist to link to.
        if model not in _admin.site._registry:
            return False
        return request.user.has_perm(f"{app_label}.view_{model_name}")
    return _check


def _nav(title, icon, app_label, model_name):
    """One permission-gated sidebar entry for a registered model."""
    return {
        "title": title,
        "icon": icon,
        "link": _admin_url(app_label, model_name),
        "permission": _can(app_label, model_name),
    }


UNFOLD = {
    "SITE_TITLE": "Billmunshi Admin",
    "SITE_HEADER": "Billmunshi",
    "SITE_URL": "/",
    # Mascot mark beside the wordmark. Two files, not one: the light
    # artwork carries a warm halo that disappears on a near-black ground.
    # Unfold 0.44 resolves the light/dark dict itself and swaps them with
    # the theme toggle.
    "SITE_ICON": {
        "light": _brand("mark-light-256.png"),
        "dark": _brand("mark-dark-256.png"),
    },
    # SITE_LOGO is deliberately unset: unfold renders the logo *instead of*
    # the icon + wordmark pair, which would drop "Billmunshi" from the
    # sidebar head.
    "SITE_LOGO": None,
    "SITE_FAVICONS": [
        {"href": _brand("favicon-32.png"), "rel": "icon",
         "sizes": "32x32", "type": "image/png"},
        {"href": _brand("favicon-192.png"), "rel": "icon",
         "sizes": "192x192", "type": "image/png"},
        {"href": _brand("favicon-512.png"), "rel": "apple-touch-icon",
         "sizes": "512x512", "type": "image/png"},
    ],
    "SHOW_HISTORY": True,
    "SHOW_VIEW_ON_SITE": True,
    "THEME": None,  # let user toggle
    # Custom root dashboard — see apps/common/admin_dashboard.py.
    # Renders KPI tiles, recent bills, open support tickets.
    "DASHBOARD_CALLBACK": "apps.common.admin_dashboard.dashboard_callback",
    "BORDER_RADIUS": "6px",
    "STYLES": [_admin_stylesheet],
    # Vercel-style palette: a neutral greyscale ground and one restrained
    # accent. No gradients, no glows — all depth comes from hairline borders.
    #
    # `base` is the ground. Unfold spends it as bg-white / bg-base-50 in
    # light and bg-base-900 / bg-base-950 in dark, so 900 is near-black and
    # 950 is true black; 200 and 800 are the light and dark hairlines.
    #
    # `primary` cannot be greyscale. Unfold writes every interactive accent
    # as `text-primary-600 dark:text-primary-500`, i.e. 600 must read on
    # white and 500 must read on near-black — a single grey ramp has no pair
    # of adjacent steps that does both, and the active sidebar item would
    # disappear in one theme or the other. So the accent is the blue this
    # product already standardised on, shaped so that 600 clears 5.6:1 on
    # white and 500 clears 6.2:1 on #0a0a0a.
    "COLORS": {
        "base": {
            "50": "250 250 250",
            "100": "244 244 245",
            "200": "228 228 231",
            "300": "212 212 216",
            "400": "161 161 170",
            "500": "113 113 122",
            "600": "82 82 91",
            "700": "63 63 70",
            "800": "39 39 42",
            "900": "10 10 10",
            "950": "0 0 0",
        },
        "primary": {
            "50": "239 246 255",
            "100": "219 234 254",
            "200": "186 215 255",
            "300": "143 189 255",
            "400": "92 158 255",
            "500": "50 145 255",
            "600": "0 98 209",
            "700": "0 79 174",
            "800": "0 62 134",
            "900": "12 52 102",
            "950": "8 33 66",
        },
    },
    "SIDEBAR": {
        "show_search": True,
        # Keeps the auto-generated "all applications" list as a fallback for
        # anything not curated below — the analysed-bill rows, the token
        # blacklist, waffle flags and the rest stay one click away.
        "show_all_applications": True,
        # Ordered by how often an operator opens it. The first three groups
        # are the day's work and stay expanded; masters and setup are
        # collapsed because they are touched when onboarding an org, not
        # daily. Collapsible groups auto-open when the current page is
        # inside them.
        "navigation": [
            {
                "items": [
                    {
                        "title": "Dashboard",
                        "icon": "dashboard",
                        "link": _page_url("admin:index"),
                    },
                ],
            },
            # 1. The day's work: vouchers in the order a bill moves, then
            #    the queue of people complaining about them.
            {
                "title": "Tally vouchers",
                "items": [
                    _nav("Purchase", "receipt_long", "tally", "tallyvendorbill"),
                    _nav("Sales", "point_of_sale", "tally", "tallysalesbill"),
                    _nav("Journal", "book", "tally", "tallyexpensebill"),
                    _nav("Payment", "payments", "tally", "tallypaymentbill"),
                    _nav("Receipt", "request_quote", "tally", "tallyreceiptbill"),
                ],
            },
            {
                "title": "Zoho bills",
                "separator": True,
                "collapsible": True,
                "items": [
                    _nav("Vendor bills", "receipt_long", "zoho", "vendorbill"),
                    _nav("Sales bills", "point_of_sale", "zoho", "salesbill"),
                    _nav("Journal bills", "menu_book", "zoho", "journalbill"),
                    _nav("Expense bills", "book", "zoho", "expensebill"),
                    _nav("Payment bills", "payments", "zoho", "paymentbill"),
                    _nav("Receipt bills", "request_quote", "zoho", "receiptbill"),
                ],
            },
            {
                "title": "Support desk",
                "separator": True,
                "items": [
                    _nav("Tickets", "help", "support", "supportticket"),
                    _nav("Messages", "forum", "support", "supportticketmessage"),
                    _nav("Agents", "support_agent", "support", "supportagent"),
                    _nav("Access grants", "vpn_key", "support", "supportaccessgrant"),
                    _nav("Notified emails", "email", "support", "supportticketrecipient"),
                    _nav("Demo requests", "contact_mail", "common", "demorequest"),
                ],
            },
            # 2. What a voucher is posted against. Opened when onboarding
            #    an organisation or chasing a mis-mapped ledger, not daily.
            {
                "title": "Tally masters & setup",
                "separator": True,
                "collapsible": True,
                "items": [
                    _nav("Tally config", "settings", "tally", "tallyconfig"),
                    _nav("Ledgers", "list", "tally", "ledger"),
                    _nav("Parent ledgers", "account_tree", "tally", "parentledger"),
                    _nav("Stock items", "inventory_2", "tally", "stockitem"),
                    _nav("GST rate mapping", "percent", "tally", "gstrateledgermapping"),
                    _nav("Setup steps", "checklist", "tally", "tallysetupstep"),
                    _nav("TCP releases", "download", "tally", "tallytcprelease"),
                    _nav("App releases", "new_releases", "tally", "apprelease"),
                ],
            },
            {
                "title": "Zoho masters & setup",
                "separator": True,
                "collapsible": True,
                "items": [
                    _nav("Credentials", "key", "zoho", "zohocredentials"),
                    _nav("Vendors", "person", "zoho", "zohovendor"),
                    _nav("Customers", "groups", "zoho", "zohocustomer"),
                    _nav("Chart of accounts", "list_alt", "zoho", "zohochartofaccount"),
                    _nav("Taxes", "percent", "zoho", "zohotaxes"),
                    _nav("TDS / TCS", "gavel", "zoho", "zohotdstcs"),
                ],
            },
            # 3. Who the work belongs to and what they pay for. "Billing"
            #    used to be a group of its own; a plan is only ever read
            #    next to the organisation holding it, so the two merged.
            {
                "title": "Customers & billing",
                "separator": True,
                "collapsible": True,
                "items": [
                    _nav("Organizations", "domain", "organizations", "organization"),
                    _nav("Users", "person", "users", "user"),
                    _nav("Memberships", "group", "organizations", "orgmembership"),
                    _nav("API keys", "key", "organizations", "organizationapikey"),
                    _nav("Subscriptions", "card_membership", "subscriptions", "subscription"),
                    _nav("Plans", "sell", "subscriptions", "plan"),
                    _nav("Modules", "widgets", "organizations", "module"),
                    _nav("Org modules", "tune", "organizations", "organizationmodule"),
                ],
            },
            # 4. Last: running the platform itself.
            {
                "title": "Ops & system",
                "separator": True,
                "collapsible": True,
                "items": [
                    _nav("Email settings", "mail", "common", "emailsettings"),
                    _nav("Extraction settings", "document_scanner", "common", "extractionsettings"),
                    _nav("Maintenance mode", "engineering", "common", "maintenancemode"),
                    _nav("Social links", "share", "common", "sociallink"),
                    _nav("Bill activity log", "history", "common", "billactivity"),
                    {
                        "title": "Background jobs",
                        "icon": "settings_backup_restore",
                        # django-rq is not a model admin, so there is no
                        # changelist to reverse and no per-model permission
                        # to check — staff-only is the best gate available.
                        "link": "/admin/rq/",
                        "permission": lambda request: request.user.is_staff,
                    },
                    {
                        "title": "System",
                        "icon": "monitor_heart",
                        "link": _page_url("admin_system_dashboard"),
                        # Host metrics are superuser-only; the view enforces
                        # the same rule, this only hides a dead-end link.
                        "permission": lambda request: request.user.is_superuser,
                    },
                ],
            },
        ],
    },
}

# ------------------------------------------------------------
# Middleware
# ------------------------------------------------------------
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # WhiteNoise MUST sit directly after SecurityMiddleware. Serves every
    # collected asset under STATIC_URL (admin, unfold, drf_spectacular,
    # rest_framework, etc.) directly from the WSGI process — so we don't
    # rely on nginx being configured to alias /static/ → STATIC_ROOT.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # After AuthenticationMiddleware on purpose: the switch lets staff
    # through, and that needs request.user to be resolved first.
    "apps.common.maintenance.MaintenanceModeMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "waffle.middleware.WaffleMiddleware",
    # CSP and Permissions-Policy for everything Django answers. The SPA's
    # HTML comes from nginx and is covered by the server block instead —
    # see docs/nginx_security_headers.conf.
    "apps.common.security_headers.SecurityHeadersMiddleware",
    # Last, so it wraps the view and sees the real status code it has to
    # record. It refuses what an impersonated session may not do and
    # writes one SupportAccessEvent per impersonated request — including
    # the refusals, which are the most interesting lines in the trail.
    "apps.support.guards.SupportImpersonationMiddleware",
]

# Start the policy in report-only. A CSP that blocks something the admin
# needs takes the admin down, and the way to learn what it needs is to
# watch it report first.
CSP_ENFORCE = env.bool("CSP_ENFORCE", default=False)

# ------------------------------------------------------------
# URLs & WSGI/ASGI
# ------------------------------------------------------------
ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# ------------------------------------------------------------
# Databases (PostgreSQL via DATABASE_URL)
# ------------------------------------------------------------
# Example: DATABASE_URL=postgres://user:pass@localhost:5432/billmunshi
DATABASES = {
    "default": env.db(
        "DATABASE_URL",
        default="sqlite:///" + str(BASE_DIR / "db.sqlite3"),
    )
}

# ------------------------------------------------------------
# Django-RQ Configuration
# ------------------------------------------------------------
RQ_QUEUES = {
    'default': {
        'HOST': env('REDIS_HOST', default='localhost'),
        'PORT': env.int('REDIS_PORT', default=6379),
        'DB': env.int('REDIS_DB', default=0),
        'PASSWORD': env('REDIS_PASSWORD', default=''),
        'DEFAULT_TIMEOUT': 360,
    },
    'high': {
        'HOST': env('REDIS_HOST', default='localhost'),
        'PORT': env.int('REDIS_PORT', default=6379),
        'DB': env.int('REDIS_DB', default=0),
        'PASSWORD': env('REDIS_PASSWORD', default=''),
        'DEFAULT_TIMEOUT': 500,
    },
    'low': {
        'HOST': env('REDIS_HOST', default='localhost'),
        'PORT': env.int('REDIS_PORT', default=6379),
        'DB': env.int('REDIS_DB', default=0),
        'PASSWORD': env('REDIS_PASSWORD', default=''),
        'DEFAULT_TIMEOUT': 500,
    }
}

# ------------------------------------------------------------
# Templates
# ------------------------------------------------------------
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],  # You can store custom HTML templates here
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

# ------------------------------------------------------------
# Auth
# ------------------------------------------------------------
AUTH_USER_MODEL = "users.User"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# ------------------------------------------------------------
# Password Hashers
# ------------------------------------------------------------
PASSWORD_HASHERS = [
    'django.contrib.auth.hashers.PBKDF2PasswordHasher',
    'django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher',
    'django.contrib.auth.hashers.BCryptSHA256PasswordHasher',
    'django.contrib.auth.hashers.BCryptPasswordHasher',
]

# ------------------------------------------------------------
# Internationalization
# ------------------------------------------------------------
LANGUAGE_CODE = "en-us"
TIME_ZONE = env("TIME_ZONE", default="Asia/Kolkata")
USE_I18N = True
USE_TZ = True

# ------------------------------------------------------------
# Static & media
# ------------------------------------------------------------
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"] if (BASE_DIR / "static").exists() else []
# Compressed + hashed static storage via WhiteNoise. Emits assets with
# a content-hash in the filename and long-cache headers — safe to CDN.
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        # `CompressedStaticFilesStorage` (not Manifest) — no strict-hash
        # requirement, so a template referencing an asset that wasn't
        # collected won't 500 the request. Swap to
        # `CompressedManifestStaticFilesStorage` once every static ref
        # is known to resolve.
        "BACKEND": "whitenoise.storage.CompressedStaticFilesStorage",
    },
}

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# ------------------------------------------------------------
# DRF, JWT, Filtering, Schema
# ------------------------------------------------------------
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        # First: it speaks only for tokens whose token_type says
        # "impersonation" and returns None for everything else, so an
        # ordinary login still lands on JWTAuthentication below. The
        # order matters the other way round too — simplejwt's
        # AccessToken refuses an impersonation token outright, so a
        # support token can never be presented as a normal login.
        "apps.support.impersonation.SupportImpersonationAuthentication",
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": (
        "rest_framework.permissions.IsAuthenticated",
    ),
    "DEFAULT_PAGINATION_CLASS": "apps.common.pagination.DefaultPagination",
    "PAGE_SIZE": 25,
    "DEFAULT_FILTER_BACKENDS": (
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ),
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
}

SPECTACULAR_SETTINGS = {
    'TITLE': 'Billmunshi API',
    'DESCRIPTION': 'Billmunshi API Documentation',
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
    'COMPONENT_SPLIT_REQUEST': True,
    # Disable automatic field introspection for problematic cases
    'DISABLE_ERRORS_AND_WARNINGS': True,
    # Temporarily disable enum name overrides to fix the schema generation issue
    'ENUM_NAME_OVERRIDES': {},
}

# ------------------------------------------------------------
# CORS & CSRF
# ------------------------------------------------------------
CORS_ALLOWED_ORIGINS = env.list("CORS_ALLOWED_ORIGINS", default=[])
CORS_ALLOW_CREDENTIALS = True
CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])

# ------------------------------------------------------------
# Email (welcome, verify, reset password, invites).
#
# Runtime credentials live in the DB (see ``apps.common.models.EmailSettings``)
# so they can be rotated from Django admin without a redeploy. The
# settings below are only used as a fallback when the DB row is empty
# or the ``EmailSettings.is_enabled`` flag is off.
# ------------------------------------------------------------
EMAIL_BACKEND = env(
    "EMAIL_BACKEND",
    default="django.core.mail.backends.console.EmailBackend",
)
# Legacy ``.env`` fallback for the SendGrid key — only used when the
# ``EmailSettings`` row hasn't been populated yet.
SENDGRID_API_KEY = env("SENDGRID_API_KEY", default="")
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="Billmunshi <support@billmunshi.com>")
SERVER_EMAIL = env("SERVER_EMAIL", default=DEFAULT_FROM_EMAIL)
# Inbox that receives support-chat messages (Correction 51), in addition to
# the SupportTicketRecipient distribution list managed in admin.
SUPPORT_EMAIL = env("SUPPORT_EMAIL", default="support@billmunshi.com")
# Trusted proxies in front of Django (nginx = 1; CDN/LB + nginx = 2). Used to
# pick the real client IP for rate limits on public forms.
RATE_LIMIT_PROXY_HOPS = env.int("RATE_LIMIT_PROXY_HOPS", default=1)

# Frontend base URL — links in emails (reset password, verify email)
# resolve against this. MUST be set in production.
FRONTEND_URL = env("FRONTEND_URL", default="https://billmunshi.com")
# Public-facing base URL — used in emails/narrations that need a link
# back into the app (bill viewer, admin ticket detail, etc.).
SITE_URL = env("SITE_URL", default=FRONTEND_URL)

# ------------------------------------------------------------
# Cache / Redis (for rate limiting, general cache)
# ------------------------------------------------------------
REDIS_URL = env("REDIS_URL", default="redis://127.0.0.1:6379/1")

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
        # REMOVE the OPTIONS block entirely
        "KEY_PREFIX": "billmunshi",
        "TIMEOUT": 300,
    }
}

# ------------------------------------------------------------
# Logging (concise, JSON‑ready)
# ------------------------------------------------------------
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "%(asctime)s [%(levelname)s] %(name)s %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
    },
    "root": {"handlers": ["console"], "level": "INFO"},
}

# ------------------------------------------------------------
# Django settings niceties
# ------------------------------------------------------------
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_SECURE = env.bool("SESSION_COOKIE_SECURE", default=False)
CSRF_COOKIE_SECURE = env.bool("CSRF_COOKIE_SECURE", default=False)

# ------------------------------------------------------------
# SimpleJWT (override lifetimes via env as needed)
# ------------------------------------------------------------
from datetime import timedelta

# How long a password-reset link stays usable.
#
# Django's default is three days. A reset link is a bearer credential
# for the account — it is sitting in an inbox that may be shared,
# forwarded or backed up, and three days is a long time for that to stay
# live. Two hours is enough for somebody to read their mail and still
# short enough that a leaked message is usually stale.
PASSWORD_RESET_TIMEOUT = env.int("PASSWORD_RESET_TIMEOUT", default=2 * 60 * 60)

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=env.int("JWT_ACCESS_MINUTES", default=30)),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=env.int("JWT_REFRESH_DAYS", default=7)),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "ALGORITHM": "HS256",
    "SIGNING_KEY": SECRET_KEY,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

# ------------------------------------------------------------
# django-waffle defaults (optional)
# ------------------------------------------------------------
WAFFLE_FLAG_DEFAULT = False
WAFFLE_SWITCH_DEFAULT = False
WAFFLE_SAMPLE_DEFAULT = False

# Default: deny framing. The bill-file viewer route opts out per-view via
# @xframe_options_exempt in apps.common.views.serve_bill_file.
X_FRAME_OPTIONS = 'DENY'

# ------------------------------------------------------------
# Upload limits
# ------------------------------------------------------------
# These are four DIFFERENT limits. They used to share one value, which
# left bulk uploads effectively uncapped — a 10-file, 240 MB batch was
# accepted because the only working limit was the 25 MB PER FILE check.
#
# Why the per-request cap is enforced in the view and not here: Django's
# DATA_UPLOAD_MAX_MEMORY_SIZE does NOT count uploaded file bytes. In
# django/http/multipartparser.py the running total is only incremented in
# the FIELD branch; the FILE branch never touches it. So raising it gives
# no protection against large file uploads at all — it only caps ordinary
# form fields. See apps/module/tally/views/bill_helpers.py for the real
# per-request size/count enforcement.

# Per FILE. Enforced by validate_bill_file_size() on the model field and
# again in the upload serializer.
BILL_MAX_UPLOAD_BYTES = env.int("BILL_MAX_UPLOAD_MB", default=25) * 1024 * 1024

# Per REQUEST, across every file in one multipart upload. Enforced in the
# upload view; nothing in Django enforces this for us.
BILL_MAX_UPLOAD_TOTAL_BYTES = (
    env.int("BILL_MAX_UPLOAD_TOTAL_MB", default=60) * 1024 * 1024
)

# Files per REQUEST. Django's own DATA_UPLOAD_MAX_NUMBER_FILES is a blunt
# backstop (it 400s with no useful message), so it is set a little above
# the friendly limit the view reports.
BILL_MAX_UPLOAD_FILES = env.int("BILL_MAX_UPLOAD_FILES", default=15)
DATA_UPLOAD_MAX_NUMBER_FILES = BILL_MAX_UPLOAD_FILES + 5

# Ordinary (non-file) form fields only — see the note above.
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024

# Spill-to-disk threshold for an individual upload. Django's default is
# 2.5 MB. It had been raised to 25 MB, which meant every file was held
# ENTIRELY in memory: a 10-file batch could pin ~250 MB of RAM in one
# worker. Back to the default so anything larger streams to a temp file.
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024

# ------------------------------------------------------------
# Google reCAPTCHA v2 ("I'm not a robot")
# ------------------------------------------------------------
# Guards the two public, unauthenticated forms: /book-demo and
# /auth/register. Setting the secret switches verification on — the same
# convention SENDGRID_API_KEY uses — so dev and CI need no extra flag.
RECAPTCHA_SECRET_KEY = env("RECAPTCHA_SECRET_KEY", default="")

# Tri-state override of the auto-detection above. Leave the env var unset
# for "on when a secret is configured"; set it to force either answer.
_RECAPTCHA_ENABLED_OVERRIDE = env("RECAPTCHA_ENABLED", default="").strip().lower()
RECAPTCHA_ENABLED = (
    None if not _RECAPTCHA_ENABLED_OVERRIDE
    else _RECAPTCHA_ENABLED_OVERRIDE in ("1", "true", "yes", "on")
)

# Seconds to wait on Google's siteverify endpoint. It sits in the request
# path of a form submit, so keep it short.
RECAPTCHA_TIMEOUT = env.float("RECAPTCHA_TIMEOUT", default=5.0)

# When siteverify is unreachable we reject the submission. Set this to
# True to accept instead — trades spam exposure for uptime.
RECAPTCHA_FAIL_OPEN = env.bool("RECAPTCHA_FAIL_OPEN", default=False)

# ------------------------------------------------------------
# Trash retention
# ------------------------------------------------------------
# Days a bill stays recoverable in Trash before `purge_trashed_bills`
# destroys the row and its uploaded file for good. Lowering this makes
# already-trashed bills expire sooner, since the window is measured from
# each bill's own `deleted_at`.
TRASH_RETENTION_DAYS = env.int("TRASH_RETENTION_DAYS", default=30)

# ------------------------------------------------------------
# OpenAI client
# ------------------------------------------------------------
OPENAI_REQUEST_TIMEOUT = env.float("OPENAI_REQUEST_TIMEOUT", default=60.0)
OPENAI_MAX_RETRIES = env.int("OPENAI_MAX_RETRIES", default=2)

# ---------------------------------------------------------------------------
# Extraction route: OCR first, vision as the fallback
# ---------------------------------------------------------------------------
# Off by default. Unset, every bill goes to the vision model as an image,
# exactly as before. Measured on 96 real client bills: indra-ocr reads them
# well (median confidence 0.95) and 71% clear the threshold below, so the
# common path becomes OCR text to a small model and only the rest costs a
# vision call.
EXTRACTION_OCR_FIRST = env.bool("EXTRACTION_OCR_FIRST", default=False)
# A different trade from EXTRACTION_OCR_FIRST, and independent of it.
# Rather than REPLACING the image with OCR text, send both: the text
# carries the characters, the page carries the layout. The image can
# then go at "low" detail, which is a flat 85 tokens against roughly
# 1,200 for a high-detail scan.
#
# Measured on this client's bills: input 1,232 -> 372 tokens, about 27%
# off the call once output is counted (output is the larger half of the
# bill either way). Unlike the OCR-first route this cannot read LESS
# than today — the model still sees the whole page — so the risk is
# confusion from bad OCR text, not blindness.
#
# Off by default until it has been scored against the current route.
EXTRACTION_OCR_ASSIST = env.bool("EXTRACTION_OCR_ASSIST", default=False)
# Per-image detail for the vision call. "low" is only safe alongside
# EXTRACTION_OCR_ASSIST; on its own it would cost accuracy to save
# fractions of a cent.
EXTRACTION_VISION_DETAIL = env.str("EXTRACTION_VISION_DETAIL", default="high")
# Runs the new route alongside the old one and logs what it would have
# produced, while still returning the old result. Costs both calls; meant
# for a few weeks on a subset before EXTRACTION_OCR_FIRST is turned on.
EXTRACTION_OCR_SHADOW = env.bool("EXTRACTION_OCR_SHADOW", default=False)
# Organisations on the rollout list even while EXTRACTION_OCR_FIRST is off.
# Lets the route be proven on one client before it reaches the rest.
EXTRACTION_OCR_ORG_IDS = env.list("EXTRACTION_OCR_ORG_IDS", default=[])
# Split an upload that OCR says is several bills in one file. Needs an OCR
# pass, so it is a no-op wherever indra-ocr is not installed. Off by
# default: a wrong split is visible to the operator, but it is still a
# change in what they see after an upload.
EXTRACTION_SPLIT_BATCHES = env.bool("EXTRACTION_SPLIT_BATCHES", default=False)
# Below this mean OCR confidence the page goes to the vision model instead.
EXTRACTION_OCR_MIN_CONFIDENCE = env.float("EXTRACTION_OCR_MIN_CONFIDENCE", default=0.90)
# A near-empty page read confidently is the handwriting case: send the image.
EXTRACTION_OCR_MIN_CHARS = env.int("EXTRACTION_OCR_MIN_CHARS", default=200)
EXTRACTION_TEXT_MODEL = env.str("EXTRACTION_TEXT_MODEL", default="gpt-4o-mini")
EXTRACTION_VISION_MODEL = env.str("EXTRACTION_VISION_MODEL", default="gpt-4o")

# ------------------------------------------------------------
# Upload screening — "is this actually a bill?"
# ------------------------------------------------------------
# Runs one vision call per uploaded file BEFORE the Draft row is created, so
# a random PDF never becomes a bill. Costs an extra API call and a couple of
# seconds per file; set to False to skip it entirely.
BILL_DOCUMENT_VALIDATION_ENABLED = env.bool(
    "BILL_DOCUMENT_VALIDATION_ENABLED", default=True,
)
# Only refuse a file when the model is at least this confident it is not a
# bill. Raise it to reject less (fewer false rejections, more junk gets in);
# lower it to reject more aggressively.
BILL_DOCUMENT_VALIDATION_MIN_CONFIDENCE = env.float(
    "BILL_DOCUMENT_VALIDATION_MIN_CONFIDENCE", default=0.7,
)
# ------------------------------------------------------------
# Error reporting
# ------------------------------------------------------------
# Without this, a production failure was visible only when a client sent
# a screenshot of the toast. Enabled by setting SENTRY_DSN; with no DSN
# nothing is sent and nothing is imported, so a deployment that does not
# want it carries no agent at all.
#
# send_default_pii stays off: bills carry supplier names, GSTINs and
# amounts, and that data belongs in the database, not in an error tracker.
SENTRY_DSN = env.str("SENTRY_DSN", default="")
if SENTRY_DSN:
    try:
        import sentry_sdk
        from sentry_sdk.integrations.django import DjangoIntegration
        from sentry_sdk.integrations.logging import LoggingIntegration

        sentry_sdk.init(
            dsn=SENTRY_DSN,
            integrations=[
                DjangoIntegration(),
                LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
            ],
            environment=env.str("SENTRY_ENVIRONMENT", default="production"),
            release=env.str("SENTRY_RELEASE", default=""),
            traces_sample_rate=env.float("SENTRY_TRACES_SAMPLE_RATE", default=0.0),
            send_default_pii=False,
        )
    except ImportError:  # pragma: no cover - the package is optional
        import warnings

        warnings.warn("SENTRY_DSN is set but sentry-sdk is not installed.")
