"""Each DB test module runs its own event loop; give each a fresh connection pool."""
import pytest

from app.db.database import engine


@pytest.fixture(autouse=True, scope="module")
def _fresh_pool():
    engine.sync_engine.dispose(close=False)
    yield
    engine.sync_engine.dispose(close=False)
