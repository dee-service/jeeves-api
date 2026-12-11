"""
Centralised settings loaded from environment variables / .env file.
"""
import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

load_dotenv()


@dataclass
class Settings:
    postgres_host: str = field(default_factory=lambda: os.getenv("POSTGRES_HOST", "localhost"))
    postgres_port: int = field(default_factory=lambda: int(os.getenv("POSTGRES_PORT", 5432)))
    postgres_user: str = field(default_factory=lambda: os.getenv("POSTGRES_USER"))
    postgres_password: str = field(default_factory=lambda: os.getenv("POSTGRES_PASSWORD"))
    postgres_db: str = field(default_factory=lambda: os.getenv("POSTGRES_DB"))
    # Read API: requests per minute per app token (0 = unlimited).
    rate_limit_per_minute: int = field(default_factory=lambda: int(os.getenv("RATE_LIMIT_PER_MINUTE", 60)))
    # Collection upload (PUT /API/collection): minimum seconds between two uploads from the same
    # token (0 = unlimited), and the largest accepted body after gzip decompression.
    collection_min_interval_seconds: int = field(default_factory=lambda: int(os.getenv("COLLECTION_MIN_INTERVAL_SECONDS", 30)))
    collection_max_body_bytes: int = field(default_factory=lambda: int(os.getenv("COLLECTION_MAX_BODY_BYTES", 8 * 1024 * 1024)))


settings = Settings()
