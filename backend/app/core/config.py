import os
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    PROJECT_NAME: str = "VitaP API"
    VERSION: str = "1.0.0"
    DATABASE_URL: str = os.getenv("DATABASE_URL", "sqlite:///./test.db")
    # Compose dùng các trường này; DATABASE_URL vẫn dùng cho Supabase/local thủ công.
    POSTGRES_HOST: str | None = None
    POSTGRES_PORT: int = 5432
    POSTGRES_DB: str = "vitap"
    POSTGRES_USER: str = "vitap"
    POSTGRES_PASSWORD: str = ""
    SECRET_KEY: str = os.getenv("SECRET_KEY", "temporary_development_secret_key_123456789")
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    GUEST_TOKEN_EXPIRE_HOURS: int = 24
    USER_CONSENT_VERSION: str = "health-ai-v1"
    GUEST_CONSENT_VERSION: str = "guest-processing-v1"
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
    USE_MOCK_AI: bool = os.getenv("USE_MOCK_AI", "True").lower() == "true"
    CORS_ORIGINS: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]
    STORAGE_ROOT: str = "./storage"
    OCR_MODE: str = "printed"
    OCR_LANG: str = "vi"
    OCR_PADDLE_DEVICE: str = "cpu"
    OCR_DET_MODEL: str = "PP-OCRv5_mobile_det"
    OCR_REC_MODEL: str = "latin_PP-OCRv5_mobile_rec"
    OCR_CPU_THREADS: int = 4
    OCR_ENABLE_VLM_FALLBACK: bool = True
    OCR_ENABLE_TEXT_LLM_FALLBACK: bool = True
    OCR_TEXT_LLM_MIN_OCR_CONFIDENCE: float = 0.75
    OCR_TEXT_LLM_MIN_RAW_CHARS: int = 30
    OCR_FALLBACK_MIN_CONFIDENCE: float = 0.65
    OCR_VLM_MAX_CALLS_PER_MINUTE: int = 10
    OCR_VLM_DAILY_QUOTA: int = 200
    OCR_WARMUP_ON_START: bool = False
    OCR_LOCAL_TIMEOUT_SECONDS: float = 25.0
    OCR_TIMEOUT_SECONDS: float = 30.0
    OCR_RATE_LIMIT_PER_MINUTE: int = 10
    GUEST_SESSION_RATE_LIMIT_PER_MINUTE: int = 10
    INTERACTION_CHECK_RATE_LIMIT_PER_MINUTE: int = 60
    AUTH_LOGIN_RATE_LIMIT_PER_MINUTE: int = 0
    AUTH_REGISTER_RATE_LIMIT_PER_MINUTE: int = 0
    MAX_REGISTERED_USERS: int = 0
    DAILY_CHAT_QUOTA: int = 0
    DAILY_OCR_QUOTA: int = 0
    DAILY_AI_GLOBAL_QUOTA: int = 0
    DEMO_INVITE_CODE: str = ""
    TURNSTILE_SECRET_KEY: str = ""
    TRUST_PROXY_HEADERS: bool = False
    GEMINI_VISION_MODEL: str = "gemini-2.5-flash"
    GEMINI_VISION_FALLBACK_MODELS: str = "gemini-2.5-flash-lite,gemini-flash-lite-latest,gemini-flash-latest"
    EMBEDDING_MODEL: str = "nomic-embed-text-v2-moe"
    GEMINI_MODEL: str = "gemini-3.1-flash-lite"
    GEMINI_TIMEOUT_SECONDS: float = 1.5

    model_config = SettingsConfigDict(
        case_sensitive=True,
        env_file=".env",
        extra="ignore"
    )

settings = Settings()
