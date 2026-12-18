import os
import secrets
from pathlib import Path


def _load_or_create_secret(data_dir: Path) -> str:
    env_secret = os.getenv("SECRET_KEY", "").strip()
    if env_secret:
        return env_secret
    data_dir.mkdir(parents=True, exist_ok=True)
    secret_file = data_dir / ".session_secret"
    if secret_file.exists():
        return secret_file.read_text(encoding="utf-8").strip()
    generated = secrets.token_urlsafe(32)
    secret_file.write_text(generated, encoding="utf-8")
    return generated


class Settings:
    APP_NAME: str = "PracticeDesk"
    PORT: int = int(os.getenv("PORT", "8000"))
    DATA_DIR: Path = Path(os.getenv("DATA_DIR", "./data")).resolve()
    UPLOADS_DIR: Path = DATA_DIR / "uploads"
    RENDERS_DIR: Path = DATA_DIR / "renders"
    DATABASE_PATH: Path = Path(os.getenv("DATABASE_PATH", str(DATA_DIR / "practicedesk.db"))).resolve()
    SECRET_KEY: str = _load_or_create_secret(DATA_DIR)

    MAX_FILE_SIZE_MB: int = int(os.getenv("MAX_FILE_SIZE_MB", "25"))
    MAX_FILE_SIZE_BYTES: int = MAX_FILE_SIZE_MB * 1024 * 1024
    MAX_PAGES_PER_PDF: int = int(os.getenv("MAX_PAGES_PER_PDF", "60"))
    MAX_PDFS_PER_WORKSPACE: int = int(os.getenv("MAX_PDFS_PER_WORKSPACE", "50"))
    MAX_DOCS_PER_WORKSPACE: int = int(os.getenv("MAX_DOCS_PER_WORKSPACE", "120"))

    OCR_TIMEOUT_SEC: int = int(os.getenv("OCR_TIMEOUT_SEC", "25"))
    WORKER_THREADS: int = int(os.getenv("WORKER_THREADS", "2"))
    WORKER_POLL_INTERVAL_SEC: float = float(os.getenv("WORKER_POLL_INTERVAL_SEC", "0.25"))
    MAX_JOB_ATTEMPTS: int = int(os.getenv("MAX_JOB_ATTEMPTS", "3"))

    CACHE_MAX_SIZE: int = int(os.getenv("CACHE_MAX_SIZE", "256"))
    CACHE_TTL_SECONDS: int = int(os.getenv("CACHE_TTL_SECONDS", "300"))
    RETRIEVAL_CONFIG_VERSION: str = "bm25_phrase_v1"

    SESSION_TTL_SECONDS: int = int(os.getenv("SESSION_TTL_SECONDS", "86400"))
    ENABLE_DEMO_FAULT_INJECTION: bool = os.getenv("ENABLE_DEMO_FAULT_INJECTION", "true").lower() in ("1", "true", "yes")
    AUTO_SEED_DEMO: bool = os.getenv("AUTO_SEED_DEMO", "true").lower() in ("1", "true", "yes")
    FIXTURES_DIR: Path = Path(os.getenv("FIXTURES_DIR", "./UBI_SDE_Dense_Demo_Fixtures")).resolve()


settings = Settings()
settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
settings.UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
settings.RENDERS_DIR.mkdir(parents=True, exist_ok=True)
