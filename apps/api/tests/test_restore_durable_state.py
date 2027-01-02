"""A restore must not erase the durable facts that live outside the database.

The licence high-water mark is mirrored to a file in the pgdata directory exactly
so an older backup cannot un-expire a licence
(``pharmaos_api/licensing/highwater.py``). The cluster-level restore moves every
non-internal entry of pgdata into ``.pgdata.previous`` and deletes that rollback
point after a successful promotion, so the file only survives if the restore puts
it back deliberately. This test drives a real restore and reads the file after.
"""

import asyncio
import socket
from pathlib import Path

import asyncpg
import pytest

from pharmaos_api.licensing import highwater
from pharmaos_api.migrations_runner import run_migrations
from pharmaos_api.security import keystore
from pharmaos_api.services import backup_service
from tests.test_backup_restore_cluster import (
    _DB_PASSWORD,
    _PG_AVAILABLE,
    _PG_SKIP_REASON,
    _seed_live,
)

pytestmark = pytest.mark.skipif(not _PG_AVAILABLE, reason=_PG_SKIP_REASON)

# A high-water the restored snapshot cannot carry: if the restore loses the file,
# the effective mark falls back to whatever the restored database says.
_MARK = "2031-07-01T00:00:00+00:00"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _branch_named(dsn_url: str, name: str) -> str:
    conn = await asyncpg.connect(dsn_url)
    try:
        return str(
            await conn.fetchval(
                "INSERT INTO branches (name, country_code, currency_code) VALUES ($1, 'EG', 'EGP') "
                "RETURNING id",
                name,
            )
        )
    finally:
        await conn.close()


async def _branch_count(dsn_url: str, name: str) -> int:
    conn = await asyncpg.connect(dsn_url)
    try:
        return int(await conn.fetchval("SELECT count(*) FROM branches WHERE name = $1", name) or 0)
    finally:
        await conn.close()


def _run(coro: object) -> object:
    return asyncio.run(coro)  # type: ignore[arg-type]


def test_restore_keeps_the_licence_high_water_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pharmaos_api.services.backup_service import (
        _init_staging,
        _pg_ctl_start,
        _wait_ready,
    )

    port = _free_port()

    def dsn(db: str) -> str:
        return backup_service._dsn("pharmaos", _DB_PASSWORD, port, db)

    monkeypatch.setattr(keystore, "get_db_password", lambda: _DB_PASSWORD)

    live_dir = tmp_path / "pgdata"
    live_dir.mkdir()
    try:
        _init_staging(live_dir, db_user="pharmaos", db_password=_DB_PASSWORD, port=port)
        _pg_ctl_start(live_dir, tmp_path / "pg-live.log")
        _wait_ready(port)

        async def _create_live_db() -> None:
            conn = await asyncpg.connect(dsn("postgres"))
            try:
                await conn.execute('CREATE DATABASE "pharmaos"')
            finally:
                await conn.close()

        _run(_create_live_db())
        run_migrations(dsn("pharmaos"))
        _run(_seed_live(dsn("pharmaos")))

        backup_file = backup_service.create_backup(tmp_path, database_url=dsn("pharmaos"))

        mark_file = highwater.path(live_dir)
        mark_file.write_text(_MARK, encoding="utf-8")
        assert highwater.read(live_dir) is not None

        # A ROW THE SNAPSHOT CANNOT HAVE. Without it this test passed on a restore that silently did
        # nothing: a no-op never touched the mark either, so "the mark is still there" proved
        # nothing. This branch was created after the backup and must be gone once the snapshot is in
        # place, which is the half a no-op cannot fake.
        post_backup_branch = "صيدلية بعد النسخة"
        _run(_branch_named(dsn("pharmaos"), post_backup_branch))

        backup_service.restore_to_cluster(
            backup_file,
            pgdata_dir=live_dir,
            live_port=port,
        )

        # THE DATABASE IS THE SNAPSHOT, and then the mark survived it.
        assert _run(_branch_count(dsn("pharmaos"), post_backup_branch)) == 0, (
            "a branch created after the backup survived the restore, so the database was not "
            "replaced and 'the mark is still there' says nothing about a restore"
        )
        assert mark_file.is_file(), "restore deleted the licence high-water file"
        assert mark_file.read_text(encoding="utf-8").strip() == _MARK
        read_back = highwater.read(live_dir)
        assert read_back is not None
        assert read_back.isoformat() == _MARK
    finally:
        backup_service._stop_cluster(live_dir, tolerate_not_running=True)
