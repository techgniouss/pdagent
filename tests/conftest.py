import os
import sys
import tempfile
from pathlib import Path

# Keep the suite away from the developer's real ~/.pdagent config and
# credentials: pocket_desk_agent.config loads them into os.environ at import
# time, so a configured machine fails test_nvidia_defaults and an assertion
# message can print a real API key. Must run before any package import.
_TEST_HOME = Path(tempfile.mkdtemp(prefix="pdagent-test-home-"))
for _var in ("HOME", "USERPROFILE"):
    os.environ[_var] = str(_TEST_HOME)
for _var in ("NVIDIA_API_KEY", "GEMINI_API_KEY", "TELEGRAM_BOT_TOKEN"):
    os.environ.pop(_var, None)


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_provider_limits():
    """A 429 in one test must not pause the provider in the next one."""
    from pocket_desk_agent import gemini_client, nvidia_client

    gemini_client._gemini_limiter.__init__(1000)
    nvidia_client._nvidia_limiter.__init__(nvidia_client.NVIDIA_REQUESTS_PER_MINUTE)
    yield


@pytest.fixture(autouse=True)
def _no_saved_model_choices(monkeypatch):
    """A model one test picked or looked up must not be in use in the next one."""
    from pocket_desk_agent import model_lookup
    from pocket_desk_agent.app_paths import app_path

    path = app_path("models.json")
    path.unlink(missing_ok=True)
    model_lookup._recover_tried.clear()
    model_lookup.take_notices()
    # No test asks a real provider; test_model_lookup.py puts its own answers in.
    monkeypatch.setattr(model_lookup, "_get", lambda *args, **kwargs: (None, "no network in tests"))
    yield
    if path.exists():
        path.unlink(missing_ok=True)
        model_lookup._apply()
