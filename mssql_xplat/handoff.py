"""
handoff.py - build the "ready to restore" files for the person who will restore the backup on ANOTHER platform.
Pure functions: text in, text out (easy to test, no database, no disk).

WHY A SCRIPT AND NOT "EDIT THE PATHS INSIDE THE .BAK"?
  The old file paths are part of the backup's internal metadata, which is checksummed.  Editing them would corrupt
  the backup.  The supported way to change them is RESTORE ... WITH MOVE.  So instead of touching the .bak we ship a
  small .sql file that does the MOVE *for the chosen platform*, using the default data/log folders of whatever server
  it runs on.  The restorer opens it in SSMS (or Azure Data Studio), checks 3 lines at the top, and presses Execute.

The script is written so it works on ANY target server of the chosen platform - it asks the server for its own
default folders (SERVERPROPERTY) instead of hard-coding any path except the backup file itself.
"""
import json
import time

from . import paths, versions

DEFAULT_TARGET_FOLDER = {"windows": "C:\\SQLBackups", "linux": "/var/opt/mssql/backups"}


def _q(s):
    """Escape a single quote for a T-SQL string literal."""
    return str(s).replace("'", "''")


def normalize_target_folder(folder, platform):
    style = "windows" if platform == "windows" else "posix"
    return paths.normalize_dir(folder or DEFAULT_TARGET_FOLDER[platform], style)


def target_backup_path(folder, file_name, platform):
    style = "windows" if platform == "windows" else "posix"
    return paths.join_dir(normalize_target_folder(folder, platform), file_name, style)


def restore_script(info, backup_file_on_target, platform):
    """T-SQL that restores `info['database']` from `backup_file_on_target` on a server of `platform`."""
    db, major = info["database"], info["major"]
    product = _q(info["product"])
    L = []
    a = L.append
    a(f"-- Restore script for database [{db}]  (made by mssql-xplat on {time.strftime('%Y-%m-%d %H:%M')})")
    a(f"-- Backup made by {info['product']} ({info['major']}.{info['minor']}.{info['build']}) on {info.get('source_os', '?')}.")
    a(f"-- Restores on {info['product']} or NEWER, on {'Windows' if platform == 'windows' else 'Linux'}. It cannot be restored on an older SQL Server.")
    a("-- HOW: open this file in SSMS / Azure Data Studio, connect to the server you want to restore INTO, check the 3 lines")
    a("--      below, press Execute (F5). The script finds that server's own data/log folders, so no other path needs editing.")
    if info.get("tde"):
        a("-- NOTE: this database is TDE-encrypted. The matching certificate must already exist in master on the target server.")
    a("SET NOCOUNT ON;")
    a("")
    a("-- ===== EDIT ONLY THESE 3 LINES =====")
    a(f"DECLARE @BackupFile nvarchar(4000) = N'{_q(backup_file_on_target)}';   -- path ON THE SQL SERVER MACHINE")
    a(f"DECLARE @NewDbName  sysname        = N'{_q(db)}';   -- restore under another name if you like")
    a("DECLARE @Replace    bit            = 0;   -- 1 = overwrite an existing database with this name")
    a("-- ===================================")
    a("")
    a("-- 1) Is this server new enough? (backups restore on the same or a newer version only)")
    a("DECLARE @major int = CAST(PARSENAME(CAST(SERVERPROPERTY('ProductVersion') AS nvarchar(20)), 4) AS int);")
    a(f"IF @major < {major}")
    a("BEGIN")
    a(f"    RAISERROR(N'This backup was made by {product}. This server is older, so it cannot restore it. Use SQL Server version {major} or newer.', 16, 1);")
    a("    RETURN;")
    a("END")
    a("")
    a("-- 2) Does the database already exist?")
    a("IF DB_ID(@NewDbName) IS NOT NULL AND @Replace = 0")
    a("BEGIN")
    a("    RAISERROR(N'A database with this name already exists. Set @Replace = 1 to overwrite it, or change @NewDbName.', 16, 1);")
    a("    RETURN;")
    a("END")
    a("")
    a("-- 3) Can SQL Server see the backup file? (the SQL Server SERVICE must be allowed to read it)")
    a("DECLARE @seen int = 1;")
    a("BEGIN TRY")
    a("    CREATE TABLE #fe (f int, d int, p int);")
    a("    INSERT #fe EXEC master.dbo.xp_fileexist @BackupFile;")
    a("    SELECT @seen = COUNT(*) FROM #fe WHERE f = 1;")
    a("END TRY")
    a("BEGIN CATCH")
    a("    SET @seen = 1;  -- could not pre-check; RESTORE will report any problem itself")
    a("END CATCH")
    a("IF @seen = 0")
    a("BEGIN")
    a("    RAISERROR(N'SQL Server cannot see the backup file. Check @BackupFile and that the SQL Server service account can read that folder.', 16, 1);")
    a("    RETURN;")
    a("END")
    a("")
    a("-- 4) Find THIS server's default folders (this is the Windows <-> Linux path conversion)")
    a("DECLARE @DataDir nvarchar(512) = CAST(SERVERPROPERTY('InstanceDefaultDataPath') AS nvarchar(512));")
    a("DECLARE @LogDir  nvarchar(512) = CAST(SERVERPROPERTY('InstanceDefaultLogPath')  AS nvarchar(512));")
    a("IF @DataDir IS NULL OR @LogDir IS NULL")
    a("BEGIN")
    a("    DECLARE @m nvarchar(512), @s nchar(1);")
    a("    SELECT @m = physical_name FROM sys.master_files WHERE database_id = 1 AND file_id = 1;")
    a(r"    SET @s = CASE WHEN @m LIKE N'%/%' THEN N'/' ELSE N'\' END;")
    a("    SET @DataDir = ISNULL(@DataDir, LEFT(@m, LEN(@m) - CHARINDEX(@s, REVERSE(@m)) + 1));")
    a("    SET @LogDir  = ISNULL(@LogDir, @DataDir);")
    a("END")
    a(r"IF RIGHT(@DataDir, 1) NOT IN (N'/', N'\') SET @DataDir += CASE WHEN @DataDir LIKE N'%/%' THEN N'/' ELSE N'\' END;")
    a(r"IF RIGHT(@LogDir, 1)  NOT IN (N'/', N'\') SET @LogDir  += CASE WHEN @LogDir  LIKE N'%/%' THEN N'/' ELSE N'\' END;")
    a("")
    a("-- 5) One MOVE per database file, using those folders")
    a("DECLARE @move nvarchar(max) = N'';")
    for f in info["files"]:
        stem, ext = paths.split_ext(f["basename"])
        folder = "@LogDir" if f["type"] == "L" else "@DataDir"
        dbq, stemq, extq, lg = _q(db), _q(stem), _q(ext), _q(_q(f["logical"]))
        stem_expr = (f"CASE WHEN @NewDbName <> N'{dbq}' AND LEFT(N'{stemq}', {len(db)}) = N'{dbq}' "
                     f"THEN @NewDbName + SUBSTRING(N'{stemq}', {len(db) + 1}, 400) ELSE N'{stemq}' END")
        a(f"SET @move += N'MOVE N''{lg}'' TO N''' + REPLACE({folder} + ({stem_expr}) + N'{extq}', N'''', N'''''') + N''', ';")
    a("")
    a("-- 6) Restore")
    a("DECLARE @sql nvarchar(max) = N'RESTORE DATABASE ' + QUOTENAME(@NewDbName)")
    a("    + N' FROM DISK = N''' + REPLACE(@BackupFile, N'''', N'''''') + N''' WITH FILE = " + str(info.get("position", 1)) + ", ' + @move")
    a("    + CASE WHEN @Replace = 1 THEN N'REPLACE, ' ELSE N'' END")
    a("    + N'" + ("CHECKSUM, " if info.get("checksums") else "") + "RECOVERY, STATS = 10';")
    a("PRINT @sql;   -- shows exactly what is being run")
    a("EXEC sys.sp_executesql @sql;")
    a("PRINT N'Restore finished. Next: check users (orphaned users need a matching login) and the compatibility level.';")
    return "\n".join(L) + "\n"


def instructions(info, backup_file_on_target, platform, service_account=None):
    win = platform == "windows"
    folder = paths.parent_dir(backup_file_on_target, "windows" if win else "posix")
    L = [f"HOW TO RESTORE '{info['database']}' ON {'WINDOWS' if win else 'LINUX'}", "=" * 50, "",
         f"This backup was made by {info['product']} ({info['major']}.{info['minor']}.{info['build']}).",
         f"It restores on {info['product']} or NEWER only (SQL Server never restores on an older version).",
         "You do NOT need to convert the file. The restore script adjusts the file locations for your server.", "",
         "STEP 1 - Put the files on the SQL Server machine",
         f"  Copy the .bak file to:  {folder}", ""]
    if win:
        acct = service_account or "NT SERVICE\\MSSQLSERVER"
        L += ["STEP 2 - Let the SQL Server service read it (one time, as Administrator)",
              f'  icacls "{folder}" /grant "{acct}:(OI)(CI)R"',
              "  (If the file is on a Desktop or Downloads folder SQL Server cannot read it - that is the most common 'Operating system error 5'.)", ""]
    else:
        L += ["STEP 2 - Let the SQL Server service (user 'mssql') read it",
              f"  sudo mkdir -p {folder}",
              f"  sudo chown -R mssql:mssql {folder}", ""]
    L += ["STEP 3 - Restore (choose ONE way)", "",
          "  Way A - script (recommended, 1 minute):",
          "    Open the .sql file in SSMS or Azure Data Studio, connect, check the 3 lines at the top, press Execute (F5).", "",
          "  Way B - SSMS clicks:",
          "    Right-click 'Databases' > Restore Database... > Device > [...] > Add the .bak > OK.",
          "    On the 'Files' page look at the 'Restore As' paths. If they look like the OTHER operating system",
          "    (e.g. /var/opt/mssql/... on Windows, or C:\\... on Linux), tick 'Relocate all files to folder' (if shown) or",
          "    type this server's data/log folders. Then OK.", "",
          "  Way C - the mssql-xplat tool: python run.py gui > Restore > Analyze > Restore now.", "",
          "AFTER THE RESTORE",
          "  - Users: logins are not inside a backup; users may be 'orphaned' (see README: Orphaned users).",
          "  - Compatibility level is kept from the source; raise it after testing.",
          "  - Keep the original .bak until everything is verified."]
    if info.get("tde") or info.get("encrypted_backup"):
        L += ["", "ENCRYPTED: this backup needs its certificate in 'master' on the target server BEFORE restoring (README: Encrypted backups)."]
    if any(f["type"] == "S" for f in info["files"]):
        L += ["", "NOTE: contains FILESTREAM/In-Memory containers. FILESTREAM is not supported on SQL Server for Linux."]
    return "\n".join(L) + "\n"


def manifest(info, backup_name, platform, sha256=None):
    return json.dumps({
        "database": info["database"], "backup_file": backup_name, "sha256": sha256,
        "made_by": f"{info['product']} {info['major']}.{info['minor']}.{info['build']}",
        "minimum_target_major_version": info["major"], "source_os": info.get("source_os"),
        "prepared_for": platform, "compatibility_level": info.get("compat"), "collation": info.get("collation"),
        "tde": bool(info.get("tde")), "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "files": [{"logical": f["logical"], "type": f["type"]} for f in info["files"]],
    }, indent=2)


def info_from_sql(first_header, filelist):
    """Build the `info` dict from RESTORE HEADERONLY (first set) and RESTORE FILELISTONLY rows."""
    files = [{"logical": f["LogicalName"], "type": (f.get("Type") or "D").upper(), "basename": paths.basename_any(f["PhysicalName"])}
             for f in filelist if f.get("IsPresent") in (None, 1, True)]
    src_style = paths.detect_style(filelist[0]["PhysicalName"]) if filelist else "posix"
    major, minor = first_header.get("SoftwareVersionMajor") or 0, first_header.get("SoftwareVersionMinor") or 0
    return {
        "database": first_header.get("DatabaseName"), "product": versions.product_name(major, minor), "major": major, "minor": minor,
        "build": first_header.get("SoftwareVersionBuild") or 0, "compat": first_header.get("CompatibilityLevel"),
        "collation": first_header.get("Collation"), "checksums": bool(first_header.get("HasBackupChecksums")),
        "position": first_header.get("Position") or 1, "files": files,
        "tde": any(f.get("TDEThumbprint") for f in filelist), "encrypted_backup": bool(first_header.get("EncryptorThumbprint")),
        "source_os": "Windows" if src_style == "windows" else "Linux",
    }
