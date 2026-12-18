import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

# Point DATA_DIR to an isolated temporary directory before importing app modules
_TMP_DIR = tempfile.TemporaryDirectory(prefix="practicedesk_test_")
os.environ["DATA_DIR"] = _TMP_DIR.name
os.environ["DATABASE_PATH"] = str(Path(_TMP_DIR.name) / "test.db")
os.environ["AUTO_SEED_DEMO"] = "false"
os.environ["ENABLE_DEMO_FAULT_INJECTION"] = "true"
os.environ["WORKER_THREADS"] = "2"

from app.db import init_db, session_scope  # noqa: E402
from app.main import app  # noqa: E402
from app.retrieval import query_cache  # noqa: E402
from app.seed import seed_demo_data  # noqa: E402


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "UBI_SDE_Dense_Demo_Fixtures"


@pytest.fixture(scope="session")
def seeded_env():
    init_db()
    query_cache.clear()
    with session_scope() as db:
        ids = seed_demo_data(db, load_fixtures=False)
    with TestClient(app) as client:
        yield client, ids
