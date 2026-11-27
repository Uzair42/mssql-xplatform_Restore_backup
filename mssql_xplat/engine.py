"""
engine.py - everything that talks to SQL Server.

Flow of a restore (each box below is a function in this file):

  connect() -> get_server_info()      "What am I restoring INTO?  version, OS, default folders"
            -> read_headers()         "What is INSIDE the backup?  version, type, encryption"  (RESTORE HEADERONLY)
            -> read_filelist()        "Which files does it contain and where did they live?"   (RESTORE FILELISTONLY)
            -> build_plan()           "Is it allowed? Which new paths? Which T-SQL?"           (the brain)
            -> execute_restore()      "Run the T-SQL, show progress, explain the result"

Nothing here ever edits the .bak file.  The backup is never "converted": the only thing that
changes between Windows and Linux is WHERE the restored files are written (WITH MOVE).
"""
from __future__ import annotations

import datetime as dt
import decimal
import re
import threading
import time
import uuid

from . import errors, paths, versions


# --------------------------------------------------------------------------- small helpers
class EngineError(Exception):
    """An error we raise ourselves, already carrying a human explanation."""

    def __init__(self, title, why="", fix=""):
        super().__init__(title)
        self.title, self.why, self.fix = title, why, fix


def qlit(s):
    """T-SQL string literal.  O'Brien -> N'O''Brien'  (prevents injection / broken quotes)."""
    return "N'" + str(s).replace("'", "''") + "'"


def qname(s):
    """T-SQL identifier.  My]DB -> [My]]DB]"""
    return "[" + str(s).replace("]", "]]") + "]"


def finding(level, title, why="", fix=""):
    """level: ok | info | warn | block | error | step"""
    return {"level": level, "title": title, "why": why, "fix": fix}


def exception_to_finding(exc, context=None, level="error"):
    if isinstance(exc, EngineError):
        f = finding(level, exc.title, exc.why, exc.fix)
    else:
        e = errors.explain(exc)
        f = finding(level, e["title"], e["why"], e["fix"])
    if context:
        f["title"] = f"{context}: {f['title']}"
    return f


def fmt_seconds(s):
    s = int(s)
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


def jsonable(v):
    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat(sep=" ") if isinstance(v, dt.datetime) else v.isoformat()
    if isinstance(v, (bytes, bytearray)):
        return "0x" + bytes(v).hex().upper()
    if isinstance(v, decimal.Decimal):
        return float(v)
    return v


# --------------------------------------------------------------------------- jobs (live log)
class Job:
    """A background task whose messages the web page (or console) can follow."""

    def __init__(self):
        self.id = uuid.uuid4().hex[:12]
        self.lines, self.status, self.percent, self.eta = [], "running", None, None
        self.result = None      # e.g. {"path": "..."} filled by backup / move jobs so the page can continue the workflow
        self.need_sudo = False  # set when a move failed only because administrator rights are missing
        self._lock = threading.Lock()

    def log(self, level, title, why="", fix=""):
        with self._lock:
            self.lines.append({"level": level, "title": title, "why": why, "fix": fix, "t": time.strftime("%H:%M:%S")})

    def log_exception(self, exc, context=None):
        f = exception_to_finding(exc, context)
        self.log("error", f["title"], f["why"], f["fix"])

    def set_progress(self, percent, eta=None):
        self.percent, self.eta = percent, eta

    def finish(self, status):
        self.status = status

    def snapshot(self, since=0):
        with self._lock:
            return {"status": self.status, "percent": self.percent, "eta": self.eta, "result": self.result,
                    "need_sudo": self.need_sudo, "lines": self.lines[since:], "next": len(self.lines)}


class ConsoleJob(Job):
    """Same interface, but also prints (used by the command-line mode)."""

    def log(self, level, title, why="", fix=""):
        super().log(level, title, why, fix)
        tag = {"ok": "OK   ", "info": "INFO ", "warn": "WARN ", "block": "BLOCK", "error": "ERROR", "step": "STEP "}.get(level, level)
        print(f"[{tag}] {title}")
        if why:
            print(f"         why: {why}")
        if fix:
            print(f"         do : {fix}")

    def set_progress(self, percent, eta=None):
        super().set_progress(percent, eta)
        if percent is not None:
            print(f"         ... {percent:.0f}% done", flush=True)


# --------------------------------------------------------------------------- connection
PREFERRED_DRIVERS = [
    "ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server", "ODBC Driver 13 for SQL Server",
    "SQL Server Native Client 11.0", "SQL Server",
]


def _pyodbc():
    try:
        import pyodbc  # imported lazily so the pure functions/tests work without it
    except ImportError as e:
        raise EngineError("The Python package 'pyodbc' is not installed",
                          "This tool talks to SQL Server through ODBC.", "Run:  pip install pyodbc") from e
    return pyodbc


def _brace(value):
    """ODBC connection-string escaping: wrap in { } and double any closing brace."""
    return "{" + str(value).replace("}", "}}") + "}"


def connect(cfg):
    """
    cfg keys: server, port(optional), auth ('sql'|'windows'), user, password, trust (bool)

    autocommit=True is REQUIRED: BACKUP and RESTORE refuse to run inside a transaction.
    timeout=0 on the connection object means "no query timeout" - a restore can take hours.
    """
    pyodbc = _pyodbc()
    installed = pyodbc.drivers()
    driver = next((d for d in PREFERRED_DRIVERS if d in installed), None)
    if not driver:
        raise EngineError("No Microsoft ODBC driver for SQL Server is installed",
                          "pyodbc is only a bridge; the driver does the real talking. Found: " + (", ".join(installed) or "none"),
                          "Install 'ODBC Driver 18 for SQL Server' (README, section Install).")
    server = (cfg.get("server") or "localhost").strip()
    if cfg.get("port"):
        server += f",{str(cfg['port']).strip()}"
    parts = [f"DRIVER={{{driver}}}", f"SERVER={server}", "DATABASE=master", "APP=mssql-xplat"]
    if cfg.get("auth") == "windows":
        parts.append("Trusted_Connection=yes")
    else:
        parts += [f"UID={_brace(cfg.get('user', ''))}", f"PWD={_brace(cfg.get('password', ''))}"]
    if cfg.get("trust", True):
        parts.append("TrustServerCertificate=yes")
    try:
        conn = pyodbc.connect(";".join(parts), autocommit=True, timeout=15)
    except pyodbc.Error as e:
        raise EngineError(*[errors.explain(e)[k] for k in ("title", "why", "fix")]) from e
    conn.timeout = 0
    return conn


def query(conn, sql):
    """Run a statement that returns rows; give back a list of dicts. Non-row statements -> []."""
    cur = conn.cursor()
    try:
        cur.execute(sql)
        if cur.description is None:
            return []
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        cur.close()


def run_statement(conn, sql):
    """
    Run BACKUP/RESTORE/DBCC to completion.
    `while cur.nextset()` matters: SQL Server delivers some errors and all progress messages as extra
    result sets; without draining them an error could be silently missed.
    """
    cur = conn.cursor()
    try:
        cur.execute(sql)
        while cur.nextset():
            pass
    finally:
        cur.close()


# --------------------------------------------------------------------------- server facts
def get_server_info(conn):
    row = query(conn, """
        SELECT CAST(SERVERPROPERTY('ProductVersion') AS nvarchar(50))  AS pv,
               CAST(SERVERPROPERTY('Edition') AS nvarchar(128))        AS ed,
               CAST(SERVERPROPERTY('EngineEdition') AS int)            AS ee,
               CAST(SERVERPROPERTY('InstanceDefaultDataPath') AS nvarchar(512))   AS dd,
               CAST(SERVERPROPERTY('InstanceDefaultLogPath') AS nvarchar(512))    AS ld,
               CAST(SERVERPROPERTY('InstanceDefaultBackupPath') AS nvarchar(512)) AS bd,
               @@VERSION AS full_version""")[0]
    pv = row["pv"] or "0.0.0.0"
    ver = versions.parse_version(pv)

    os_name = None
    try:  # sys.dm_os_host_info exists on SQL Server 2017+; older servers are always Windows
        os_name = query(conn, "SELECT host_platform FROM sys.dm_os_host_info")[0]["host_platform"]
    except Exception:
        pass
    if not os_name:
        os_name = "Linux" if "Linux" in (row["full_version"] or "") else "Windows"
    style = "posix" if os_name.lower().startswith("linux") else "windows"

    data_dir = row["dd"]
    if not data_dir:  # very old servers: derive from where the master database lives
        try:
            m = query(conn, "SELECT physical_name FROM sys.master_files WHERE database_id = 1 AND file_id = 1")[0]["physical_name"]
            data_dir = paths.parent_dir(m, style)
        except Exception:
            data_dir = ""
    data_dir = paths.normalize_dir(data_dir, style)
    log_dir = paths.normalize_dir(row["ld"] or data_dir, style)
    backup_dir = paths.normalize_dir(row["bd"] or data_dir, style)
    return {
        "version": pv, "major": ver[0], "minor": ver[1], "build": ver[2],
        "product_name": versions.product_name(ver[0], ver[1]), "edition": row["ed"], "engine_edition": row["ee"],
        "os": "Linux" if style == "posix" else "Windows", "style": style,
        "data_dir": data_dir, "log_dir": log_dir, "backup_dir": backup_dir,
    }


def list_databases(conn):
    return [r["name"] for r in query(conn, "SELECT name FROM sys.databases WHERE state = 0 AND database_id <> 2 ORDER BY name")]


def get_service_account(conn):
    """Windows account the SQL Server service runs as (it is the account that must be allowed to read the .bak)."""
    try:
        r = query(conn, "SELECT TOP 1 service_account AS a FROM sys.dm_server_services WHERE servicename LIKE 'SQL Server (%'")
        return r[0]["a"] if r else None
    except Exception:
        return None


def file_exists(conn, path):
    """
    Ask SQL Server (not Python!) whether a path exists - because the SQL Server service is the one that
    must be able to see it. Uses xp_fileexist (undocumented but long-standing; works on Windows and Linux).
    Returns {'file','dir','parent'} or None if the check itself is unavailable.
    """
    try:
        r = query(conn, f"EXEC master.dbo.xp_fileexist {qlit(path)}")
        if not r:
            return None
        v = list(r[0].values())
        return {"file": bool(v[0]), "dir": bool(v[1]), "parent": bool(v[2])}
    except Exception:
        return None


def list_dir(conn, path):
    """Folder listing AS SQL SERVER SEES IT (xp_dirtree) - this is why the file picker works for remote servers."""
    rows = query(conn, f"EXEC master.sys.xp_dirtree {qlit(path)}, 1, 1")
    items = []
    for r in rows:
        v = list(r.values())
        items.append({"name": v[0], "is_file": bool(v[2])})
    items.sort(key=lambda x: (x["is_file"], x["name"].lower()))
    return items


# --------------------------------------------------------------------------- reading a backup
def _device(files):
    return ", ".join("DISK = " + qlit(f) for f in files)


def read_headers(conn, files):
    """RESTORE HEADERONLY: one row per backup set stored in the file (a file can hold many)."""
    return query(conn, f"RESTORE HEADERONLY FROM {_device(files)}")


def read_filelist(conn, files, position):
    """RESTORE FILELISTONLY: the logical/physical file names recorded inside backup set #position."""
    return query(conn, f"RESTORE FILELISTONLY FROM {_device(files)} WITH FILE = {int(position)}")


BACKUP_TYPES = {1: "FULL", 2: "LOG", 4: "FILE", 5: "DIFFERENTIAL", 6: "DIFFERENTIAL FILE", 7: "PARTIAL", 8: "DIFFERENTIAL PARTIAL"}


def choose_sets(headers, group_index, forced_position=None):
    """
    Decide which backup set(s) inside one file to restore.
      first file  -> the newest FULL backup (or the one the user numbered)
      later files -> the newest DIFFERENTIAL if present, otherwise ALL log backups, in order
    """
    by_pos = sorted(headers, key=lambda h: h.get("Position") or 0)
    if group_index == 0:
        if forced_position:
            return [h for h in by_pos if h.get("Position") == int(forced_position)]
        fulls = [h for h in by_pos if h.get("BackupType") == 1]
        if not fulls:
            return []
        return [max(fulls, key=lambda h: (h.get("BackupFinishDate") or dt.datetime.min, h.get("Position") or 0))]
    diffs = [h for h in by_pos if h.get("BackupType") == 5]
    if diffs:
        return [max(diffs, key=lambda h: (h.get("BackupFinishDate") or dt.datetime.min, h.get("Position") or 0))]
    return [h for h in by_pos if h.get("BackupType") == 2]


def _cert_exists(conn, thumbprint_bytes):
    if not thumbprint_bytes:
        return False
    hexs = bytes(thumbprint_bytes).hex()
    return query(conn, f"SELECT COUNT(*) AS n FROM master.sys.certificates WHERE thumbprint = 0x{hexs}")[0]["n"] > 0


# --------------------------------------------------------------------------- THE BRAIN
def build_plan(conn, p):
    """
    Look at the backup + the target server and return:
      findings  plain-language messages (ok / info / warn / block)
      mapping   source path -> target path for every file
      steps     the T-SQL statements, each with a label and a 'why'
      can_run   False if any finding is a 'block'
    payload p keys: files[], stripes, position, target_db, data_dir, log_dir, overrides{}, replace, force, verify, checkdb
    """
    srv = get_server_info(conn)
    F = []
    style = srv["style"]
    res = {"server": srv, "findings": F, "backups": [], "mapping": [], "steps": [], "script": "",
           "can_run": False, "target_db": None, "data_dir": None, "log_dir": None}

    def blocked():
        return any(f["level"] in ("block", "error") for f in F)

    def finish():
        res["can_run"] = bool(res["steps"]) and not blocked()
        return res

    style_text = "Linux (/forward/slashes, case-sensitive)" if style == "posix" else "Windows (C:\\drive\\backslashes)"
    F.append(finding(
        "info", f"Target: {srv['product_name']} ({srv['version']}) on {srv['os']} - {srv['edition']}",
        f"This is where the backup will be restored. Every file path below is written for {style_text}."))

    if srv["engine_edition"] in (versions.AZURE_SQL_DB_ENGINE_EDITION, versions.AZURE_MI_ENGINE_EDITION):
        F.append(finding("block", "This target is an Azure SQL service",
                         "Azure SQL Database cannot restore .bak files; Managed Instance restores only from Azure Blob (URL).",
                         "Use a SQL Server instance (VM/on-premises/container), or use BACPAC/Azure migration tools."))
        return finish()

    files = [f.strip() for f in (p.get("files") or []) if f and f.strip()]
    if not files:
        F.append(finding("block", "No backup file given", "Nothing to restore.", "Type or browse to at least one .bak path."))
        return finish()

    # ---- 1. path style + visibility of the backup files
    for f in files:
        if paths.detect_style(f) != style:
            F.append(finding(
                "block", f"'{f}' is written for the wrong operating system",
                f"The SQL Server service runs on {srv['os']} and opens the file itself, so the path must be written the way "
                f"{srv['os']} sees it. Python does not copy the file for you.",
                "Copy the .bak to the SQL Server machine first (scp / WinSCP / SMB share), then enter the path on THAT machine, "
                + ("e.g. /var/opt/mssql/data/MyDb.bak" if style == "posix" else "e.g. D:\\Backups\\MyDb.bak")))
    if blocked():
        return finish()
    unknown = False
    for f in files:
        ex = file_exists(conn, f)
        if ex is None:
            unknown = True
        elif not ex["file"]:
            F.append(finding(
                "block", f"SQL Server cannot see '{f}'",
                "Either the file is not there, the name differs in upper/lower case (Linux is case-sensitive), or the SQL Server "
                "service account has no permission to the folder.",
                "EASIEST: open the 'Move / hand-off' tab and copy the file into the SQL Server folder - the tool fixes the permissions for you "
                "(Linux: owner mssql; Windows: grants the SQL Server service account Read)."))
    if unknown:
        F.append(finding("info", "Could not pre-check that the file exists",
                         "xp_fileexist is not available to this login, so existence will be checked by the restore itself.", ""))
    if blocked():
        return finish()

    # ---- 2. read what is inside the backup
    groups = [files] if p.get("stripes") else [[f] for f in files]
    chain = []  # [(files_of_group, header_row)]
    for gi, g in enumerate(groups):
        try:
            headers = read_headers(conn, g)
        except Exception as e:
            F.append(exception_to_finding(e, f"Reading {', '.join(g)}"))
            return finish()
        chosen = choose_sets(headers, gi, p.get("position") if gi == 0 else None)
        if not chosen:
            found = ", ".join(sorted({BACKUP_TYPES.get(h.get("BackupType"), str(h.get("BackupType"))) for h in headers})) or "nothing"
            F.append(finding(
                "block", f"No usable backup set in {g[0]}" if gi == 0 else f"Nothing to apply from {g[0]}",
                f"The file contains: {found}. " + ("A restore must START with a FULL backup." if gi == 0 else
                                                   "Later files may only contain DIFFERENTIAL or LOG backups."),
                "Supply a full backup first (or give the correct 'backup set number')."))
            return finish()
        for h in chosen:
            chain.append((g, h))

    first = chain[0][1]
    if first.get("BackupType") != 1:
        F.append(finding("block", f"The first backup is {BACKUP_TYPES.get(first.get('BackupType'), '?')}, not FULL",
                         "Differential/log backups only make sense on top of a restored full backup.", "Put a FULL backup first."))
        return finish()

    for g, h in chain:
        res["backups"].append({
            "file": ", ".join(g), "position": h.get("Position"), "type": BACKUP_TYPES.get(h.get("BackupType"), "?"),
            "database": h.get("DatabaseName"), "server": h.get("ServerName"),
            "version": f"{h.get('SoftwareVersionMajor')}.{h.get('SoftwareVersionMinor')}.{h.get('SoftwareVersionBuild')}",
            "product": versions.product_name(h.get("SoftwareVersionMajor"), h.get("SoftwareVersionMinor")),
            "compat": h.get("CompatibilityLevel"), "collation": h.get("Collation"),
            "size": versions.human_bytes(h.get("BackupSize")), "finished": jsonable(h.get("BackupFinishDate")),
            "compressed": bool(h.get("Compressed")), "checksums": bool(h.get("HasBackupChecksums")),
        })

    src_db = first.get("DatabaseName")
    bmaj, bmin, bbuild = first.get("SoftwareVersionMajor") or 0, first.get("SoftwareVersionMinor") or 0, first.get("SoftwareVersionBuild") or 0
    bname, tname = versions.product_name(bmaj, bmin), srv["product_name"]
    F.append(finding("info", f"Backup: database '{src_db}' made by {bname} ({bmaj}.{bmin}.{bbuild}), compatibility level {first.get('CompatibilityLevel')}",
                     "Read from the backup header (RESTORE HEADERONLY). The .bak file format is identical on Windows and Linux, "
                     "so the operating system that made the backup does not matter - the SQL Server VERSION does."))

    # ---- 3. version gate (the rule that cannot be bypassed)
    if bmaj > srv["major"]:
        F.append(finding(
            "block", f"Backup is from {bname} but the target is {tname} - a NEWER backup cannot go to an OLDER server",
            "SQL Server upgrades a database's internal format during restore and can never downgrade it. This rule is identical for "
            "Windows->Linux, Linux->Windows and same-OS restores.",
            f"Restore on {bname} or newer. If you truly need the data on {tname}: script schema+data from the source "
            "(SSMS Generate Scripts / bcp / BACPAC). See README 'If the target is older'."))
        return finish()
    if bmaj < versions.OLDEST_RESTORABLE_MAJOR:
        F.append(finding(
            "block", f"{bname} backups cannot be restored directly by {tname}",
            "Modern versions only accept backups from SQL Server 2005 (compatibility level 90) or newer.",
            "Restore it first on an intermediate SQL Server 2005-2014 instance, back it up again, then use this tool. "
            "(A free Developer edition in Docker/VM works.)"))
        return finish()
    if bmaj < srv["major"]:
        F.append(finding(
            "info", f"Upgrade path: {bname} -> {tname}",
            "Restore will upgrade the database's internal format. This is one-way: after it, the database cannot go back to the older version. "
            "Keep the original .bak safe.", "After the restore, test the app, then consider raising the compatibility level."))
    else:
        F.append(finding("ok", "Same SQL Server major version", "No format upgrade needed."))
        if (bmin, bbuild) > (srv["minor"], srv["build"]):
            F.append(finding("warn", f"Backup was made on a newer update level ({bmaj}.{bmin}.{bbuild}) than the target ({srv['version']})",
                             "Within one version, a newer cumulative update can add features an older update lacks "
                             "(example: TDE-compressed 2019 CU16+ backups do not restore on older 2019 CUs).",
                             "Apply the latest cumulative update to the target if the restore fails."))
    for g, h in chain[1:]:
        if (h.get("SoftwareVersionMajor") or 0) > srv["major"]:
            F.append(finding("block", f"{g[0]} was made by a newer SQL Server than the target", "Same one-way rule as above.", "Remove it from the list."))

    cl, native = first.get("CompatibilityLevel") or 0, versions.NATIVE_COMPAT.get(srv["major"])
    if 0 < cl < 100:
        F.append(finding("info", f"Compatibility level {cl} will be raised to 100", "Level 90 (SQL 2005) databases are bumped to 100 by modern servers.", ""))
    elif native and cl and cl < native:
        F.append(finding("info", f"Database keeps compatibility level {cl} (the target's native level is {native})",
                         "SQL Server keeps the old behaviour so applications do not change. Nothing breaks.",
                         f"Later, after testing: ALTER DATABASE [db] SET COMPATIBILITY_LEVEL = {native};"))

    # ---- 4. things inside the backup that a given target may not support
    try:
        filelist = read_filelist(conn, groups[0], first["Position"])
    except Exception as e:
        F.append(exception_to_finding(e, "Reading the file list"))
        return finish()
    filelist = [f for f in filelist if f.get("IsPresent") in (None, 1, True)]

    if any((f.get("Type") or "").upper() == "S" for f in filelist):
        if style == "posix":
            F.append(finding("warn", "The backup contains FILESTREAM / FileTable / In-Memory OLTP containers",
                             "FILESTREAM and FileTable are not supported on SQL Server for Linux. (In-Memory OLTP works on Linux, but a database made by "
                             "SQL Server 2014 with In-Memory OLTP cannot be restored there directly.)",
                             "If you only use In-Memory OLTP and the source is 2016+, ignore this. Otherwise restore on Windows, or stop using FILESTREAM."))
        else:
            F.append(finding("info", "The backup contains FILESTREAM / In-Memory OLTP containers",
                             "The target instance must have FILESTREAM enabled for FILESTREAM data.",
                             "Windows: SQL Server Configuration Manager > SQL Server Services > Properties > FILESTREAM."))
    if style == "posix" and any((f.get("Type") or "").upper() == "F" for f in filelist):
        F.append(finding("warn", "The backup contains full-text catalog files", "Full-text on Linux needs the mssql-server-fts package.",
                         "sudo apt-get install mssql-server-fts (Ubuntu)."))

    if any(f.get("TDEThumbprint") for f in filelist):
        have = all(_cert_exists(conn, f.get("TDEThumbprint")) for f in filelist if f.get("TDEThumbprint"))
        F.append(finding("ok" if have else "block",
                         "Database is TDE-encrypted - matching certificate " + ("found on the target" if have else "NOT found on the target"),
                         "A TDE database can be restored only where the certificate that protects its key already exists in 'master'.",
                         "" if have else "On the source: BACKUP CERTIFICATE ... TO FILE + PRIVATE KEY. On the target: CREATE MASTER KEY, then "
                                         "CREATE CERTIFICATE ... FROM FILE. See README 'Encrypted backups (TDE)'."))
    if first.get("EncryptorThumbprint"):
        have = _cert_exists(conn, first.get("EncryptorThumbprint"))
        F.append(finding("ok" if have else "block",
                         "The backup file itself is encrypted - key " + ("found" if have else "NOT found on the target"),
                         "Backup encryption needs the same certificate/asymmetric key on the target.",
                         "" if have else "Restore the certificate/key into 'master' on the target first (README 'Encrypted backups')."))

    if srv["engine_edition"] == versions.EXPRESS_ENGINE_EDITION:
        data_bytes = sum(int(f.get("Size") or 0) for f in filelist if (f.get("Type") or "").upper() == "D")
        if data_bytes > versions.EXPRESS_DB_LIMIT_BYTES:
            F.append(finding("warn", f"Data files total {versions.human_bytes(data_bytes)} but Express edition allows 10 GB per database",
                             "The restore may fail or the database may stop accepting writes.", "Use Standard/Developer/Enterprise edition."))

    if first.get("Collation"):
        try:
            n = query(conn, f"SELECT COUNT(*) AS n FROM sys.fn_helpcollations() WHERE name = {qlit(first['Collation'])}")[0]["n"]
            if n == 0:
                F.append(finding("warn", f"Collation '{first['Collation']}' is not known to the target",
                                 "The restore may fail, or text sorting would change.", "Use a server version that knows that collation."))
        except Exception:
            pass

    # ---- 5. target database name
    target_db = (p.get("target_db") or "").strip() or src_db
    res["target_db"] = target_db
    exists = query(conn, f"SELECT name, state_desc FROM sys.databases WHERE name = {qlit(target_db)}")
    replace, force = bool(p.get("replace")), bool(p.get("force"))
    if exists:
        if replace:
            F.append(finding("warn", f"Database '{target_db}' already exists and WILL BE OVERWRITTEN",
                             "You ticked 'Replace existing database' (RESTORE ... WITH REPLACE). Its current contents are lost.",
                             "Take a backup of the existing database first if unsure."))
        else:
            F.append(finding("block", f"A database named '{target_db}' already exists",
                             "SQL Server will not overwrite a database unless told to.",
                             "Type a different 'Target database name', or tick 'Replace existing database'."))

    # ---- 6. folders and the path mapping (THE core of Windows <-> Linux)
    data_dir = paths.normalize_dir(p.get("data_dir") or srv["data_dir"], style)
    log_dir = paths.normalize_dir(p.get("log_dir") or srv["log_dir"], style)
    res["data_dir"], res["log_dir"] = data_dir, log_dir
    for label, d in (("data", data_dir), ("log", log_dir)):
        if paths.detect_style(d) != style:
            F.append(finding("block", f"The {label} folder '{d}' is written for the wrong operating system",
                             f"The target is {srv['os']}.", "Clear the box to use the server's default folder."))
    if blocked():
        return finish()

    taken = [r["physical_name"].lower() for r in query(
        conn, "SELECT physical_name, DB_NAME(database_id) AS db FROM sys.master_files"
        + (f" WHERE DB_NAME(database_id) <> {qlit(target_db)}" if replace else "")) if r.get("physical_name")]
    mapping = paths.plan_target_paths(filelist, data_dir, log_dir, style, src_db, target_db, taken)
    overrides = p.get("overrides") or {}
    for m in mapping:
        if overrides.get(m["logical"]):
            o = overrides[m["logical"]].strip()
            if paths.detect_style(o) != style:
                F.append(finding("block", f"Path you typed for '{m['logical']}' is for the wrong OS: {o}", f"Target is {srv['os']}.", "Fix the path."))
            else:
                m["target"], m["note"] = o, "path set by you"
    res["mapping"] = mapping
    for m in mapping:
        if m["source"] != m["target"]:
            src_style = paths.detect_style(m["source"])
            m["why"] = ("Backup stored the original location; moved to the target server's folder"
                        + (f" ({'Windows' if src_style == 'windows' else 'Linux'} -> {srv['os']} path)" if src_style != style else ""))
    folders = sorted({paths.parent_dir(m["target"], style) for m in mapping if m["type"] != "S"})
    for d in folders:
        ex = file_exists(conn, d)
        if ex is not None and not ex["dir"]:
            F.append(finding("block", f"Target folder '{d}' does not exist",
                             "SQL Server creates database files but never creates folders.",
                             ("sudo mkdir -p '%s' && sudo chown mssql:mssql '%s'" % (d, d)) if style == "posix"
                             else f"Create the folder {d} and give the SQL Server service account Modify permission."))
    for m in mapping:
        ex = file_exists(conn, m["target"])
        if ex and ex["file"]:
            F.append(finding("warn", f"A file already exists at {m['target']}",
                             "If it belongs to another database the restore fails (error 1834); if it is a leftover from a dropped database it is overwritten.",
                             "Choose another folder/name if unsure."))
    if blocked():
        return finish()

    # ---- 7. build the T-SQL
    steps, db = [], qname(target_db)
    if exists and replace and force:
        steps.append({"label": "Disconnect other users", "kind": "prep",
                      "why": "RESTORE needs exclusive access to an existing database.",
                      "sql": f"ALTER DATABASE {db} SET SINGLE_USER WITH ROLLBACK IMMEDIATE;"})
    if p.get("verify"):
        for g, h in chain:
            opts = f"FILE = {h['Position']}" + (", CHECKSUM" if h.get("HasBackupChecksums") else "")
            steps.append({"label": f"Verify {g[0]} (set {h['Position']})", "kind": "verify",
                          "why": "RESTORE VERIFYONLY reads the whole file to prove it is complete and readable, without restoring.",
                          "sql": f"RESTORE VERIFYONLY FROM {_device(g)} WITH {opts};"})
    n = len(chain)
    for i, (g, h) in enumerate(chain):
        last = i == n - 1
        is_log = h.get("BackupType") == 2
        opts = [f"FILE = {h['Position']}"]
        if i == 0:
            opts += [f"MOVE {qlit(m['logical'])} TO {qlit(m['target'])}" for m in mapping]
            if replace:
                opts.append("REPLACE")
        if h.get("HasBackupChecksums"):
            opts.append("CHECKSUM")
        opts += ["RECOVERY" if last else "NORECOVERY", "STATS = 5"]
        kind = "LOG" if is_log else "DATABASE"
        steps.append({
            "label": f"Restore {BACKUP_TYPES.get(h.get('BackupType'), '?').lower()} backup from {g[0]}"
                     + ("" if last else " (database stays 'Restoring' until the last step)"),
            "kind": "restore",
            "why": ("MOVE ... TO ... rewrites every file location recorded in the backup so it matches this server's OS and folders."
                    if i == 0 else "Applied on top of the previous restore."),
            "sql": f"RESTORE {kind} {db} FROM {_device(g)} WITH " + ", ".join(opts) + ";"})
    if exists and replace and force:
        steps.append({"label": "Allow users again", "kind": "post", "why": "Undo the single-user mode used for the restore.",
                      "sql": f"ALTER DATABASE {db} SET MULTI_USER;"})
    if p.get("checkdb"):
        steps.append({"label": "Check database integrity (DBCC CHECKDB)", "kind": "post",
                      "why": "Proves the restored database has no corruption. Can take long on big databases.",
                      "sql": f"DBCC CHECKDB ({qlit(target_db)}) WITH NO_INFOMSGS;"})
    res["steps"] = steps
    res["script"] = (
        f"-- Generated by mssql-xplat on {time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"-- Target: {tname} ({srv['version']}) on {srv['os']}\n"
        "-- You can run this script yourself in SSMS / Azure Data Studio / sqlcmd instead of using the tool.\n\n"
        + "\n".join(f"-- {s['label']}\n-- why: {s['why']}\n{s['sql']}\n" for s in steps))
    if not blocked():
        F.append(finding("ok", "All checks passed - ready to restore", "No blocking problem was found.", "Review the mapping table, then press Restore."))
    return finish()


# --------------------------------------------------------------------------- running a restore
def _poll_progress(cfg, spid, job, stop):
    """Second connection: reads percent_complete of the session that is restoring/backing up."""
    try:
        c2 = connect(cfg)
    except Exception:
        return
    try:
        while not stop.wait(1.5):
            try:
                r = query(c2, f"SELECT percent_complete AS p, estimated_completion_time AS eta FROM sys.dm_exec_requests WHERE session_id = {int(spid)}")
                if r and r[0]["p"]:
                    job.set_progress(round(float(r[0]["p"]), 1), (r[0]["eta"] or 0) / 1000)
            except Exception:
                pass
    finally:
        c2.close()


def post_restore_report(conn, db, job):
    qdb = qname(db)
    try:
        r = query(conn, f"SELECT state_desc, compatibility_level AS cl, collation_name, recovery_model_desc AS rm FROM sys.databases WHERE name = {qlit(db)}")[0]
        job.log("ok", f"Database '{db}' is {r['state_desc']} (compatibility {r['cl']}, collation {r['collation_name']}, recovery {r['rm']})")
    except Exception:
        return
    try:
        orphans = query(conn, f"""
            SELECT dp.name, dp.type_desc FROM {qdb}.sys.database_principals dp
            LEFT JOIN sys.server_principals sp ON dp.sid = sp.sid
            WHERE dp.type IN ('S','U','G') AND dp.principal_id > 4 AND dp.sid IS NOT NULL AND sp.sid IS NULL
              AND dp.authentication_type_desc IN ('INSTANCE','WINDOWS') AND dp.name NOT LIKE '##%'""")
        if orphans:
            names = ", ".join(o["name"] for o in orphans[:15])
            job.log("warn", f"{len(orphans)} database user(s) have no matching login on this server: {names}",
                    "Logins live in 'master', not in the backup. The users came across but cannot sign in (they are 'orphaned'). "
                    "Windows-account users also cannot work on Linux unless Active Directory authentication is configured.",
                    "SQL users: CREATE LOGIN ... WITH PASSWORD='...', SID=<old sid> (README 'Orphaned users'), or "
                    "ALTER USER [name] WITH LOGIN = [name];")
        else:
            job.log("ok", "No orphaned database users")
    except Exception:
        pass
    job.log("info", "Not inside a backup, so check by hand",
            "A database backup does not contain server logins, SQL Agent jobs, linked servers, credentials or server settings.",
            "See README 'After the restore'.")


def execute_restore(cfg, payload, job):
    conn = None
    try:
        job.log("step", "Connecting to SQL Server")
        conn = connect(cfg)
        job.log("step", "Analyzing the backup and the target server")
        plan = build_plan(conn, payload)
        for f in plan["findings"]:
            job.log(f["level"], f["title"], f["why"], f["fix"])
        if not plan["can_run"]:
            job.log("error", "Restore NOT started", "At least one check is marked BLOCK, so running would fail or be unsafe.",
                    "Fix the blocked items above and try again. Nothing was changed on the server.")
            job.finish("failed")
            return
        spid = query(conn, "SELECT @@SPID AS s")[0]["s"]
        stop = threading.Event()
        threading.Thread(target=_poll_progress, args=(cfg, spid, job, stop), daemon=True).start()
        n = len(plan["steps"])
        try:
            for i, st in enumerate(plan["steps"], 1):
                job.log("step", f"Step {i}/{n}: {st['label']}", st["why"])
                t0 = time.time()
                run_statement(conn, st["sql"])
                job.log("ok", f"Step {i}/{n} finished in {fmt_seconds(time.time() - t0)}")
                job.set_progress(None)
        except Exception as e:
            job.log_exception(e, f"Step {i}/{n} failed")
            try:
                st_row = query(conn, f"SELECT state_desc FROM sys.databases WHERE name = {qlit(plan['target_db'])}")
                if st_row and st_row[0]["state_desc"] == "RESTORING":
                    job.log("warn", f"Database '{plan['target_db']}' is left in RESTORING state",
                            "That is normal after a partly finished restore chain.",
                            f"Fix the cause and run the script again, or remove it: DROP DATABASE {qname(plan['target_db'])};")
            except Exception:
                pass
            job.finish("failed")
            return
        finally:
            stop.set()
        post_restore_report(conn, plan["target_db"], job)
        job.log("ok", "Restore finished successfully")
        job.finish("done")
    except Exception as e:
        job.log_exception(e)
        job.finish("failed")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


# --------------------------------------------------------------------------- creating a backup
def default_backup_name(db, srv):
    stamp = time.strftime("%Y%m%d_%H%M%S")
    tag = "linux" if srv["style"] == "posix" else "win"
    return paths.sanitize_component(f"{db}_{stamp}_sql{srv['major']}_{tag}.bak", srv["style"])


def execute_backup(cfg, payload, job):
    conn = None
    try:
        job.log("step", "Connecting to SQL Server")
        conn = connect(cfg)
        srv = get_server_info(conn)
        db = (payload.get("database") or "").strip()
        row = query(conn, f"SELECT state_desc, is_encrypted FROM sys.databases WHERE name = {qlit(db)}") if db else []
        if not row:
            raise EngineError(f"Database '{db}' not found", "", "Pick a database from the list.")
        if row[0]["state_desc"] != "ONLINE":
            raise EngineError(f"Database '{db}' is {row[0]['state_desc']}", "Only ONLINE databases can be backed up.", "")
        directory = paths.normalize_dir(payload.get("dest_dir") or srv["backup_dir"], srv["style"])
        if paths.detect_style(directory) != srv["style"]:
            raise EngineError(f"Folder '{directory}' is for the wrong operating system",
                              f"The server runs on {srv['os']} and writes the file itself.", "Use a folder on the SQL Server machine.")
        name = paths.sanitize_component(payload.get("file_name") or default_backup_name(db, srv), srv["style"])
        if not name.lower().endswith((".bak", ".bkp")):
            name += ".bak"
        target = paths.join_dir(directory, name, srv["style"])
        d = file_exists(conn, directory)
        if d is not None and not d["dir"]:
            raise EngineError(f"Folder '{directory}' does not exist on the server",
                              "SQL Server will not create folders.",
                              (f"sudo mkdir -p '{directory}' && sudo chown mssql:mssql '{directory}'") if srv["style"] == "posix" else "Create it first.")
        f = file_exists(conn, target)
        if f and f["file"] and not payload.get("overwrite"):
            raise EngineError(f"'{target}' already exists", "The tool never overwrites a backup silently.", "Change the file name or tick 'Overwrite'.")
        if row[0]["is_encrypted"]:
            job.log("warn", "This database uses TDE (encrypted at rest)",
                    "The backup is also protected: restoring it elsewhere needs the same certificate in 'master' on the target.",
                    "Back up the certificate now (README 'Encrypted backups (TDE)').")
        job.log("info", f"Backing up '{db}' from {srv['product_name']} on {srv['os']}",
                f"The file can be restored on {srv['product_name']} or newer, on Windows OR Linux. It can NOT be restored on an older version.")
        opts = ["INIT", "STATS = 5", f"NAME = {qlit(db + ' full backup')}"]
        if payload.get("copy_only", True):
            opts.append("COPY_ONLY")
        if payload.get("checksum", True):
            opts.append("CHECKSUM")
        compress = payload.get("compress", True)

        def sql(c):
            return f"BACKUP DATABASE {qname(db)} TO DISK = {qlit(target)} WITH " + ", ".join(opts + (["COMPRESSION"] if c else []))

        spid = query(conn, "SELECT @@SPID AS s")[0]["s"]
        stop = threading.Event()
        threading.Thread(target=_poll_progress, args=(cfg, spid, job, stop), daemon=True).start()
        t0 = time.time()
        try:
            job.log("step", f"Writing {target}", "COPY_ONLY keeps your normal backup chain untouched; CHECKSUM lets restore detect corruption.")
            try:
                run_statement(conn, sql(compress))
            except Exception as e:
                if compress and "compress" in str(e).lower():
                    job.log("warn", "Compression is not available here - retrying without it", "Some editions cannot create compressed backups.")
                    run_statement(conn, sql(False))
                else:
                    raise
        finally:
            stop.set()
        job.log("ok", f"Backup written in {fmt_seconds(time.time() - t0)}")
        job.set_progress(None)
        if payload.get("checksum", True):
            job.log("step", "Verifying the new file (RESTORE VERIFYONLY)", "Proves the file can be read back completely.")
            run_statement(conn, f"RESTORE VERIFYONLY FROM DISK = {qlit(target)} WITH CHECKSUM;")
            job.log("ok", "Verification passed")
        job.result = {"path": target, "database": db}
        h = read_headers(conn, [target])[-1]
        job.log("ok", f"File: {target}  ({versions.human_bytes(h.get('BackupSize'))}, "
                      f"{'compressed ' + versions.human_bytes(h.get('CompressedBackupSize')) if h.get('Compressed') else 'not compressed'})")
        move_hint = ("Linux: the file is owned by 'mssql'; to copy it out use  sudo cp  then  sudo chown $USER  (or scp as root)."
                     if srv["style"] == "posix" else "Windows: copy it with Explorer/robocopy/scp; the file is readable by administrators.")
        job.log("info", "Next: open the 'Move / hand-off' tab to put this backup on your Desktop, ready for the other platform",
                "The file itself needs no conversion. The hand-off package adds a restore script written for the platform you choose, "
                "and the tool handles the file permissions. " + move_hint)
        job.finish("done")
    except Exception as e:
        job.log_exception(e)
        job.finish("failed")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
