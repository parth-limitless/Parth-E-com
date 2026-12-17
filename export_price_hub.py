"""Render the public comparison as a standalone, read-only GitHub Pages snapshot."""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
INNER = ROOT / "spice-nest-hub"
FILES = ["docs/index.html", "docs/.nojekyll"]


def export_price_hub_dashboard(output_dir=None):
    if str(INNER) not in sys.path:
        sys.path.insert(0, str(INNER))
    import app

    css = (INNER / "static/css/spicenest-pro.css").read_text(encoding="utf-8")
    response = app.app.test_client().get("/compare", environ_overrides={"hub.static_export": css})
    if response.status_code != 200:
        raise RuntimeError(f"Compare Hub returned HTTP {response.status_code}")
    html = "\n".join(line.rstrip() for line in response.get_data(as_text=True).splitlines() if line.strip()) + "\n"
    if "/admin-uploads" in html or 'class="cmp-row"' not in html:
        raise RuntimeError("Refusing to publish an empty or interactive admin page")
    folder = Path(output_dir) if output_dir else ROOT / "docs"
    folder.mkdir(parents=True, exist_ok=True)
    index = folder / "index.html"
    temp = folder / f"index-{os.getpid()}.tmp"
    temp.write_text(html, encoding="utf-8")
    temp.replace(index)
    (folder / ".nojekyll").touch()
    return index


def publish_snapshot():
    """Commit only public output, even if other work is staged locally."""
    def git(*args, check=True):
        return subprocess.run(["git", *args], cwd=ROOT, check=check)

    git("add", "--", *FILES)
    result = git("diff", "--cached", "--quiet", "--", *FILES, check=False)
    if result.returncode == 1:
        git("commit", "--only", "-m", "Update public comparison snapshot [skip ci]", "--", *FILES)
    else:
        result.check_returncode()
    git("push", "origin", "main")


if __name__ == "__main__":
    os.environ["SPICE_NEST_DISABLE_SCHEDULER"] = "1"
    print(export_price_hub_dashboard())
