"""Verify the worker and retrieval adapters in an isolated PostgreSQL 16 cluster."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from alembic import command
from alembic.config import Config
from sqlalchemy.engine import URL


ROOT = Path(__file__).resolve().parent
OWNER = "kb_freshness_fixture"


def main():
    pg = Path(os.environ["PG_BIN"]).resolve(strict=True)

    def tool(name, *args, **options):
        return subprocess.run([str(pg / name), *map(str, args)], cwd=ROOT,
                              check=True, timeout=25, **options)

    version = tool("postgres", "--version", capture_output=True, text=True).stdout.strip()
    if "(PostgreSQL) 16." not in version:
        raise RuntimeError("This proof requires PostgreSQL 16")
    print(version, flush=True)
    with TemporaryDirectory(prefix="kb1945-", dir="/tmp") as temp:
        state = Path(temp) / "cluster"
        tool("initdb", "-D", state, "-A", "trust", "-U", OWNER, "-E", "UTF8", "--no-locale",
             "--no-sync", stdout=subprocess.DEVNULL)
        tool("pg_ctl", "-D", state, "-l", Path(temp) / "postgres.log", "-w", "-s", "-o",
             f"-c listen_addresses='' -c unix_socket_directories={temp} -c unix_socket_permissions=0700", "start")
        try:
            os.environ["KB_DATABASE_URL"] = URL.create(
                "postgresql+psycopg", username=OWNER, database="postgres", query={"host": temp}
            ).render_as_string()
            config = Config(str(ROOT / "alembic.ini"))
            command.upgrade(config, "head")
            command.check(config)
            command.downgrade(config, "base")
            command.upgrade(config, "head")
            command.check(config)
            print("Migration upgrade/check/downgrade/re-upgrade/check passed", flush=True)
            return subprocess.run(
                [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-vv", "-s",
                 "test_freshness.py", *sys.argv[1:]],
                cwd=ROOT, check=False, timeout=90,
            ).returncode
        finally:
            tool("pg_ctl", "-D", state, "-m", "fast", "-w", "-s", "stop")


if __name__ == "__main__":
    raise SystemExit(main())
