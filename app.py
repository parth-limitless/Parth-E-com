"""
Root Application Entry Point for Cloud Deployment (Render / Railway / Heroku)
Redirects execution into the inner spice-nest-hub package cleanly.
"""
import importlib.util
import os
import sys
from pathlib import Path

inner_dir = Path(__file__).resolve().parent / "spice-nest-hub"
if str(inner_dir) not in sys.path:
    sys.path.insert(0, str(inner_dir))

os.chdir(inner_dir)

# Load inner spice-nest-hub/app.py explicitly to avoid circular import when Gunicorn loads root app:app
_spec = importlib.util.spec_from_file_location("spicenest_inner_app", str(inner_dir / "app.py"))
_inner_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_inner_mod)

app = _inner_mod.app
init = _inner_mod.init

if __name__ == "__main__":
    init()
    port = int(os.environ.get("PORT", 5000))
    print(f"🚀 Cloud Server starting on http://0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port)
