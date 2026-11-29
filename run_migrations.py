"""
Unified Migration Runner
========================

This script runs all pending Alembic migrations on the database.
It's safe to run multiple times - only pending migrations will be applied.
If a migration fails, the process exits non-zero so release phases and container
boots fail loudly instead of silently booting against a drifted schema.

Usage:
    python run_migrations.py

For Heroku release phase and Docker startup, this is called automatically.
"""
import logging
import os
import sys
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger(__name__)


def _alembic_config():
    from alembic.config import Config

    script_dir = os.path.dirname(os.path.abspath(__file__))
    return Config(os.path.join(script_dir, "alembic.ini"))


def run_migrations() -> bool:
    """Run all pending Alembic migrations. Returns False on failure (no silent fallback)."""
    from alembic import command

    alembic_cfg = _alembic_config()
    print("[MIGRATION] Starting database migrations...")

    try:
        command.upgrade(alembic_cfg, "head")
        print("[MIGRATION] All migrations completed successfully!")
        return True
    except Exception as exc:
        logger.exception("[MIGRATION] Error running migrations: %s", exc)
        print(f"[MIGRATION] Error running migrations: {exc}", file=sys.stderr)
        return False


def stamp_current() -> bool:
    """Stamp current database state (for existing databases)"""
    from alembic import command

    alembic_cfg = _alembic_config()
    try:
        command.stamp(alembic_cfg, "head")
        print("[MIGRATION] Database stamped at head revision")
        return True
    except Exception as exc:
        logger.exception("[MIGRATION] Error stamping: %s", exc)
        print(f"[MIGRATION] Error stamping: {exc}", file=sys.stderr)
        return False


def show_current() -> bool:
    """Show current migration status"""
    from alembic import command

    alembic_cfg = _alembic_config()
    try:
        command.current(alembic_cfg)
        return True
    except Exception as exc:
        logger.exception("[MIGRATION] Error getting current: %s", exc)
        print(f"[MIGRATION] Error getting current: {exc}", file=sys.stderr)
        return False


if __name__ == "__main__":
    if len(sys.argv) > 1:
        if sys.argv[1] == "stamp":
            if not stamp_current():
                sys.exit(1)
        elif sys.argv[1] == "current":
            if not show_current():
                sys.exit(1)
        else:
            print("Usage: python run_migrations.py [stamp|current]")
            sys.exit(2)
    else:
        if not run_migrations():
            sys.exit(1)
