import os
from typing import List
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    PROJECT_NAME: str = "Code Complexity Visualizer"
    VERSION: str = "1.0.0"
    API_V1_PREFIX: str = "/api"
    DATABASE_URL: str = os.getenv("DATABASE_URL", "sqlite+pysqlite:///./complexity.db")
    ALLOWED_ORIGINS: List[str] = [
        "http://localhost:3000", "http://127.0.0.1:3000", "http://localhost:3001",
    ]
    MAX_CODE_LENGTH_BYTES: int = 100_000
    MAX_CODE_LINES: int = 3_000

    OIDC_ISSUER: str = ""
    OIDC_AUDIENCE: str = ""
    OIDC_JWKS_URL: str = ""
    ENVIRONMENT: str = "development"
    AUTH_LOCAL_DEV_ENABLED: bool = False

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8",
        case_sensitive=True, extra="ignore"
    )


settings = Settings()
