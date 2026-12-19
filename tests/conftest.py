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
