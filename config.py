from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # -- LLM --
    # Required in all modes. The only API called during DEMO_MODE.
    # Use either ANTHROPIC_API_KEY or OPENROUTER_API_KEY
    ANTHROPIC_API_KEY: str = ""
    OPENROUTER_API_KEY: str = ""

    # -- Intercom --
    # Required for live dispatch. Not needed when DEMO_MODE=true.
    INTERCOM_ACCESS_TOKEN: str = ""
    INTERCOM_TOKEN: str = ""
    INTERCOM_WEBHOOK_SECRET: str = "demo_secret"
    INTERCOM_ADMIN_ID: str = ""

    # -- Slack --
    # Required for live escalation posting. Not needed in DEMO_MODE.
    SLACK_BOT_TOKEN: str = ""
    SLACK_ESCALATION_CHANNEL: str = "#nexus-alerts"
    SLACK_CHANNEL: str = "#nexus-alerts"

    # -- Coral sources --
    # Used by Coral Protocol CLI for live data source auth.
    # Not needed when DEMO_MODE=true - mock fixtures are used instead.
    SENTRY_ORG_SLUG: str = ""
    GITHUB_TOKEN: str = ""
    LINEAR_API_KEY: str = ""

    # -- Behaviour --
    # DEMO_MODE=true -> use mock JSON fixtures, skip all external API calls
    # except Anthropic. Set this to true for all local dev and demo day.
    DEMO_MODE: bool = False

    # Confidence below this triggers Slack escalation in dispatch_agent.
    CONFIDENCE_THRESHOLD: int = 70
    DATABASE_URL: str = "sqlite:///nexus.db"

    # -- Tenancy & storage --
    CONTROL_DATABASE_URL: str = "sqlite:///data/control.db"
    TENANTS_DATA_DIR: str = "data/tenants"
    DEFAULT_TENANT_SLUG: str = "default"

    # -- Tenant secrets --
    # Optional 32-byte encryption master key (64-char hex or base64) via env var
    # for stateless PaaS hosts (e.g. Render/Fly) without mounted secret files.
    NEXUS_MASTER_KEY: str = ""
    NEXUS_MASTER_KEY_FILE: str = "/etc/nexus/secrets/master.key"
    ENFORCE_KEY_FILE_PERMISSIONS: bool = False

    # -- Production / deployment --
    # Base domain for tenant subdomains, for example example.com.
    BASE_DOMAIN: str = ""
    # Single-host multi-tenant mode for free *.vercel.app / single-hostname
    # deployments without wildcard DNS (when BASE_DOMAIN is empty).
    SINGLE_HOST_MODE: bool = False
    # Comma-separated hostnames. Wildcards such as *.example.com are supported.
    ALLOWED_HOSTS: str = "localhost,127.0.0.1,testserver"
    # Production mode disables API docs, forces HSTS, and enables safe defaults.
    PRODUCTION_MODE: bool = False
    # Allows sha256=demo_bypass only for local development with no base domain.
    LOCAL_DEV_BYPASS: bool = False
    # Comma-separated browser origins. Wildcard "*" is rejected.
    CORS_ALLOW_ORIGINS: str = ""
    MAX_REQUEST_BYTES: int = 1_048_576
    RATE_LIMIT_ENABLED: bool = False
    RATE_LIMIT_PER_MINUTE: int = 120
    WEBHOOK_RATE_LIMIT_PER_MINUTE: int = 60
    READY_MIN_FREE_BYTES: int = 104_857_600
    SECURE_HEADERS: bool = True
    DOCS_ENABLED: bool = True
    LOG_LEVEL: str = "INFO"
    # Set true only when Caddy or another trusted proxy sets X-Forwarded-For.
    TRUST_PROXY_HEADERS: bool = False

    # -- Auth & self-serve signup --
    SIGNUP_ENABLED: bool = True
    SESSION_TTL_HOURS: int = 168
    SESSION_COOKIE_NAME: str = "__Secure-nexus_session"
    ADMIN_SESSION_COOKIE_NAME: str = "__Secure-nexus_admin_session"
    ADMIN_SUBDOMAIN: str = "admin"
    EMAIL_PROVIDER: str = "none"
    EMAIL_FROM: str = "noreply@localhost"
    BREVO_API_KEY: str = ""
    RESEND_API_KEY: str = ""
    TURNSTILE_ENABLED: bool = False
    TURNSTILE_SECRET_KEY: str = ""
    TURNSTILE_SITE_KEY: str = ""
    DAILY_TENANT_SIGNUP_CAP: int = 25
    AUTH_RATE_LIMIT_PER_MINUTE: int = 20
    LOGIN_LOCKOUT_THRESHOLD: int = 5
    LOGIN_LOCKOUT_MINUTES: int = 15
    APP_PUBLIC_SCHEME: str = "https"
    # Optional canonical public base URL (e.g. https://nexus.vercel.app) used for
    # email links and OIDC callbacks when BASE_DOMAIN is not configured.
    APP_PUBLIC_URL: str = ""

    # -- MFA (TOTP) & OIDC SSO --
    OIDC_ENABLED: bool = False
    OIDC_GOOGLE_CLIENT_ID: str = ""
    OIDC_GOOGLE_CLIENT_SECRET: str = ""
    OIDC_MICROSOFT_CLIENT_ID: str = ""
    OIDC_MICROSOFT_CLIENT_SECRET: str = ""
    OIDC_MICROSOFT_TENANT: str = "common"
    MFA_CHALLENGE_TTL_SECONDS: int = 300
    TOTP_ISSUER: str = "NEXUS"

    # -- Durable jobs & worker --
    JOB_MAX_CONCURRENCY: int = 2
    JOB_LEASE_SECONDS: int = 120
    JOB_MAX_ATTEMPTS: int = 3
    JOB_POLL_INTERVAL_SECONDS: float = 1.0
    JOB_BACKOFF_BASE_SECONDS: float = 5.0
    JOB_WORKER_ENABLED: bool = True

    class Config:
        env_file = ".env"


settings = Settings()
