"""
SRIBEESonline FastAPI Backend - Application Settings

Pydantic-based settings management with environment variable support.
Supports multiple environments: development, staging, production.
"""
from functools import lru_cache
from pathlib import Path
from typing import List, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Get the project root directory (where .env is located)
_PROJECT_ROOT = Path(__file__).parent.parent.parent
_ENV_FILE = _PROJECT_ROOT / ".env"


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=str(_ENV_FILE),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # =========================================================================
    # Application Settings
    # =========================================================================
    app_name: str = Field(default="SRIBEESonline API", description="Application name")
    app_env: str = Field(default="development", description="Environment (development/staging/production)")
    debug: bool = Field(default=False, description="Debug mode")
    api_version: str = Field(default="v1", description="API version prefix")

    # WhatsApp is opt-in. Secrets are server environment values only.
    whatsapp_enabled: bool = False
    whatsapp_verify_token: str = Field(default="", repr=False)
    whatsapp_app_secret: str = Field(default="", repr=False)
    whatsapp_access_token: str = Field(default="", repr=False)
    whatsapp_phone_number_id: str = Field(default="", pattern=r"^\d*$")
    whatsapp_graph_version: str = Field(default="", pattern=r"^(v\d+\.\d+)?$")

    # =========================================================================
    # Wallet & Cashback
    # =========================================================================
    cashback_rate: float = Field(
        default=0.01,
        ge=0.0,
        le=1.0,
        description=(
            "Platform default cashback rate (0.01 = 1%). Last resort only: a "
            "product's cashback_percentage overrides this, and a branch's "
            "override beats both."
        ),
    )
    wallet_currency: str = Field(default="LKR", description="Wallet currency code")
    # Enable after Express schema/API and Finance rider_cash_change posting are deployed.
    rider_wallet_change_enabled: bool = False
    loyalty_spend_per_point: float = Field(
        default=1000.0,
        gt=0,
        description=(
            "Rupees of order value (excluding delivery) per loyalty point. "
            "Fallback only: the Super Admin's platform setting overrides it."
        ),
    )

    # =========================================================================
    # Referrals
    # =========================================================================
    referral_commission_percent: float = Field(
        default=2.0,
        ge=0.0,
        le=100.0,
        description=(
            "UNUSED since migration 081: commission is per product now "
            "(products / branch_inventory.referral_commission_percentage). "
            "Kept so an environment that still sets it does not fail to boot."
        ),
    )
    referral_level2_percent: float = Field(
        default=1.0,
        ge=0.0,
        le=100.0,
        description=(
            "UNUSED since migration 081: the Master Partner earns "
            "app_settings.referral_level2_share of the direct Partner's "
            "commission. Kept "
            "so an environment that still sets it does not fail to boot."
        ),
    )
    referral_code_length: int = Field(
        default=8,
        ge=6,
        le=12,
        description="Length of generated invite codes. Shorter is easier to "
                    "share but easier to enumerate; 8 over a 31-char alphabet "
                    "is ~10^12 combinations.",
    )

    # =========================================================================
    # Order Pricing
    # =========================================================================
    # No delivery fee here: the delivery charge is SribeesExpress's quote for
    # each parcel (app/services/pricing_service.py). A FLAT_DELIVERY_FEE left in
    # an environment file is ignored, not an error.
    delivery_plans_required: bool = Field(
        default=False,
        description=(
            "Delivery payment plans (owner 2026-12-05). False while released apps that do not "
            "send payment_plan are still in use: such a checkout is placed the old way. True "
            "after mobile_minimum_version moves to the release that sends a plan: a checkout "
            "without one maps COD to full_cod and refuses an online method."
        ),
    )
    cart_delivery_quote_cache_seconds: int = Field(
        default=600,
        ge=0,
        le=1500,
        description=(
            "How long the cart screen reuses a SribeesExpress delivery quote for the same "
            "account, postal city, weight and payment method. Kept under the courier's "
            "30-minute quote lifetime; checkout always asks for a fresh one."
        ),
    )
    courier_postal_city_sync_hours: int = Field(
        default=6,
        ge=0,
        le=168,
        description=(
            "How often the SribeesExpress postal city list is pulled into the directory "
            "(app/services/courier_coverage_worker.py). 0 turns the loop off; saving a "
            "courier key still syncs at once."
        ),
    )
    order_tax_rate: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="Tax rate applied to the discounted subtotal (0.0 = none)",
    )

    # =========================================================================
    # Sentry Error Tracking
    # =========================================================================
    sentry_dsn: Optional[str] = Field(default=None, description="Sentry DSN for error tracking")
    sentry_traces_sample_rate: float = Field(default=0.1, description="Sentry traces sample rate (0.0-1.0)")
    sentry_profiles_sample_rate: float = Field(default=0.1, description="Sentry profiles sample rate (0.0-1.0)")

    # =========================================================================
    # Server Settings
    # =========================================================================
    # Inside the container; the published port is loopback-only (see
    # docker-compose.prod-contabo.yml), so this is not an exposure.
    host: str = Field(default="0.0.0.0", description="Server host")  # nosec B104
    port: int = Field(default=8000, description="Server port")
    workers: int = Field(default=4, description="Number of worker processes")

    # =========================================================================
    # PostgreSQL Database Settings
    # =========================================================================
    database_url: str = Field(
        default="postgresql+asyncpg://postgres:password@localhost:5432/sribeesonline",
        description="PostgreSQL async connection URL"
    )
    database_pool_size: int = Field(default=20, description="Database connection pool size")
    database_max_overflow: int = Field(default=10, description="Max overflow connections")
    database_pool_timeout: int = Field(default=30, description="Pool timeout in seconds")
    database_echo: bool = Field(default=False, description="Echo SQL queries (debug)")

    # Backward compatibility with legacy env vars
    database_host: str = Field(default="localhost", description="Database host")
    database_port: int = Field(default=5432, description="Database port")
    database_name: str = Field(default="sribeesonline", description="Database name")
    database_user: str = Field(default="postgres", description="Database user")
    database_password: str = Field(default="", description="Database password")

    @property
    def async_database_url(self) -> str:
        """Build async database URL from components if DATABASE_URL not set."""
        if self.database_url and "asyncpg" in self.database_url:
            return self.database_url
        return (
            f"postgresql+asyncpg://{self.database_user}:{self.database_password}"
            f"@{self.database_host}:{self.database_port}/{self.database_name}"
        )

    # =========================================================================
    # Redis Settings
    # =========================================================================
    redis_url: str = Field(
        default="redis://localhost:6379/0",
        description="Redis connection URL"
    )
    redis_host: str = Field(default="localhost", description="Redis host")
    redis_port: int = Field(default=6379, description="Redis port")
    redis_password: Optional[str] = Field(default=None, description="Redis password")
    redis_db: int = Field(default=0, description="Redis database number")

    @property
    def redis_connection_url(self) -> str:
        """Build Redis URL from components if REDIS_URL not set."""
        if self.redis_url:
            return self.redis_url
        if self.redis_password:
            return f"redis://:{self.redis_password}@{self.redis_host}:{self.redis_port}/{self.redis_db}"
        return f"redis://{self.redis_host}:{self.redis_port}/{self.redis_db}"

    # =========================================================================
    # JWT Settings
    # =========================================================================
    jwt_secret_key: str = Field(
        default="your-secret-key-change-in-production",
        description="JWT secret key"
    )
    jwt_algorithm: str = Field(default="HS256", description="JWT algorithm")
    credential_encryption_key: str = Field(
        default="",
        description=(
            "Fernet key (urlsafe-base64, 32 bytes) that encrypts third-party credentials "
            "stored in the database -- see app/core/crypto.py. Generate once with "
            "Fernet.generate_key(). Left empty it is derived from JWT_SECRET_KEY, which "
            "works but ties the two together: rotating the JWT secret would then make "
            "stored credentials unreadable."
        ),
    )
    jwt_access_token_expire_minutes: int = Field(default=15, description="Access token expiry (minutes)")
    jwt_refresh_token_expire_days: int = Field(default=7, description="Refresh token expiry (days)")

    # Backward compatibility with Express backend
    jwt_access_expiry: str = Field(default="15m", description="Access token expiry string")
    jwt_refresh_expiry: str = Field(default="7d", description="Refresh token expiry string")

    # Phone numbers that may sign in with the fixed test OTP instead of a real
    # one: testers and the store reviewers' demo accounts. Comma-separated, in
    # any shape normalize_mobile accepts. EMPTY BY DEFAULT, which means no
    # number can -- the code used to work for every phone in production, which
    # let anyone sign in as any phone-registered customer (SEC-001).
    otp_test_phones: str = Field(
        default="",
        description="Comma-separated mobile numbers allowed to use the test OTP",
    )

    # =========================================================================
    # SMS (one-time codes)
    # =========================================================================
    # Which company carries the texts (app/services/sms_gateway.py). "console"
    # only logs them, so no environment spends credit until it is switched on.
    sms_provider: str = Field(default="console", description="console | textlk")
    textlk_api_token: str = Field(default="", description="Text.lk API v3 token")
    textlk_sender_id: str = Field(default="TextLKDemo", description="Approved Text.lk sender ID")
    textlk_base_url: str = Field(default="https://app.text.lk/api/v3")
    # The sending limits are NOT environment settings: the per-number and
    # per-address rules are code (OTPService), identical on every server, and
    # the daily total is the Super Admin's (SMS page, app_settings).


    # =========================================================================
    # Email Settings
    # =========================================================================
    # Used only by app/services/email_sender.py (partner password reset).
    # Until MAIL_USERNAME and MAIL_PASSWORD are set, no mail goes out.
    partner_portal_url: str = Field(default="https://referral.sribeesonline.com", description="Public HTTPS Partner Portal origin for invitation links")
    mail_from: str = Field(default="noreply@sribeesonline.com", description="From email address")
    mail_from_name: str = Field(default="Sribees Online", description="From name")
    mail_server: str = Field(default="smtp.gmail.com", description="SMTP server")
    mail_port: int = Field(default=587, description="SMTP port")
    mail_username: str = Field(default="", description="SMTP username")
    mail_password: str = Field(default="", description="SMTP password")
    mail_starttls: bool = Field(default=True, description="Use STARTTLS")
    mail_ssl_tls: bool = Field(default=False, description="Use SSL/TLS")

    # Backward compatibility
    email_from: Optional[str] = Field(default=None)
    email_host: Optional[str] = Field(default=None)
    email_port: Optional[int] = Field(default=None)
    email_user: Optional[str] = Field(default=None)
    email_password: Optional[str] = Field(default=None)

    # =========================================================================
    # Stripe Payment Settings
    # =========================================================================
    stripe_secret_key: str = Field(default="", description="Stripe secret key")
    stripe_publishable_key: str = Field(default="", description="Stripe publishable key")
    stripe_webhook_secret: str = Field(default="", description="Stripe webhook secret")

    # =========================================================================
    # Marx IPG Payment Gateway
    # =========================================================================
    marx_ipg_base_url: str = Field(
        default="https://payment.api.dev.marxpos.com",
        description="Marx IPG API base URL. Sandbox default; prod is https://payment.v4.api.marx.lk",
    )
    marx_ipg_api_key: str = Field(default="", description="Marx merchant-api-key (server-side secret)")
    marx_ipg_return_url: str = Field(
        default="",
        description="Backend URL Marx redirects the shopper back to after 3DS, e.g. https://api.sribees.lk/api/v1/payments/marx/return",
    )
    marx_ipg_valid_time_limit_hours: int = Field(
        default=2, description="validTimeLimit (hours) sent at order creation (doc section 5.1)"
    )
    marx_ipg_timeout_seconds: float = Field(default=15.0, description="HTTP timeout for Marx API calls")
    marx_gateway_methods_enabled: bool = Field(
        default=False,
        description=(
            "Whether MARX_OTHER/MARX_AMEX/MARX_BANK appear in GET /payment-methods. "
            "The backend can create/confirm Marx orders as soon as it's deployed, "
            "but only the UPDATED mobile app knows how to act on payment_redirect_url. "
            "Keep this off until that app release has rolled out -- a backend deploy "
            "ships instantly, a Flutter app release does not."
        ),
    )

    # =========================================================================
    # Online payments (app/payments) -- any gateway
    # =========================================================================
    payment_hold_minutes: int = Field(
        default=60,
        ge=10,
        description=(
            "How long an unpaid card / bank-transfer order holds its stock, coupon and "
            "wallet money. The customer can pay (or pay again) until then; after it the "
            "order is cancelled and everything held is released."
        ),
    )
    payment_attempt_grace_minutes: int = Field(
        default=20,
        ge=5,
        description=(
            "A try started near the end of the hold still gets this long to finish "
            "before the order is cancelled -- nobody is cut off mid-3DS."
        ),
    )
    payment_retry_wait_minutes: int = Field(
        default=10,
        ge=1,
        description=(
            "After a payment try starts, how long before the customer may start another. "
            "A bank transfer takes a few minutes to be confirmed; offering 'Pay now' in "
            "that time made a customer pay twice (owner, 2026-12-05)."
        ),
    )
    payment_pending_block_minutes: int = Field(
        default=20,
        ge=1,
        description=(
            "A try the bank still reports as pending blocks a new try for this long after "
            "it started; after it the try is taken as abandoned on the bank's page."
        ),
    )
    payment_max_attempts: int = Field(
        default=5,
        ge=1,
        description="Tries per order. Stops a script cycling the gateway on one order.",
    )

    # =========================================================================
    # Courier Integration -- SribeesExpress
    # (see fastapi_backend/docs/SRIBEESEXPRESS_ECOMMERCE_API.md)
    # =========================================================================
    # The base URL and the merchant keys are NOT settings. They live in the
    # database and are managed from Settings -> Courier, because:
    #
    #   * the sandbox -> live switch is the change most likely to be made under
    #     time pressure, and requiring a redeploy for it is how a launch slips;
    #   * a branch can hold its own SribeesExpress merchant account, and one
    #     environment variable cannot express "per branch, per environment";
    #   * the base URL is not a secret -- anyone holding a key already knows
    #     which host it belongs to -- so there was never a reason for it to be
    #     deployment config in the first place.
    #
    # The keys are encrypted at rest (app/core/crypto.py) with
    # CREDENTIAL_ENCRYPTION_KEY above; see app/services/courier_credentials.py
    # for how a call resolves branch -> account -> environment.
    # Sribees Finance (separate accounting app) -- see app/services/finance_outbox.py
    # and app/api/finance_internal.py.
    return_fee_charged_to_customer: bool = Field(
        default=False,
        description=(
            "Deduct SribeesExpress's return fee from a courier-collected return's refund "
            "(owner, 2026-10-27). Switch on once the app that shows the fee is in the stores."
        ),
    )
    finance_outbox_enabled: bool = Field(
        default=False,
        description="Write finance_outbox events with every money and stock change (ships dark).",
    )
    finance_service_token_sha256: str = Field(
        default="",
        description=(
            "SHA-256 (hex) of the token Sribees Finance presents on /internal/finance/*. "
            "Empty = those routes do not exist (404)."
        ),
    )
    finance_allowed_ips: str = Field(
        default="",
        description="Comma-separated IPs/CIDRs allowed to call /internal/finance/* (empty = any peer).",
    )
    # Sribees Supply (supplier price lists / purchasing) -- app/api/supply_internal.py.
    supply_service_token_sha256: str = Field(
        default="",
        description=(
            "SHA-256 (hex) of the token Sribees Supply presents on /internal/supply/*. "
            "Empty = those routes do not exist (404)."
        ),
    )
    supply_allowed_ips: str = Field(
        default="",
        description="Comma-separated IPs/CIDRs allowed to call /internal/supply/* (empty = any peer).",
    )
    # Pack scan (Supply joint-go-live plan, phase E): packers scan each unit's QR label and
    # Sribees Supply checks it at once. Off = packing works as before (ships dark).
    supply_pack_scan_enabled: bool = Field(
        default=False,
        description="Every unit must be scanned (QR label, checked by Sribees Supply) before an order is packed.",
    )
    supply_api_url: str = Field(
        default="",
        description="Sribees Supply's internal address (Docker network), e.g. http://sribees-supply-api:8000.",
    )
    supply_pick_token: str = Field(
        default="",
        description="Bearer token Online presents on Supply's /internal/online/* (Supply keeps its SHA-256).",
    )
    supply_stock_in_enabled: bool = Field(
        default=False,
        description=(
            "Let Sribees Supply add received goods to a branch's stock "
            "(POST /internal/supply/receipts). Off = that route does not exist (404)."
        ),
    )
    supply_partner_enabled: bool = Field(
        default=False,
        description=(
            "Let Sribees Supply's fulfilment partner set the branch price and stock of a "
            "branch's Other Products (PUT /internal/supply/partner-*). Off = those routes do "
            "not exist (404) and no price is locked."
        ),
    )
    finance_stock_authority: bool = Field(
        default=False,
        description=(
            "Online's half of the stock switch: when on AND the owner has switched it on in "
            "Sribees Finance, Finance's pushes set the shop's stock. Either half off = Online "
            "keeps its own stock (the parallel run)."
        ),
    )
    courier_webhook_secret: str = Field(
        default="",
        description=(
            "HMAC-SHA256 secret from POST /ecommerce/webhook-endpoints, shown once at "
            "registration. Used to verify X-Sribees-Signature on inbound pushes "
            "(contract section 10.3). Replaces the old shared courier_inbound_api_key."
        ),
    )
    courier_webhook_tolerance_seconds: int = Field(
        default=300,
        description="Reject a signed webhook whose t= timestamp is older than this (replay window).",
    )
    courier_request_timeout_seconds: float = Field(
        default=3.0,
        description="Per-request timeout. One retry on timeout/5xx, never on 4xx.",
    )
    courier_sync_batch_limit: int = Field(
        default=100,
        description="Page size for the GET /ecommerce/shipments reconciliation sweep (contract section 7a).",
    )
    # 4, not 3: SribeesExpress accepts 4-6 digits and rejects anything shorter
    # at booking (contract section 7). The old default of 3 only ever worked
    # because DeliveryVerificationService clamps it up to 4 — so the setting
    # said one thing and the codes said another. 6 is the safer operational
    # choice (10^6 guesses vs 10^4), but the 5-attempt lockout is what actually
    # bounds guessing, so this stays at the contract minimum rather than
    # silently changing the length of codes already in flight.
    delivery_verification_code_digits: int = Field(
        default=4, ge=4, le=6, description="Delivery handover code length (SribeesExpress accepts 4-6)"
    )
    delivery_verification_max_attempts: int = Field(default=5, description="Wrong-code attempts before lockout")

    # =========================================================================
    # Firebase Cloud Messaging (FCM) Settings
    # =========================================================================
    firebase_credentials_path: Optional[str] = Field(
        default=None,
        description="Path to Firebase service account JSON file"
    )
    firebase_credentials_json: Optional[str] = Field(
        default=None,
        description=(
            "The service account JSON itself, as a string. Preferred over "
            "firebase_credentials_path in a container: it lives with every "
            "other secret in the deploy's env file instead of needing a file "
            "written to the host and a volume mounted to the right path. A "
            "mount that silently fails leaves push notifications dead with no "
            "error anywhere."
        ),
    )
    fcm_server_key: Optional[str] = Field(
        default=None,
        description="FCM server key (deprecated, use service account)"
    )

    # Legacy Expo Push (deprecated - use FCM)
    expo_access_token: str = Field(default="", description="Expo push notification token (deprecated)")

    # =========================================================================
    # Share Links (Android App Links + Play Store fallback)
    # =========================================================================
    android_package_name: str = Field(
        default="com.sribeesonline.sribees_mobile",
        description="Android applicationId the /p/{id} share links open",
    )
    share_canonical_hosts: str = Field(
        default="api.sribeesonline.com=www.sribeesonline.com,api.sribees.com=www.sribeesonline.com",
        description=(
            "Comma-separated api_host=public_host pairs. A share page served on "
            "api_host names public_host as its og:url, so Facebook shows the "
            "shop's own address; public_host must proxy /p/* back here."
        ),
    )
    android_sha256_cert_fingerprints: str = Field(
        default="",
        description=(
            "Comma-separated SHA-256 signing-cert fingerprints served in "
            "/.well-known/assetlinks.json (Play App Signing key + upload key). "
            "Empty = App Links stay unverified; links still work via the "
            "intent:// fallback on the share page."
        ),
    )

    # =========================================================================
    # CORS Settings
    # =========================================================================
    cors_origins: List[str] = Field(
        default=[
            "http://localhost:3001",
            "http://localhost:19006",
            "http://localhost:8081",
            # Production web/admin origins (also covered by cors_origin_regex).
            "https://sribees.com",
            "https://www.sribees.com",
            "https://admin.sribees.com",
        ],
        description="Allowed CORS origins"
    )
    # Origins allowed by pattern, on top of the list above. A setting rather
    # than a constant so the development server can take a frontend
    # developer's own Vercel and Netlify previews (CORS_ORIGIN_REGEX in its
    # environment) while production keeps to this default.
    cors_origin_regex: str = Field(
        default=(
            r"https://([a-z0-9-]+\.)*sribees\.com"
            r"|https://(www\.|referral\.|admin\.)?sribeesonline\.com"
        ),
        description="Pattern an allowed CORS origin must match in full",
    )
    cors_allow_credentials: bool = Field(default=True, description="Allow credentials")
    cors_allow_methods: List[str] = Field(default=["*"], description="Allowed methods")
    cors_allow_headers: List[str] = Field(default=["*"], description="Allowed headers")

    # Backward compatibility
    frontend_url: str = Field(default="http://localhost:3001", description="Frontend URL")

    @field_validator("cors_origins", mode="before")
    @classmethod
    def parse_cors_origins(cls, v):
        """Parse CORS origins from string or list."""
        if isinstance(v, str):
            v = v.strip("'\"").strip()
            import json
            try:
                return json.loads(v)
            except json.JSONDecodeError:
                return [origin.strip("'\"[] ") for origin in v.split(",")]
        return v

    # =========================================================================
    # Rate Limiting Settings
    # =========================================================================
    rate_limit_per_minute: int = Field(default=60, description="Requests per minute")
    rate_limit_auth_per_minute: int = Field(default=10, description="Auth requests per minute")
    rate_limit_password_reset_per_hour: int = Field(default=3, description="Password reset per hour")

    # Backward compatibility
    rate_limit_window_ms: int = Field(default=900000, description="Rate limit window (ms)")
    rate_limit_max_requests: int = Field(default=100, description="Max requests per window")

    # =========================================================================
    # File Upload Settings
    # =========================================================================
    max_file_size: int = Field(default=5242880, description="Max file size (5MB)")
    upload_dir: str = Field(default="./uploads", description="Upload directory")
    allowed_extensions: List[str] = Field(
        default=["jpg", "jpeg", "png", "gif", "webp"],
        description="Allowed file extensions"
    )

    # =========================================================================
    # Logging Settings
    # =========================================================================
    log_level: str = Field(default="INFO", description="Log level")
    log_format: str = Field(
        default="<green>{time:YYYY-MM-DD HH:mm:ss}</green> | <level>{level: <8}</level> | <cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - <level>{message}</level>",
        description="Loguru format"
    )
    log_file: Optional[str] = Field(default="logs/app.log", description="Log file path")
    log_rotation: str = Field(default="10 MB", description="Log rotation size")
    log_retention: str = Field(default="7 days", description="Log retention period")

    # =========================================================================
    # Gemini AI Settings
    # =========================================================================
    gemini_api_key: Optional[str] = Field(
        default=None,
        description="Google Gemini API key (assistant, briefings, keyword suggestions)"
    )
    gemini_generation_model: str = Field(
        default="gemini-flash-latest",
        description=(
            "Gemini text-generation model name (admin keyword suggestions). "
            "Uses Google's rolling 'latest flash' alias rather than a pinned "
            "version, since pinned free-tier model names get retired."
        )
    )
    gemini_keyword_daily_limit: int = Field(
        default=100,
        ge=0,
        description=(
            "Most AI keyword suggestions the admin panel may request per day "
            "(Asia/Colombo), across all admins. Repeats of the same product "
            "are served from a 30-day cache and do not count. 0 turns the "
            "feature off. The hard ceiling on what this feature can cost."
        ),
    )
    gemini_chat_thinking_budget: int = Field(
        default=0,
        ge=-1,
        description=(
            "Output tokens the shopping assistant may spend 'thinking' before "
            "its visible answer. Flash bills these as output, and the chat "
            "asks for a classify-and-extract plan rather than reasoning, so "
            "the default is 0 (off). Raise it if intent accuracy drops; -1 "
            "hands the budget back to the model."
        ),
    )
    gemini_chat_history_turns: int = Field(
        default=6,
        ge=1,
        le=20,
        description=(
            "Conversation turns kept and re-sent on every chat message. Every "
            "turn is prompt tokens paid for again on the next message, and "
            "product follow-ups already carry their own search_context, so "
            "this is deliberately short."
        ),
    )
    assistant_agent_v2: bool = Field(
        default=True,
        description=(
            "Answer free-text chat with the tool-using agent "
            "(app/services/assistant_agent.py): the model calls catalogue, "
            "order, basket and help tools, sees their results and then writes "
            "the reply. False = the single-call planner in chat_service "
            "(the way back if the agent misbehaves; on since 2026-10-25)."
        ),
    )
    assistant_daily_budget_lkr: float = Field(
        default=100.0,
        ge=0,
        description=(
            "Most one customer's chat may spend on model calls per day "
            "(Asia/Colombo), in LKR at list price (app/services/chat_budget.py). "
            "Past it the fast path and search still answer and the rest gets a "
            "quiet 'resting' reply; the customer is never told the amount. "
            "0 = no ceiling. The owner chose Rs 100 (2026-11-02)."
        ),
    )
    assistant_agent_max_rounds: int = Field(
        default=4,
        ge=2,
        le=6,
        description="Model calls allowed per chat turn in the agent; the last one must answer.",
    )
    hybrid_mode: str = Field(
        default="active",
        description=(
            "The free fast path in front of the model (app/services/hybrid): "
            "'off'; 'shadow' = work out the fast plan and record it next to "
            "the model's, but let the model answer; 'active' = answer with "
            "the fast plan when a rule is sure."
        ),
    )
    hybrid_disabled_rules: str = Field(
        default="",
        description="Comma-separated fast-path rules or rule families to send to the model instead, e.g. 'cart,orders.track'.",
    )
    hybrid_canary_rate: float = Field(
        default=0.02,
        ge=0,
        le=1,
        description=(
            "Share of fast-path answers re-checked by the model in the background "
            "(app/services/hybrid/canary.py); each check is one paid model turn. "
            "0 = off. The owner chose 2 % (2026-10-25)."
        ),
    )
    batch_expiry_enabled: bool = Field(
        default=False,
        description=(
            "Take a stock batch's remaining units off branch stock once its expiry date has "
            "passed (app/services/batch_expiry.py, owner plan 2026-11-27). FIFO pricing never "
            "sells an expired batch either way. Off = the sweep never starts."
        ),
    )
    first_order_nudge_enabled: bool = Field(
        default=True,
        description=(
            "Push 'place your first order' once, 48 h after sign-up, at 18:30 Colombo "
            "(app/services/first_order_nudge_worker.py). Off = the worker never starts."
        ),
    )
    assistant_turn_log_enabled: bool = Field(
        default=True,
        description="Record one scrubbed row per chat turn in assistant_turns (migration 089) for the learner.",
    )
    semantic_search_enabled: bool = Field(
        default=False,
        description=(
            "Embed products and let the assistant agent find them by meaning "
            "when the keyword search comes back thin (app/services/semantic_search.py). "
            "Needs migration 088. The customer search bar is unaffected."
        ),
    )
    gemini_embedding_model: str = Field(
        default="gemini-embedding-2",
        description="Gemini embedding model; changing it re-embeds every product.",
    )
    gemini_embedding_dimensions: int = Field(default=256, ge=64, le=3072)

    # Circuit Breaker for AI Services
    ai_circuit_failure_threshold: int = Field(
        default=5,
        description="Failures before circuit opens"
    )
    ai_circuit_recovery_timeout: int = Field(
        default=60,
        description="Circuit recovery timeout in seconds"
    )

    # =========================================================================
    # Media Storage
    #
    # The database stores ONLY a relative path (e.g. /uploads/categories/x.jpg).
    # The absolute URL is composed at serialization time as
    # MEDIA_BASE_URL + path. Swapping to S3/R2 is therefore a provider swap plus
    # an env change — no rows to rewrite, no migration.
    # =========================================================================
    storage_backend: str = Field(
        default="local",
        description="Which StorageProvider to use: 'local' (disk) or 's3'.",
    )
    media_root: str = Field(
        default="/app/media",
        description=(
            "Filesystem directory the local provider writes into. Must be a "
            "mounted volume in production, or uploads die with the container."
        ),
    )
    media_url_prefix: str = Field(
        default="/uploads",
        description="URL path the local provider's files are served under.",
    )
    media_base_url: str = Field(
        default="",
        description=(
            "Origin prepended to stored relative paths to build absolute URLs "
            "(e.g. https://api.sribees.com, or an S3/R2 public base later). "
            "Empty means serve them as same-origin relative URLs."
        ),
    )
    media_max_upload_size_mb: int = Field(
        default=5, description="Maximum image upload size in megabytes"
    )

    # =========================================================================
    # AWS S3 Storage Settings (unused while storage_backend='local')
    # =========================================================================
    aws_access_key_id: Optional[str] = Field(
        default=None, description="AWS access key ID"
    )
    aws_secret_access_key: Optional[str] = Field(
        default=None, description="AWS secret access key"
    )
    aws_region: str = Field(
        default="ap-southeast-1", description="AWS region"
    )
    s3_bucket_name: str = Field(
        default="sribeesonline-assets",
        description="S3 bucket name for media uploads",
    )
    s3_endpoint_url: Optional[str] = Field(
        default=None,
        description="Custom S3 endpoint URL (for MinIO, DigitalOcean Spaces, etc.)",
    )
    s3_public_url_prefix: Optional[str] = Field(
        default=None,
        description=(
            "Public URL prefix for S3 objects. "
            "If None, defaults to https://{bucket}.s3.{region}.amazonaws.com"
        ),
    )
    s3_max_upload_size_mb: int = Field(
        default=50, description="Maximum upload size in megabytes"
    )
    s3_emulator_url_prefix: Optional[str] = Field(
        default=None,
        description=(
            "URL prefix reachable from the Android emulator (uses 10.0.2.2). "
            "When set, the /app/splash-config endpoint rewrites URLs for "
            "clients that send the X-Client-Platform: android-emulator header."
        ),
    )

    @property
    def s3_public_base_url(self) -> str:
        """Compute the public base URL for S3 objects."""
        if self.s3_public_url_prefix:
            return self.s3_public_url_prefix.rstrip("/")
        if self.s3_endpoint_url:
            return f"{self.s3_endpoint_url.rstrip('/')}/{self.s3_bucket_name}"
        return f"https://{self.s3_bucket_name}.s3.{self.aws_region}.amazonaws.com"

    # =========================================================================
    # Google / Apple sign-in (verified here directly, no Firebase)
    # =========================================================================
    # A Google ID token is accepted only when its audience is one of these:
    # the Web OAuth client the app passes as serverClientId. No client secret
    # is needed to verify an ID token, so none is configured.
    google_client_ids: str = Field(default="", description="Comma-separated Google OAuth client IDs")
    # Apple: the Services ID (Android's web flow) and, once there is an iOS
    # app, its bundle ID. Either may be the audience of an Apple identity token.
    apple_services_id: str = Field(default="", description="Sign in with Apple Services ID")
    apple_bundle_id: str = Field(default="", description="iOS bundle ID (when an iOS app exists)")
    # The Sign in with Apple key. Only needed to talk to Apple on the user's
    # behalf -- turning a sign-in's authorization code into a refresh token,
    # and revoking that token when the account is closed (App Store 5.1.1(v)).
    # Verifying an identity token needs none of it. The team ID also names
    # the app in apple-app-site-association.
    apple_team_id: str = Field(default="", description="Apple Developer Team ID")
    apple_key_id: str = Field(default="", description="Sign in with Apple key ID (.p8)")
    apple_private_key: str = Field(
        default="",
        description="Sign in with Apple .p8 contents; newlines may be escaped",
    )
    # Where Apple's Android web flow hands the result back to the app.
    android_package: str = Field(default="com.sribeesonline.sribees_mobile")

    facebook_app_id: str = Field(default="", description="Facebook App ID")
    facebook_app_secret: str = Field(default="", description="Facebook App Secret")
    facebook_callback_url: str = Field(default="", description="Facebook OAuth callback URL")


@lru_cache()
def get_settings() -> Settings:
    """
    Get cached settings instance.

    Uses LRU cache to ensure settings are loaded only once.
    """
    return Settings()


# Export settings instance
settings = get_settings()
