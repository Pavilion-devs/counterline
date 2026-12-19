import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _no_network_warmup_and_fresh_shared_client(monkeypatch):
    """M8.1: tests never run the keep-warm loop (no network in the suite), and the
    app's shared Fireworks client never leaks from one test into the next."""
    from app import main
    monkeypatch.setattr(main, "KEEP_WARM", False)
    yield
    main._fw_client = None
    main._keep_warm_task = None
