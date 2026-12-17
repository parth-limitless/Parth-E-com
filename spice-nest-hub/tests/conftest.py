"""Import Flask against an isolated DB even when tests run from the repository root."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
_workspace = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ.update(
    SPICE_NEST_DB_PATH=str(Path(_workspace.name) / "bootstrap.db"),
    SPICE_NEST_DISABLE_SCHEDULER="1",
    SPICE_NEST_V2_ENABLED="1",
    SPICE_NEST_AUTOMATION_TOKEN="test-runner",
    SPICE_NEST_ADMIN_PIN="test-admin",
    FLASK_SECRET_KEY="isolated-test-session",
)
