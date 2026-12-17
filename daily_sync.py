"""
Spice Nest Hub - 24-Hour Automated Sync & GitHub Pages Publisher
================================================================
1. Runs local headless price & stock check (genuine Indian IP, no ScrapingBee)
2. Updates SQLite database
3. Exports fresh 'docs/index.html' Price Hub dashboard
4. Pushes changes automatically to GitHub
"""

import os
import sys
import subprocess
from datetime import datetime
from pathlib import Path

# Ensure UTF-8 output on Windows consoles
if sys.stdout.encoding != 'utf-8':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')

repo_root = Path(__file__).resolve().parent
inner_dir = repo_root / "spice-nest-hub"
python_exe = inner_dir / "venv" / "Scripts" / "python.exe"

def run_cmd(cmd, desc):
    print(f"\n▶ {desc}...")
    res = subprocess.run(cmd, cwd=repo_root, shell=True)
    if res.returncode != 0:
        print(f"⚠️ Warning during {desc} (code {res.returncode})")
    return res.returncode

def main():
    print("=" * 65)
    print(f"🌶️ SPICE NEST HUB - 24H DAILY AUTO SYNC STARTED AT {datetime.now():%Y-%m-%d %H:%M:%S}")
    print("=" * 65)

    # 1. Run local price & competitor check
    run_cmd(f'"{python_exe}" spice-nest-hub/check_runner.py', "Running Price & Stock Check")

    # 2. Visit Meesho Storefront & Discover All Store SKUs (Every 24 Hours)
    run_cmd(f'"{python_exe}" spice-nest-hub/meesho_watchdog.py', "Visiting Meesho Storefront & Syncing Catalog SKUs")

    # 3. Export updated Price Hub HTML for GitHub Pages
    if run_cmd(f'"{python_exe}" export_price_hub.py', "Exporting Compare Hub"):
        raise SystemExit("Export failed, skipping publication")
    from export_price_hub import publish_snapshot
    publish_snapshot()


if __name__ == "__main__":
    main()
