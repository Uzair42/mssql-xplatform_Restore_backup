"""
cli.py - command line mode (same engine as the web page).

  python run.py gui
  python run.py inspect  --server localhost --user sa --backup /var/opt/mssql/data/Sales.bak
  python run.py restore  --server localhost --user sa --backup /var/opt/mssql/data/Sales.bak --yes
  python run.py backup   --server localhost --user sa --database Sales
Password: --password, or env MSSQL_PASSWORD, or you are asked (hidden).
"""
import argparse
import getpass
import os
import sys

from . import engine


def _conn_args(ap):
    ap.add_argument("--server", default="localhost")
    ap.add_argument("--port")
    ap.add_argument("--user", default="sa")
    ap.add_argument("--password", help="or set MSSQL_PASSWORD; omit to be prompted")
    ap.add_argument("--windows-auth", action="store_true", help="Integrated security (Windows client only)")
    ap.add_argument("--no-trust-cert", action="store_true", help="validate the server certificate")


def _cfg(a):
    pw = a.password or os.environ.get("MSSQL_PASSWORD")
    if not pw and not a.windows_auth:
        pw = getpass.getpass(f"Password for {a.user}: ")
    return {"server": a.server, "port": a.port, "auth": "windows" if a.windows_auth else "sql",
            "user": a.user, "password": pw, "trust": not a.no_trust_cert}


def _payload(a):
    return {"files": a.backup, "stripes": a.stripes, "position": a.position, "target_db": a.target_db,
            "data_dir": a.data_dir, "log_dir": a.log_dir, "replace": a.replace, "force": a.force,
            "verify": a.verify, "checkdb": a.checkdb}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="mssql-xplat", description="Move SQL Server backups between Windows and Linux.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("gui", help="start the browser interface")
    g.add_argument("--host", default="127.0.0.1")
    g.add_argument("--port", type=int, default=8765)
    g.add_argument("--no-browser", action="store_true")

    def restore_args(p):
        _conn_args(p)
        p.add_argument("--backup", nargs="+", required=True, help="path(s) AS THE SQL SERVER MACHINE SEES THEM; first = full backup")
        p.add_argument("--stripes", action="store_true", help="the files are stripes of ONE backup")
        p.add_argument("--position", type=int, help="backup set number inside the first file")
        p.add_argument("--target-db")
        p.add_argument("--data-dir")
        p.add_argument("--log-dir")
        p.add_argument("--replace", action="store_true")
        p.add_argument("--force", action="store_true", help="disconnect users (with --replace)")
        p.add_argument("--verify", action="store_true")
        p.add_argument("--checkdb", action="store_true")

    i = sub.add_parser("inspect", help="analyze only; print findings + T-SQL, change nothing")
    restore_args(i)
    r = sub.add_parser("restore", help="analyze, then restore")
    restore_args(r)
    r.add_argument("--yes", action="store_true", help="do not ask for confirmation")

    b = sub.add_parser("backup", help="create a portable full backup")
    _conn_args(b)
    b.add_argument("--database", required=True)
    b.add_argument("--dest-dir")
    b.add_argument("--file-name")
    b.add_argument("--no-copy-only", action="store_true")
    b.add_argument("--no-compress", action="store_true")
    b.add_argument("--no-checksum", action="store_true")
    b.add_argument("--overwrite", action="store_true")

    a = ap.parse_args(argv)
    if a.cmd == "gui":
        from .web import serve
        return serve(a.host, a.port, not a.no_browser)

    cfg = _cfg(a)
    job = engine.ConsoleJob()
    if a.cmd == "backup":
        engine.execute_backup(cfg, {"database": a.database, "dest_dir": a.dest_dir, "file_name": a.file_name,
                                    "copy_only": not a.no_copy_only, "compress": not a.no_compress,
                                    "checksum": not a.no_checksum, "overwrite": a.overwrite}, job)
        sys.exit(0 if job.status == "done" else 1)

    payload = _payload(a)
    if a.cmd == "inspect":
        conn = engine.connect(cfg)
        try:
            plan = engine.build_plan(conn, payload)
        finally:
            conn.close()
        for f in plan["findings"]:
            job.log(f["level"], f["title"], f["why"], f["fix"])
        print("\nFile mapping:")
        for m in plan["mapping"]:
            print(f"  {m['logical']} [{m['type']}]\n     from {m['source']}\n       to {m['target']}")
        print("\n--- T-SQL ---\n" + plan["script"])
        sys.exit(0 if plan["can_run"] else 1)

    if not a.yes:
        if input("Run the restore? Type YES to continue: ").strip() != "YES":
            print("Cancelled.")
            sys.exit(2)
    engine.execute_restore(cfg, payload, job)
    sys.exit(0 if job.status == "done" else 1)
