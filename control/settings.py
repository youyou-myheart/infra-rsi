import os
import tempfile
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
SECRET_KEY = os.environ["RSI_SECRET_KEY"]
DEBUG = False
ALLOWED_HOSTS = os.getenv("RSI_HOSTS", "localhost,127.0.0.1").split(",")
ROOT_URLCONF = "control.urls"
INSTALLED_APPS = ["django.contrib.admin", "django.contrib.auth", "django.contrib.contenttypes",
                  "django.contrib.sessions", "django.contrib.messages", "django.contrib.staticfiles", "work"]
MIDDLEWARE = ["django.middleware.security.SecurityMiddleware", "django.contrib.sessions.middleware.SessionMiddleware",
              "django.middleware.common.CommonMiddleware", "django.middleware.csrf.CsrfViewMiddleware",
              "django.contrib.auth.middleware.AuthenticationMiddleware", "django.contrib.messages.middleware.MessageMiddleware",
              "work.accounts.WorkspaceMiddleware",
              "work.permissions.AccessMiddleware",
              "django.middleware.clickjacking.XFrameOptionsMiddleware"]
TEMPLATES = [{"BACKEND": "django.template.backends.django.DjangoTemplates", "APP_DIRS": True, "DIRS": [BASE_DIR / "templates"],
              "OPTIONS": {"context_processors": ["django.template.context_processors.request",
                          "django.contrib.auth.context_processors.auth", "django.contrib.messages.context_processors.messages"]}}]
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": os.getenv("RSI_DB", BASE_DIR / "local.sqlite3"),
                         "TEST": {"NAME": os.getenv("RSI_TEST_DB", str(Path(tempfile.gettempdir()) / f"infra-rsi-tests-{os.getpid()}.sqlite3"))},
                         "OPTIONS": {"transaction_mode": "IMMEDIATE", "timeout": 15}}}
STATIC_URL = "/static/"
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LANGUAGE_CODE = "zh-hans"
LOCAL_OPERATORS = {name.strip() for name in os.getenv("RSI_LOCAL_OPERATORS", "").split(",") if name.strip()}
LOCAL_RUNNER_URL = os.getenv("RSI_LOCAL_URL", "http://127.0.0.1:8000")
LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/accounts/login/"
SECURE_REFERRER_POLICY = "same-origin"
EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = os.getenv("RSI_EMAIL_HOST", "localhost")
EMAIL_PORT = int(os.getenv("RSI_EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.getenv("RSI_EMAIL_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("RSI_EMAIL_PASSWORD", "")
EMAIL_USE_TLS = os.getenv("RSI_EMAIL_TLS", "1") == "1"
EMAIL_TIMEOUT = 10
DEFAULT_FROM_EMAIL = os.getenv("RSI_FROM_EMAIL", "rsi@localhost")
PASSWORD_RESET_TIMEOUT = 3600
SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = os.getenv("RSI_HTTPS", "0") == "1"
STATIC_ROOT = BASE_DIR / "staticfiles"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
