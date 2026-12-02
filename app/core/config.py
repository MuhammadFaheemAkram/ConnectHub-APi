"""
Application settings, loaded from environment variables or the `.env` file.
(Carried over from Momentum; settings for later phases arrive with them.)

Android analogy: BuildConfig / local.properties. Values that change per
environment (dev, test, production) live here, never hard-coded in the code.
"""

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# app/core/config.py -> go up 3 levels to reach the project root.
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


class Settings(BaseSettings):
    """Each attribute is read from the env variable with the same (upper-case) name."""

    app_name: str = "ConnectHub API"

    # Log every SQL statement. Turn on while learning to SEE what the ORM sends.
    sql_echo: bool = False

    # Required (no default): the app refuses to start without it.
    # postgresql+asyncpg://... = PostgreSQL through the ASYNC driver.
    database_url: str

    # Only needed by the test suite.
    test_database_url: str | None = None

    # Phase 4: the benchmark database (50,000 users, 2M posts). Only the
    # scale scripts use it (scripts/seed_scale.py, scripts/benchmark_*.py).
    bench_database_url: str | None = None

    # Connection pool: in an async app, THE limit on concurrent database work
    # (see app/core/database.py).
    db_pool_size: int = 10
    db_max_overflow: int = 10
    # How long a request may WAIT for a free connection before giving up (503).
    db_pool_timeout_seconds: float = 10

    # All business endpoints live under this prefix, e.g. /api/v1/users/{id}.
    api_v1_prefix: str = "/api/v1"

    # --- Authentication (as in SpendWise, Evently and Momentum) ------------
    # Signs the access tokens. Required, at least 32 characters.
    jwt_secret_key: str = Field(min_length=32)
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 30

    # How many Argon2 hashes may run at the same time (Evently Phase 2's
    # measurement: about CPU cores / 4).
    password_hash_concurrency: int = Field(default=2, ge=1)

    # Used by scripts/seed_demo_data.py: every seeded account logs in with it.
    demo_user_password: str | None = None

    # --- Rate limits, requests per minute (Evently Phase 7) -----------------
    rate_limit_enabled: bool = True
    login_limit_per_ip_per_minute: int = Field(default=20, ge=1)
    login_limit_per_email_per_minute: int = Field(default=5, ge=1)
    # NEW: sign-ups per IP address. A social network is a spam target: one
    # script creating thousands of accounts is the first attack it meets.
    register_limit_per_ip_per_minute: int = Field(default=10, ge=1)

    # --- Redis and background jobs (Phase 4) ------------------------------
    # Database 2: Momentum uses 0 (dev), 14 (bench) and 15 (tests); ConnectHub's tests use 12.
    redis_url: str = "redis://localhost:6379/2"
    # How many jobs one worker process runs at the same time.
    worker_max_jobs: int = Field(default=20, ge=1)
    # On SIGTERM: stop taking jobs, give running ones this long, then cancel (Momentum Phase 8).
    worker_shutdown_wait_seconds: int = Field(default=25, ge=0)

    # --- The following feed (Phase 4: measured in PHASE_4_SUMMARY.md) -----
    # "read":   build it when asked (fan-out on read), choosing the query shape per
    #           reader (FEED_PER_AUTHOR_BELOW). The measured winner at this scale:
    #           no writes, no storage, single-digit milliseconds for every kind of reader.
    # "hybrid": precomputed timelines for most authors + pull celebrities at read time.
    #           Correct and tested; switch when the measurements in the summary say so.
    feed_strategy: str = Field(default="read", pattern="^(read|hybrid)$")
    # FEED_STRATEGY=read: readers following FEWER than this many accounts get the
    # per-author query (one LATERAL per followee); the others get the single
    # global newest-first query. Measured crossover: ~80-150 (PHASE_4_SUMMARY.md).
    feed_per_author_below: int = Field(default=150, ge=0)
    # Authors with at least this many followers are NOT fanned out (their posts are
    # pulled at read time): one post would otherwise write this many timeline rows.
    feed_fanout_threshold: int = Field(default=5000, ge=0)
    # Timeline rows are kept this long; older pages are built at read time.
    feed_timeline_retention_days: int = Field(default=30, ge=1)
    # When you follow someone, their latest N posts are copied into your timeline.
    feed_backfill_posts: int = Field(default=100, ge=0)

    # --- Notifications and push (Phase 5) ---------------------------------
    # "log" (default): pushes are written to the log, nothing leaves the machine.
    # "fcm": Firebase Cloud Messaging with the service-account key below.
    push_provider: str = Field(default="log", pattern="^(log|fcm)$")
    # The Firebase service-account JSON (a SECRET: keep it outside git, e.g. secrets/).
    firebase_credentials_file: str | None = None
    # A busy group ("Maya and 12 others liked...") pushes at most once per this long.
    push_coalesce_seconds: int = Field(default=60, ge=0)
    # A push not delivered within this long is dropped (late "liked your post" = noise).
    push_expiry_minutes: int = Field(default=10, ge=1)
    # Temporary FCM failures are retried this many times, with growing delays.
    push_max_attempts: int = Field(default=5, ge=1)
    # Devices not seen (no app start / token refresh) for this long are removed.
    device_stale_days: int = Field(default=60, ge=1)

    # --- Search (Phase 5) --------------------------------------------------
    # Post search is cancelled after this long (503 SEARCH_TIMEOUT): a misjudged
    # plan must not hold a database connection for seconds.
    search_timeout_ms: int = Field(default=2000, ge=1)

    # --- Media uploads (Phase 6: S3-compatible storage, RustFS in development) ---
    # Where THE SERVER talks to the storage (inside Docker Compose: http://storage:9000).
    s3_endpoint_url: str = "http://localhost:9000"
    s3_access_key: str = "change-me"
    s3_secret_key: str = "change-me"
    s3_bucket: str = "connecthub-media"
    s3_region: str = "us-east-1"
    # Where PHONES reach it: upload URLs and image URLs are built with this.
    # In production: the CDN in front of the bucket (https://media.example.com).
    # The Android emulator reaches it at localhost too after `adb reverse tcp:9000 tcp:9000`.
    media_public_base_url: str = "http://localhost:9000"
    media_max_upload_bytes: int = Field(default=10 * 1024 * 1024, ge=1)
    # Decompression-bomb guard: a 2 KB PNG can claim 50,000 x 50,000 pixels.
    media_max_pixels: int = Field(default=40_000_000, ge=1)
    # How long a presigned upload stays usable.
    media_upload_minutes: int = Field(default=15, ge=1)
    # Uploads never attached to a post/avatar are deleted after this long.
    media_unattached_hours: int = Field(default=24, ge=1)
    # Upload slots per person per hour (each one costs storage and CPU).
    media_uploads_per_hour: int = Field(default=60, ge=1)

    # --- Chat over Socket.IO (Phase 7) -------------------------------------
    # Redis connects the Socket.IO servers of several API processes (a message
    # from a phone on process A reaches a phone on process B). Off in tests (one process).
    socket_redis_enabled: bool = True
    # Pub/sub channels are shared by ALL Redis databases: a channel name of our own.
    socket_redis_channel: str = "connecthub-socketio"
    # Heartbeats: a silently dead connection is noticed within ~interval + timeout.
    socket_ping_interval: int = Field(default=10, ge=1)
    socket_ping_timeout: int = Field(default=5, ge=1)
    # A message sent to an ONLINE person whose phone hasn't confirmed it within
    # this long is pushed anyway (the socket may have died without anyone knowing).
    chat_ack_timeout_seconds: int = Field(default=5, ge=1)

    # --- Safety and production (Phase 8) -----------------------------------
    # Per-ACCOUNT limits on content, in Redis (app/core/content_limits.py).
    # Off in most tests (a test makes 20 posts in one frozen minute); the
    # limit tests switch it on.
    content_limits_enabled: bool = True
    limit_posts_per_minute: int = Field(default=5, ge=1)
    limit_posts_per_day: int = Field(default=100, ge=1)
    limit_comments_per_minute: int = Field(default=20, ge=1)
    limit_comments_per_day: int = Field(default=500, ge=1)
    limit_messages_per_minute: int = Field(default=30, ge=1)
    limit_messages_per_day: int = Field(default=2000, ge=1)
    limit_follows_per_minute: int = Field(default=30, ge=1)
    limit_follows_per_day: int = Field(default=400, ge=1)
    limit_reports_per_minute: int = Field(default=10, ge=1)
    limit_reports_per_day: int = Field(default=50, ge=1)
    # Account deletion: rows removed per transaction (short locks, see app/jobs/account_jobs.py).
    deletion_batch_size: int = Field(default=1000, ge=1)
    # Prometheus. METRICS_TOKEN set = GET /metrics needs "Authorization: Bearer <token>".
    metrics_token: str | None = None
    # The worker has no HTTP server: it serves its own metrics on this port (unset = none).
    worker_metrics_port: int | None = None
    # Read by docker-compose.yml only (the Compose database's password). Declared
    # here because .env is shared and unknown keys are refused.
    postgres_password: str | None = None

    # Logging: LOG_JSON=true for servers (one JSON object per line).
    log_level: str = "INFO"
    log_json: bool = False

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
    )


# One shared instance: `from app.core.config import settings`
settings = Settings()
