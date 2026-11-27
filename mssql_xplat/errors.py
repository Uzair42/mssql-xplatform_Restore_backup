"""
errors.py - turn cryptic SQL Server / ODBC errors into "what happened, why, what to do".

pyodbc error text looks like:
  ('42000', "[42000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Cannot open backup
   device '/x.bak'. Operating system error 2(...). (3201) (SQLExecDirectW)")
The number in parentheses is the SQL Server error number; we match on it.
"""
import re

# number -> (title, why, fix)
SQL_ERRORS = {
    3201: ("SQL Server could not open the backup file",
           "The SQL Server SERVICE opens the file, not you and not this tool. The path must exist on the SQL Server "
           "machine and the service account must be allowed to read it.",
           "Check spelling (Linux paths are case-sensitive). EASIEST: use the 'Move / hand-off' tab to copy the file into the SQL Server folder - "
           "the tool sets the right owner (Linux: mssql) or grants the service account Read (Windows). Manual Linux fix: "
           "sudo cp file.bak /var/opt/mssql/backups/ && sudo chown mssql:mssql /var/opt/mssql/backups/file.bak"),
    3241: ("The file is not a valid, complete SQL Server backup",
           "Either it is not a .bak made by SQL Server, the copy was cut short/corrupted, or it is only one stripe "
           "of a multi-file backup.", "Re-copy the file and compare checksums (sha256sum / Get-FileHash). For striped "
           "backups supply ALL files and tick 'stripes of ONE backup'."),
    3242: ("The file is not a valid SQL Server backup", "SQL Server could not recognise the file format.",
           "Make sure the copy finished (binary mode for FTP) and that it is a SQL Server .bak, not a zip/other format."),
    3243: ("The backup is incomplete (a stripe is missing)", "The backup was written to several files and some are missing.",
           "Supply every stripe and tick 'stripes of ONE backup'."),
    3203: ("SQL Server could not read the whole backup", "The file is damaged or the disk/network share failed mid-read.",
           "Copy the file again and verify its checksum. Try RESTORE VERIFYONLY on the copy."),
    3169: ("The backup was made by a NEWER SQL Server than the target",
           "SQL Server restores backups only on the same or a newer version. The on-disk format of a newer version "
           "is unknown to an older engine, and databases can never be downgraded.",
           "Restore on a server whose version is >= the backup's version. See README 'If the target is older'."),
    3154: ("A different database with this name already exists",
           "The backup belongs to another database than the one already using this name; SQL Server refuses to "
           "overwrite it silently.", "Choose a new database name, or tick 'Replace existing database' if you are sure."),
    3159: ("The tail of the log of the existing database has not been backed up",
           "SQL Server protects uncommitted work in an existing database before overwriting it.",
           "Tick 'Replace existing database' (WITH REPLACE) if you do not need that work."),
    3101: ("The database is in use, so it cannot be overwritten",
           "RESTORE needs exclusive access; other connections are still open.",
           "Tick 'Force disconnect users' (SET SINGLE_USER WITH ROLLBACK IMMEDIATE) or close those connections."),
    3156: ("A file in the backup has no new location", "A file inside the backup was not given a MOVE target.",
           "Re-run Analyze and make sure every file in the mapping table has a target path."),
    5133: ("A target folder does not exist",
           "SQL Server will not create folders; it only creates the database files inside existing folders.",
           "Create it first. Linux: sudo mkdir -p <dir> && sudo chown mssql:mssql <dir>. Windows: create the folder."),
    5123: ("SQL Server could not create a database file",
           "The folder exists but the SQL Server service account is not allowed to write there, or the disk is full.",
           "Linux: sudo chown mssql:mssql <dir>. Windows: grant 'Modify' to the SQL Server service account. "
           "Check free disk space."),
    1834: ("A target file is already used by another database",
           "Two databases cannot share one file.", "Pick a different data/log folder or a different file name."),
    33111: ("Encryption certificate/key missing on the target",
            "The backup is encrypted (TDE or backup encryption). The matching certificate must exist in 'master' "
            "on the target BEFORE you restore.", "See README 'Encrypted backups (TDE)': BACKUP CERTIFICATE on the source, "
            "CREATE CERTIFICATE ... FROM FILE on the target."),
    33091: ("Encryption certificate/key missing on the target",
            "The backup is encrypted and the target has no matching certificate or key.",
            "See README 'Encrypted backups (TDE)'."),
    4305: ("The log backup does not follow the previous restore",
           "Log backups must be applied in order with no gap.", "Supply the log files in the right order, starting "
           "with the one that continues from your full/differential backup."),
    3136: ("The differential backup does not match the full backup",
           "A differential can only be applied on top of the exact full backup it was based on.",
           "Supply the matching full backup first, then the differential."),
    3117: ("Cannot apply this backup - the database is not in a restoring state",
           "Differential/log backups need a preceding full restore done WITH NORECOVERY.",
           "List the full backup first; this tool then restores it WITH NORECOVERY automatically."),
    1844: ("Backup compression is not available on this edition",
           "Some editions cannot CREATE compressed backups.", "Untick 'Compress'."),
    4060: ("The login cannot open the database", "The login has no access to that database.", "Use a login with access (sysadmin)."),
    18456: ("Login failed", "The server rejected the user name or password.",
            "Check the login/password. For 'sa' make sure the password is the one set during setup."),
    229: ("Permission denied", "The login lacks permission for this action.",
          "Use a sysadmin login (or one with dbcreator + the needed backup rights)."),
}

OS_ERRORS = {
    2: "OS error 2: file not found - wrong path/name, or SQL Server cannot see that folder.",
    3: "OS error 3: folder not found - a folder in the path does not exist.",
    5: "OS error 5: access denied - the SQL Server service account lacks permission (Linux: file/folder must be "
       "readable/writable by user 'mssql').",
    13: "OS error 13: permission denied (Linux) - fix with chown/chmod for user 'mssql'.",
    32: "OS error 32: file is in use by another process.",
    112: "OS error 112: disk is full - free space or choose another folder.",
    123: "OS error 123: invalid file name - the path contains characters the target OS does not allow.",
}

CONNECTION_PATTERNS = [
    ("certificate verify failed", ("The server's TLS certificate is not trusted",
        "ODBC Driver 18 encrypts by default and a fresh SQL Server uses a self-signed certificate.",
        "Tick 'Trust server certificate' (fine for your own server / localhost).")),
    ("ssl provider", ("TLS/SSL handshake failed", "Often a certificate or TLS-version mismatch (old servers + new driver).",
        "Tick 'Trust server certificate'; for very old servers use ODBC Driver 17.")),
    ("login timeout expired", ("Could not reach the server in time",
        "Wrong host/port, SQL Server is stopped, or a firewall blocks TCP 1433.",
        "Check the service (Linux: systemctl status mssql-server; Windows: services.msc) and the port.")),
    ("could not open a connection", ("Could not connect to the server", "Server down, wrong name/port, or TCP/IP disabled.",
        "Verify host:port, that SQL Server listens on TCP (SQL Server Configuration Manager on Windows), and the firewall.")),
    ("connection refused", ("Connection refused", "Nothing is listening on that host:port.", "Start SQL Server or fix the port.")),
    ("data source name not found", ("No ODBC driver found", "pyodbc could not find a Microsoft ODBC driver.",
        "Install 'ODBC Driver 18 for SQL Server' (README section Install).")),
    ("can't open lib", ("ODBC driver library cannot be loaded", "The driver is not installed or a dependency (unixODBC) is missing.",
        "Install msodbcsql18 and unixodbc (README section Install).")),
]


def explain(exc):
    """Return {'title','why','fix','code','raw'} for any exception."""
    text = str(exc)
    raw = " ".join(m.strip() for m in re.findall(r"\[SQL Server\](.*?)\s*\(\d+\)", text, flags=re.S)) or text
    raw = re.sub(r"\s+", " ", raw)[:500]
    nums = [int(n) for n in re.findall(r"\((\d{3,6})\)", text)]
    os_match = re.search(r"operating system error (\d+)", raw, re.I)
    os_hint = OS_ERRORS.get(int(os_match.group(1))) if os_match else None

    for n in nums:
        if n in SQL_ERRORS:
            title, why, fix = SQL_ERRORS[n]
            if os_hint:
                fix = os_hint + " " + fix
            return {"title": title, "why": f"{why}  [SQL Server error {n}: {raw}]", "fix": fix, "code": n, "raw": raw}

    low = text.lower()
    for needle, (title, why, fix) in CONNECTION_PATTERNS:
        if needle in low:
            return {"title": title, "why": f"{why}  [{raw}]", "fix": fix, "code": None, "raw": raw}

    return {"title": "SQL Server reported an error", "why": raw,
            "fix": (os_hint or "Read the message above; search the error number on learn.microsoft.com. "
                    "If it mentions a path or permission, re-check the mapping table."),
            "code": nums[0] if nums else None, "raw": raw}
