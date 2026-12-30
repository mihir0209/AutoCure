"""
Configuration module for the Self-Healing Software System v2.0
WebSocket-based log streaming, AST analysis, and code review system.
"""

import os
import re
from pathlib import Path
from typing import Optional, Dict, List
from pydantic import BaseModel, Field
from dotenv import load_dotenv
from access_control import parse_cors_origins, parse_cookie_secure
from request_limits import parse_limit
from token_crypto import TokenCryptoError, validate_fernet_key
from runtime_profile import (
    PROFILES,
    StartupConfigurationError,
    validate_bootstrap_credentials,
    validate_profile_env,
    validate_profile_settings,
)

# Load environment variables
load_dotenv()


class AIConfig(BaseModel):
    """AI Provider Configuration"""
    provider: str = "groq"  # 'groq', 'cerebras', or 'azure'
    groq_api_key: Optional[str] = None
    cerebras_api_key: Optional[str] = None
    groq_base_url: str = "https://api.groq.com/openai/v1"
    cerebras_base_url: str = "https://api.cerebras.ai/v1"
    groq_model: str = "llama-3.3-70b-versatile"
    cerebras_model: str = "llama-3.3-70b"
    # Azure OpenAI
    azure_openai_endpoint: Optional[str] = None
    azure_openai_api_key: Optional[str] = None
    azure_openai_deployment: str = "gpt-4.1-mini"
    azure_api_version: str = "2024-12-01-preview"
    max_retries: int = 5
    initial_retry_delay: float = 2.0
    max_tokens: int = 8192
    
    @property
    def active_api_key(self) -> str:
        """Get the API key for the active provider"""
        if self.provider == "mock":
            return "mock-api-key"
        if self.provider == "azure":
            return self.azure_openai_api_key or ""
        if self.provider == "groq":
            return self.groq_api_key or ""
        return self.cerebras_api_key or ""
    
    @property
    def active_base_url(self) -> str:
        """Get the base URL for the active provider"""
        if self.provider == "mock":
            return "http://localhost:9292/mock-ai"
        if self.provider == "azure":
            ep = (self.azure_openai_endpoint or "").rstrip("/")
            return f"{ep}/openai/deployments/{self.azure_openai_deployment}"
        if self.provider == "groq":
            return self.groq_base_url
        return self.cerebras_base_url
    
    @property
    def active_model(self) -> str:
        """Get the model for the active provider"""
        if self.provider == "mock":
            return "mock-llama-3.3"
        if self.provider == "azure":
            return self.azure_openai_deployment
        if self.provider == "groq":
            return self.groq_model
        return self.cerebras_model


class DatabaseConfig(BaseModel):
    """PostgreSQL Database Configuration"""
    type: str = "postgres"  # "postgres" or "sqlite"
    host: str = "localhost"
    port: int = 5432
    user: str = "postgres"
    password: str = ""
    database: str = "selfhealer"
    min_connections: int = 5
    max_connections: int = 20
    encryption_key: str = "change-this-encryption-key-in-production"
    ssl: bool = False


class RedisConfig(BaseModel):
    """Redis Configuration"""
    host: str = "localhost"
    port: int = 6379
    password: Optional[str] = None
    db: int = 0
    max_connections: int = 50


class EmailConfig(BaseModel):
    """Email Configuration for notifications"""
    smtp_server: str = "smtp.gmail.com"
    smtp_port: int = 587
    sender_email: str = ""
    sender_password: str = ""  # App password
    admin_email: str = ""
    enable_notifications: bool = True


class GitHubConfig(BaseModel):
    """GitHub/GitLab Configuration for repository access"""
    default_token: Optional[str] = None
    repos_base_path: Path = Field(default_factory=lambda: Path("repos"))
    pull_interval_minutes: int = 5  # How often to git pull
    pr_webhook_secret: Optional[str] = None


class ServerConfig(BaseModel):
    """Server Configuration"""
    host: str = "127.0.0.1"
    port: int = 9292
    websocket_path: str = "/ws/logs"
    api_prefix: str = "/api/v1"
    cors_origins: List[str] = Field(default_factory=list)
    jwt_secret: str = "change-this-jwt-secret-in-production"
    jwt_expiry_hours: int = 24


class StorageConfig(BaseModel):
    """Storage Configuration for user tiers"""
    free_max_repos: int = 5
    free_max_storage_per_repo_mb: int = 100
    pro_max_repos: int = 999999  # Unlimited
    pro_max_storage_per_repo_mb: int = 1024  # 1 GB


class RateLimitConfig(BaseModel):
    """Rate Limiting Configuration"""
    logs_per_second: int = 100
    prs_per_hour: int = 10
    api_calls_per_minute: int = 60
    login_attempts_per_minute: int = 20
    uploads_per_minute: int = 20
    webhook_requests_per_minute: int = 120
    analysis_requests_per_minute: int = 10
    api_mutations_per_minute: int = 60


class SystemConfig(BaseModel):
    """Main System Configuration"""
    ai: AIConfig = Field(default_factory=AIConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    redis: RedisConfig = Field(default_factory=RedisConfig)
    email: EmailConfig = Field(default_factory=EmailConfig)
    github: GitHubConfig = Field(default_factory=GitHubConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    rate_limits: RateLimitConfig = Field(default_factory=RateLimitConfig)
    base_path: Path = Field(default_factory=lambda: Path(__file__).parent.parent)
    logs_path: Path = Field(default_factory=lambda: Path("logs"))
    temp_path: Path = Field(default_factory=lambda: Path("temp"))
    profile: str = "production"
    bind_non_loopback: str = ""
    trusted_local_container: str = ""
    bootstrap_admin_username: str = "admin"
    bootstrap_admin_password: str = ""
    cookie_secure: bool = True
    token_key: str = Field(default="", repr=False)
    token_key_previous: str = Field(default="", repr=False)
    max_request_bytes: int = 2 * 1024 * 1024
    max_upload_bytes: int = 20 * 1024 * 1024
    max_zip_entries: int = 1000
    max_zip_uncompressed_bytes: int = 50 * 1024 * 1024
    max_zip_file_bytes: int = 5 * 1024 * 1024
    max_ws_message_bytes: int = 262144
    max_log_message_bytes: int = 8192
    max_code_bytes: int = 512 * 1024
    workers: int = 1
    
    model_config = {'arbitrary_types_allowed': True}


def load_config() -> SystemConfig:
    """Load configuration from environment variables"""
    
    base_path = Path(os.getenv('AUTOCURE_DATA_ROOT') or Path(__file__).parent.parent).resolve()
    profile = os.getenv("AUTOCURE_PROFILE", "production")
    cors_origins = parse_cors_origins(os.getenv("CORS_ORIGINS"), profile)
    cookie_secure = parse_cookie_secure(os.getenv("AUTOCURE_COOKIE_SECURE"), profile)
    max_request_bytes = parse_limit(os.getenv("AUTOCURE_MAX_REQUEST_BYTES"), "AUTOCURE_MAX_REQUEST_BYTES",
                                    2 * 1024 * 1024, minimum=1024, maximum=50 * 1024 * 1024)
    max_upload_bytes = parse_limit(os.getenv("AUTOCURE_MAX_UPLOAD_BYTES"), "AUTOCURE_MAX_UPLOAD_BYTES",
                                   20 * 1024 * 1024, minimum=1024, maximum=100 * 1024 * 1024)
    max_zip_entries = parse_limit(os.getenv("AUTOCURE_MAX_ZIP_ENTRIES"), "AUTOCURE_MAX_ZIP_ENTRIES",
                                  1000, minimum=1, maximum=10000)
    max_zip_uncompressed_bytes = parse_limit(
        os.getenv("AUTOCURE_MAX_ZIP_UNCOMPRESSED_BYTES"), "AUTOCURE_MAX_ZIP_UNCOMPRESSED_BYTES",
        50 * 1024 * 1024, minimum=1024, maximum=500 * 1024 * 1024)
    max_zip_file_bytes = parse_limit(os.getenv("AUTOCURE_MAX_ZIP_FILE_BYTES"), "AUTOCURE_MAX_ZIP_FILE_BYTES",
                                     5 * 1024 * 1024, minimum=1024, maximum=50 * 1024 * 1024)
    max_ws_message_bytes = parse_limit(os.getenv("AUTOCURE_MAX_WS_MESSAGE_BYTES"), "AUTOCURE_MAX_WS_MESSAGE_BYTES",
                                       262144, minimum=1024, maximum=10 * 1024 * 1024)
    max_log_message_bytes = parse_limit(os.getenv("AUTOCURE_MAX_LOG_MESSAGE_BYTES"), "AUTOCURE_MAX_LOG_MESSAGE_BYTES",
                                        8192, minimum=128, maximum=1024 * 1024)
    raw_token_key = os.getenv("AUTOCURE_TOKEN_KEY")
    raw_previous = os.getenv("AUTOCURE_TOKEN_KEY_PREVIOUS")
    token_key = ""
    token_key_previous = ""
    try:
        if raw_token_key is not None and raw_token_key != "":
            token_key = validate_fernet_key(raw_token_key)
        elif raw_token_key is None or raw_token_key == "":
            if profile.strip() == "production":
                raise ValueError("AUTOCURE_TOKEN_KEY is required in production")
        if raw_previous is not None and raw_previous != "":
            parts = [part.strip() for part in raw_previous.split(",") if part.strip()]
            if not parts:
                raise TokenCryptoError("Invalid token encryption key")
            normalized = []
            for part in parts:
                key = validate_fernet_key(part)
                if key not in normalized:
                    normalized.append(key)
            token_key_previous = ",".join(normalized)
    except ValueError as exc:
        if str(exc) == "AUTOCURE_TOKEN_KEY is required in production":
            raise
        raise ValueError("Invalid token encryption key") from None
    except TokenCryptoError:
        raise ValueError("Invalid token encryption key") from None
    
    ai_config = AIConfig(
        provider=os.getenv("AI_PROVIDER", "groq"),
        groq_api_key=os.getenv("GROQ_API_KEY"),
        cerebras_api_key=os.getenv("CEREBRAS_API_KEY"),
        groq_model=os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"),
        cerebras_model=os.getenv("CEREBRAS_MODEL", "llama3.1-8b"),
        azure_openai_endpoint=os.getenv("AZURE_OPENAI_ENDPOINT"),
        azure_openai_api_key=os.getenv("AZURE_OPENAI_API_KEY"),
        azure_openai_deployment=os.getenv("AZURE_OPENAI_DEPLOYMENT", "gpt-4.1-mini"),
        azure_api_version=os.getenv("API_VERSION", "2024-12-01-preview"),
        max_retries=int(os.getenv("AI_MAX_RETRIES", "5")),
        initial_retry_delay=float(os.getenv("AI_INITIAL_RETRY_DELAY", "2.0")),
        max_tokens=int(os.getenv("AI_MAX_TOKENS", "8192")),
    )
    
    database_config = DatabaseConfig(
        type=os.getenv("DB_TYPE", "postgres").lower(),
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", "5432")),
        user=os.getenv("DB_USER", "postgres"),
        password=os.getenv("DB_PASSWORD", ""),
        database=os.getenv("DB_NAME", "selfhealer"),
        min_connections=int(os.getenv("DB_MIN_CONNECTIONS", "5")),
        max_connections=int(os.getenv("DB_MAX_CONNECTIONS", "20")),
        encryption_key=os.getenv("DB_ENCRYPTION_KEY", "change-this-encryption-key-in-production"),
        ssl=os.getenv("DB_SSL", "false").lower() == "true",
    )
    
    redis_config = RedisConfig(
        host=os.getenv("REDIS_HOST", "localhost"),
        port=int(os.getenv("REDIS_PORT", "6379")),
        password=os.getenv("REDIS_PASSWORD"),
        db=int(os.getenv("REDIS_DB", "0")),
        max_connections=int(os.getenv("REDIS_MAX_CONNECTIONS", "50")),
    )

    raw_workers = os.getenv("AUTOCURE_WORKERS")
    if raw_workers is None or raw_workers == "":
        workers = 1
    else:
        text = raw_workers.strip()
        if not re.fullmatch(r"[0-9]+", text) or not 1 <= int(text) <= 32:
            raise ValueError("AUTOCURE_WORKERS must be between 1 and 32")
        workers = int(text)
    if workers > 1:
        if database_config.type != "postgres":
            raise ValueError("AUTOCURE_WORKERS>1 requires DB_TYPE=postgres")
        if not (redis_config.password or "").strip():
            raise ValueError("AUTOCURE_WORKERS>1 requires authenticated Redis")
        if os.getenv("UVICORN_RELOAD", "false").strip().lower() in ("1", "true"):
            raise ValueError("AUTOCURE_WORKERS>1 cannot be combined with reload")
    
    email_config = EmailConfig(
        smtp_server=os.getenv("SMTP_SERVER", "smtp.gmail.com"),
        smtp_port=int(os.getenv("SMTP_PORT", "587")),
        sender_email=os.getenv("SENDER_EMAIL", ""),
        sender_password=os.getenv("SENDER_PASSWORD", ""),
        admin_email=os.getenv("ADMIN_EMAIL", ""),
        enable_notifications=os.getenv("ENABLE_EMAIL_NOTIFICATIONS", "true").lower() == "true",
    )
    
    github_config = GitHubConfig(
        default_token=os.getenv("GITHUB_TOKEN"),
        repos_base_path=base_path / "repos",
        pull_interval_minutes=int(os.getenv("GIT_PULL_INTERVAL", "5")),
        pr_webhook_secret=os.getenv("GITHUB_WEBHOOK_SECRET"),
    )
    
    server_config = ServerConfig(
        host=os.getenv("SERVER_HOST", "127.0.0.1"),
        port=int(os.getenv("SERVER_PORT", "9292")),
        websocket_path=os.getenv("WEBSOCKET_PATH", "/ws/logs"),
        api_prefix=os.getenv("API_PREFIX", "/api/v1"),
        cors_origins=cors_origins,
        jwt_secret=os.getenv("JWT_SECRET", "change-this-jwt-secret-in-production"),
        jwt_expiry_hours=int(os.getenv("JWT_EXPIRY_HOURS", "24")),
    )
    
    storage_config = StorageConfig(
        free_max_repos=int(os.getenv("FREE_MAX_REPOS", "5")),
        free_max_storage_per_repo_mb=int(os.getenv("FREE_MAX_STORAGE_MB", "100")),
        pro_max_repos=int(os.getenv("PRO_MAX_REPOS", "999999")),
        pro_max_storage_per_repo_mb=int(os.getenv("PRO_MAX_STORAGE_MB", "1024")),
    )
    
    rate_limit_config = RateLimitConfig(
        logs_per_second=int(os.getenv("RATE_LIMIT_LOGS_PER_SEC", "100")),
        prs_per_hour=int(os.getenv("RATE_LIMIT_PRS_PER_HOUR", "10")),
        api_calls_per_minute=int(os.getenv("RATE_LIMIT_API_PER_MIN", "60")),
    )
    
    return SystemConfig(
        ai=ai_config,
        database=database_config,
        redis=redis_config,
        email=email_config,
        github=github_config,
        server=server_config,
        storage=storage_config,
        rate_limits=rate_limit_config,
        base_path=base_path,
        logs_path=base_path / "logs",
        temp_path=base_path / "temp",
        profile=profile,
        bind_non_loopback=os.getenv("AUTOCURE_BIND_NON_LOOPBACK", ""),
        trusted_local_container=os.getenv("AUTOCURE_TRUSTED_LOCAL_CONTAINER", ""),
        bootstrap_admin_username=os.getenv("AUTOCURE_BOOTSTRAP_ADMIN_USERNAME", "admin"),
        bootstrap_admin_password=os.getenv("AUTOCURE_BOOTSTRAP_ADMIN_PASSWORD", ""),
        cookie_secure=cookie_secure,
        token_key=token_key,
        token_key_previous=token_key_previous,
        max_request_bytes=max_request_bytes,
        max_upload_bytes=max_upload_bytes,
        max_zip_entries=max_zip_entries,
        max_zip_uncompressed_bytes=max_zip_uncompressed_bytes,
        max_zip_file_bytes=max_zip_file_bytes,
        max_ws_message_bytes=max_ws_message_bytes,
        max_log_message_bytes=max_log_message_bytes,
        workers=workers,
    )


# Global config instance
_config: Optional[SystemConfig] = None


def get_config() -> SystemConfig:
    """Get or create the global config instance"""
    global _config
    if _config is None:
        _config = load_config()
    return _config


# Convenience export
config = get_config()
