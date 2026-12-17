"""Shared configuration for the web process and scheduled jobs."""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")
DB_PATH = str((BASE / (os.getenv("SPICE_NEST_DB_PATH") or "spicenest.db")).resolve())
