"""Schema migrations (Alembic), usable from code and from the command line.

    python -m migrations upgrade   # apply pending migrations — deploy/install.sh runs this
    python -m migrations status    # print current and head revisions; exit 1 on drift

A database created before Alembic was introduced (by create_all) has tables but no
`alembic_version`. `upgrade` brings its columns up to the baseline, stamps it at the
baseline, and then applies the migrations after it — nothing is dropped or re-created.
"""
import logging
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

BACKEND_ROOT = Path(__file__).resolve().parent
BASELINE = "0001_baseline"


def _config() -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return cfg


def head_revision() -> str:
    return ScriptDirectory.from_config(_config()).get_current_head()


def current_revision(engine):
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def schema_status(engine) -> dict:
    """What /api/health reports: the database's revision against the code's."""
    try:
        current = current_revision(engine)
    except Exception as e:
        return {"ok": False, "current": None, "head": head_revision(), "detail": str(e)}
    head = head_revision()
    ok = current == head
    detail = "" if ok else (
        f"The database is at {current or 'no revision'}, this build expects {head}. "
        f"Run: python -m migrations upgrade")
    return {"ok": ok, "current": current, "head": head, "detail": detail}


def upgrade(engine) -> None:
    from database import _run_light_migrations
    cfg = _config()
    tables = set(inspect(engine).get_table_names())
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        if "alembic_version" not in tables and "jobs" in tables:
            # Created by create_all before Alembic: complete its columns, then adopt it.
            _run_light_migrations(engine)
            command.stamp(cfg, BASELINE)
            logging.info(f"Migrations: adopted an existing database at {BASELINE}")
        command.upgrade(cfg, "head")
    logging.info(f"Migrations: database at {head_revision()}")


def main(argv=None) -> int:
    from config import get_settings
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = argv if argv is not None else sys.argv[1:]
    action = args[0] if args else "status"
    s = get_settings()
    if s.db_engine == "sqlite":
        # sqlite creates the file but not its folder (a fresh data dir, e.g. in CI).
        s.data_dir.mkdir(parents=True, exist_ok=True)
    engine = create_engine(s.database_url())
    try:
        if action == "upgrade":
            try:
                upgrade(engine)
            except Exception as e:  # one line for the operator, not a traceback
                detail = getattr(e, "orig", None) or e
                print(f"error: migrations failed: {type(e).__name__}: {detail}", file=sys.stderr)
                return 1
            return 0
        if action == "status":
            st = schema_status(engine)
            print(f"current={st['current']} head={st['head']} ok={st['ok']}")
            if st["detail"]:
                print(st["detail"])
            return 0 if st["ok"] else 1
        print("usage: python -m migrations [upgrade|status]", file=sys.stderr)
        return 2
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
