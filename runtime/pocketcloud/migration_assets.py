"""Locate packaged SQLite migrations without importing the POSIX phone CLI."""

from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
