"""Disposable copy of the configured database on a private PostgreSQL instance.

  python stress/sandbox.py up                 create instance, copy the database
  python stress/sandbox.py run <py args...>   run "python <args>" against the copy
  python stress/sandbox.py down               stop the instance and delete it

The source database is only read (pg_dump). The copy has LLM and online
payments disabled and printer settings removed.
"""
import asyncio
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import asyncpg
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.config import settings  # noqa: E402

BIN = Path(r"C:\Program Files\PostgreSQL\18\bin")
BASE = Path(tempfile.gettempdir()) / "dineos_stress"
PORT = 5499
DB = "dineos_test"
PWFILE = BASE / "pw"


def sandbox_env() -> dict:
    pw = PWFILE.read_text().strip()
    return {
        **os.environ,
        "DATABASE_URL": f"postgresql://postgres:{pw}@127.0.0.1:{PORT}/{DB}",
        "OPENAI_API_KEY": "",
        "ONLINE_PAYMENTS_ENABLED": "false",
        "AUTH_COOKIE_SECURE": "false",
        "SUBSCRIPTION_TRIAL_DAYS": "30",
        "PYTHONPATH": str(ROOT),
    }


def up() -> None:
    src = make_url(settings.database_url)
    assert src.host in ("127.0.0.1", "localhost"), "Source is not local"
    assert (src.port or 5432) != PORT
    BASE.mkdir(exist_ok=False)
    pw = secrets.token_hex(16)
    PWFILE.write_text(pw)
    data, dump = BASE / "data", BASE / "source.dump"
    subprocess.run([BIN / "initdb.exe", "-D", data, "-U", "postgres", "-E", "UTF8",
                    "--locale=C", "-A", "scram-sha-256", f"--pwfile={PWFILE}"],
                   check=True, stdout=subprocess.DEVNULL)
    with open(data / "postgresql.conf", "a") as f:
        f.write(f"\nport = {PORT}\nlisten_addresses = '127.0.0.1'\n"
                "timezone = 'Asia/Calcutta'\nmax_connections = 100\n")
    # No captured pipes: the server inherits them and the call would hang.
    subprocess.run([BIN / "pg_ctl.exe", "-D", data, "-l", BASE / "pg.log", "-w", "start"],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run([BIN / "pg_dump.exe", "-h", src.host, "-p", str(src.port or 5432),
                    "-U", src.username, "-Fc", "-f", dump, src.database],
                   check=True, env={**os.environ, "PGPASSWORD": src.password or ""})
    env = {**os.environ, "PGPASSWORD": pw}
    conn_args = ["-h", "127.0.0.1", "-p", str(PORT), "-U", "postgres"]
    subprocess.run([BIN / "createdb.exe", *conn_args, DB], check=True, env=env)
    subprocess.run([BIN / "pg_restore.exe", *conn_args, "-d", DB, "--no-owner",
                    "--no-privileges", "--exit-on-error", dump], check=True, env=env)
    dump.unlink()
    asyncio.run(_strip_printers(pw))
    print(f"Copy ready: {DB} on 127.0.0.1:{PORT}")


async def _strip_printers(pw: str) -> None:
    conn = await asyncpg.connect(host="127.0.0.1", port=PORT, user="postgres",
                                 password=pw, database=DB)
    try:
        print("printer settings removed:", await conn.execute(
            "DELETE FROM restaurant_settings WHERE setting_key = 'printer_settings'"))
    finally:
        await conn.close()


def down() -> None:
    subprocess.run([BIN / "pg_ctl.exe", "-D", BASE / "data", "-m", "fast", "-w", "stop"])
    shutil.rmtree(BASE)
    print("Sandbox removed")


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "up":
        up()
    elif cmd == "down":
        down()
    elif cmd == "run":
        sys.exit(subprocess.call([sys.executable, *sys.argv[2:]], env=sandbox_env(), cwd=ROOT))
