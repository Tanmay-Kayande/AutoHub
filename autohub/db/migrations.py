"""Compare the database schema revision with the revision this build ships."""

from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.orm import Session

_SCRIPT_LOCATION = Path(__file__).resolve().parents[1] / "alembic"


def expected_heads() -> set[str]:
    config = Config()
    config.set_main_option("script_location", str(_SCRIPT_LOCATION))
    return set(ScriptDirectory.from_config(config).get_heads())


def schema_is_current(db: Session) -> bool:
    """True when the database sits at exactly the head revision(s) of this build."""
    current = set(MigrationContext.configure(db.connection()).get_current_heads())
    return current == expected_heads()
