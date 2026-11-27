# mssql-xplat — Move SQL Server backups between Windows and Linux

A small Python tool with a **browser interface** that:

1. **Looks inside** a `.bak` file and checks **version compatibility** (backward compatibility) *before* touching anything.
2. **Converts the file paths** for the target operating system (Windows `C:\...` ⇄ Linux `/var/opt/mssql/...`) using `RESTORE ... WITH MOVE`.
3. **Restores** the database and tells you, in plain words, **what is happening and why**.
4. **Creates a portable backup** on either OS (Ubuntu or Windows) that you can restore on the other one.

> **Honest status.** The logic (path rewriting, version rules, T-SQL generation, error explanations) is covered by 20 automated tests that run with a *simulated* server. I could not run it against a real SQL Server instance while writing it. So: **first use "Analyze" / `inspect` (read-only)**, and test on a copy before production. Section 12 lists known limits.

---

## 1. The 7 facts that explain everything

Read these once; every message the tool prints is one of these facts in action.

| # | Fact | Consequence |
|---|------|-------------|
| 1 | The `.bak` **file format is identical** on Windows and Linux. | You never "convert" the file. Do **not** edit/zip/rename its contents. |
| 2 | A backup **remembers the full path of every database file** from the source machine (e.g. `C:\Program Files\...\DATA\Sales.mdf`). | On a different OS that path is impossible. This is the real reason cross-OS restores "fail". |
| 3 | `RESTORE ... WITH MOVE 'logical name' TO 'new path'` overrides those paths. | The tool builds one `MOVE` per file, in the correct style for the target OS. Microsoft says the `WITH MOVE` clause is required when restoring a Windows backup on Linux. |
| 4 | **Versions only go forward.** A backup from SQL Server *N* restores on *N* or **newer**, never older. | The tool blocks "newer → older" before you waste time. This is the same for Windows→Linux, Linux→Windows and same-OS. |
| 5 | **The SQL Server service reads/writes the files — not Python, not you.** | Every path you type must exist **on the SQL Server machine**, and the service account (`mssql` on Linux, `NT Service\MSSQLSERVER` on Windows) needs permission. |
| 6 | SQL Server **never creates folders**. | The tool checks the target folders exist and tells you the `mkdir`/`chown` command if not. |
| 7 | A backup holds **one database only** — not logins, jobs, linked servers, certificates. | After the restore, "orphaned users" are normal. The tool lists them and tells you how to fix them. |

---

## 2. Backward-compatibility research (what the tool enforces)

### 2.1 Version rules

| Source of backup → Target | Allowed? | Notes |
|---|---|---|
| Same major version | ✅ | If the target's cumulative update is older than the backup's, a **warning** is shown (usually fine). |
| Older → newer (e.g. 2016 → 2022) | ✅ | The database is **upgraded during restore and cannot go back**. Compatibility level is kept as-is. |
| **Newer → older** (e.g. 2022 → 2019) | ❌ **Blocked** | Not supported by SQL Server in any direction. See §9. |
| SQL Server 2005 (compat 90) → modern | ✅ | Level 90 is automatically raised to 100. |
| SQL Server 2000 → modern | ❌ **Blocked** | Restore it on an intermediate 2005–2014 server, back up again, then use this tool. |

Microsoft's upgrade documentation for SQL Server 2025 states that a backup from SQL Server 2008 or later can be restored without changing its compatibility level (level 100+), and that level-90 backups are bumped to 100. It also states cross-platform *upgrade of an instance* is not supported — which is why we move **databases** (backup/restore), not instances.

**Version numbers used by the tool** (`mssql_xplat/versions.py` — the only place to edit when a new version ships):

| Major | Product | Native compatibility level |
|---|---|---|
| 9 | SQL Server 2005 | 90 |
| 10 | 2008 / 2008 R2 | 100 |
| 11 | 2012 | 110 |
| 12 | 2014 | 120 |
| 13 | 2016 | 130 |
| 14 | 2017 *(first version on Linux)* | 140 |
| 15 | 2019 | 150 |
| 16 | 2022 | 160 |
| 17 | 2025 | 170 |

How the tool learns the backup's version: `RESTORE HEADERONLY` returns `SoftwareVersionMajor/Minor/Build` — the version of the server that **made** the backup. It compares that integer with the target's `SERVERPROPERTY('ProductVersion')`.

### 2.2 Windows ⇄ Linux feature differences that affect a restore

| Item in the backup | Windows target | Linux target | Tool behaviour |
|---|---|---|---|
| Data/log files | ✅ | ✅ (needs `MOVE`) | Auto path rewrite |
| **FILESTREAM / FileTable** | ✅ (enable FILESTREAM first) | ❌ not supported | Warning (file type `S` in `FILELISTONLY`) |
| **In-Memory OLTP** | ✅ | ✅ from 2016+ sources; a **SQL Server 2014** In-Memory database cannot be restored on Linux directly | Warning. Upgrade it on Windows first, then move |
| Full-text catalogs | ✅ | Needs `mssql-server-fts` package; fewer filters (e.g. Office document filters) | Warning |
| **TDE** (transparent data encryption) | Needs the certificate | Needs the certificate | Checks `master.sys.certificates`; blocks if missing (§10) |
| Encrypted backup file | Needs certificate/key | Same | Same check |
| Windows-account users (`DOMAIN\user`) | ✅ | ⚠ need Active Directory setup | Listed as orphaned users |
| Collation | ✅ | ✅ (Windows and SQL collations both work) | Warns if unknown |
| SQL Server **Express** | 10 GB per database limit | same | Warns when data files exceed 10 GB |
| TDE-**compressed** backups from SQL 2019 CU16+ | cannot be restored on older 2019 CUs | same | "newer update level" warning |
| Distros (Linux) | — | SQL Server 2025 does not support SLES — restore on a supported distro (Ubuntu/RHEL) | README note |

Also good to know: SQL Server 2022 on Linux supports TLS 1.2 only (2025 supports 1.3) — only matters for the network connection, not the backup.

**Case sensitivity myth.** Linux file *names* are case-sensitive (`Sales.bak` ≠ `sales.bak`), but **database collation** (`CI`/`CS`) is independent of the OS. A case-insensitive database stays case-insensitive on Linux.

### 2.3 Sources
- Supported version/edition upgrades & backup-restore rules: <https://learn.microsoft.com/en-us/sql/database-engine/install-windows/supported-version-and-edition-upgrades-2025>
- Windows → Linux restore tutorial (`WITH MOVE`): <https://learn.microsoft.com/en-us/sql/linux/sql-server-linux-migrate-restore-database>
- Known issues on Linux (2014 In-Memory OLTP, TDE-compressed backups, TLS): <https://learn.microsoft.com/en-us/sql/linux/sql-server-linux-known-issues>
- Feature support on Linux (FILESTREAM/FileTable not supported): <https://learn.microsoft.com/en-us/sql/linux/sql-server-linux-editions-and-components-2022>

Microsoft changes these pages; if something here disagrees with them, trust Microsoft and update `versions.py`.

---

## 3. Install

You need: **Python 3.9+**, the **Microsoft ODBC driver**, and `pyodbc`. Run the tool on **any machine that can reach the SQL Server over TCP** — ideally the SQL Server machine itself (then folder browsing and permissions are simplest).

### Ubuntu
```bash
sudo apt-get update && sudo apt-get install -y python3 python3-venv curl
curl -sSL -O https://packages.microsoft.com/config/ubuntu/$(lsb_release -rs)/packages-microsoft-prod.deb
sudo dpkg -i packages-microsoft-prod.deb && sudo apt-get update
sudo ACCEPT_EULA=Y apt-get install -y msodbcsql18 unixodbc-dev
cd mssql-xplat
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

### Windows (PowerShell)
1. Install **ODBC Driver 18 for SQL Server** (MSI from Microsoft).
2. ```powershell
   cd mssql-xplat
   py -m venv .venv ; .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```

**Alternative if `pyodbc`/driver won't install:** the tool's whole output is plain T-SQL. Use *Analyze* on any machine that works, or write the commands by hand (§8) and run them with SSMS, Azure Data Studio, or `sqlcmd`.

---

## 4. Quick start (browser interface)

```bash
python run.py gui            # prints  http://127.0.0.1:8765/?t=<random token>
```
Open that exact URL. Then:

1. **Connect** — server, login, password. (Tick *Trust server certificate* for your own server: ODBC Driver 18 encrypts by default and a new SQL Server has a self-signed certificate.)
2. **Browse / type** the `.bak` path. The folder list comes **from SQL Server's point of view**, so it works for remote servers too.
3. **Analyze** (changes nothing). You get: plain-language findings, the contents of the backup (version, type, size), the **path conversion table** (editable), and the exact T-SQL.
4. **Restore now**. Messages and a progress bar update live.

**Remote Linux server (no GUI there)?** Run the tool on the Ubuntu box and tunnel from your PC:
```bash
# on your PC
ssh -L 8765:127.0.0.1:8765 user@ubuntu-server
# on the server:  python run.py gui --no-browser     -> then open the printed URL on your PC
```
Do **not** use `--host 0.0.0.0` unless you understand it sends the SQL password over plain HTTP.

### Command line (same engine)
```bash
python run.py inspect --server localhost --user sa --backup /var/opt/mssql/data/Sales.bak     # read-only
python run.py restore --server localhost --user sa --backup /var/opt/mssql/data/Sales.bak --yes
python run.py backup  --server localhost --user sa --database Sales
# full + differential + logs, in order:
python run.py restore --backup /b/Sales_full.bak /b/Sales_diff.bak /b/Sales_log.trn
```
Password: `--password`, or env `MSSQL_PASSWORD`, or a hidden prompt.

---

## 5. Step-by-step recipes

### A. Ubuntu (Linux) backup → restore on Windows
1. **On Ubuntu:** run the tool → *Create a backup* → pick the database → **Create backup**.
   The file is named like `Sales_20261127_101500_sql16_linux.bak` (name carries the SQL version on purpose).
   It is owned by user `mssql`, so to copy it out:
   ```bash
   sudo cp /var/opt/mssql/data/Sales_*.bak ~/ && sudo chown $USER ~/Sales_*.bak
   sha256sum ~/Sales_*.bak
   scp ~/Sales_*.bak you@windows-pc:C:/Backups/       # or WinSCP / SMB share
   ```
2. **On Windows:** compare `Get-FileHash C:\Backups\Sales_*.bak -Algorithm SHA256` with the Linux value.
3. Run the tool on Windows → Connect to the Windows SQL Server → type `C:\Backups\Sales_....bak` → **Analyze**.
   *Why Analyze:* it confirms the Windows server is the **same or newer version** than the Linux one that made the backup.
4. Check the mapping table: `/var/opt/mssql/data/Sales.mdf` → `C:\Program Files\Microsoft SQL Server\MSSQL16.MSSQLSERVER\MSSQL\DATA\Sales.mdf`. → **Restore now**.

### B. Windows backup → restore on Ubuntu
1. **On Windows:** tool → *Create a backup* (or use your normal backup; any full `.bak` works).
2. Copy to Ubuntu:
   ```powershell
   scp C:\Backups\Sales.bak you@ubuntu:/tmp/
   ```
   ```bash
   sudo mkdir -p /var/opt/mssql/backups
   sudo mv /tmp/Sales.bak /var/opt/mssql/backups/
   sudo chown -R mssql:mssql /var/opt/mssql/backups     # the service user must own/read it
   ```
   *Why `chown`:* the **`mssql` user** opens the file. A file in your home directory usually causes error 3201 / OS error 5 or 13.
3. Run the tool on Ubuntu → Connect → type `/var/opt/mssql/backups/Sales.bak` → **Analyze** → **Restore now**.
   Behind the scenes: `C:\Program Files\...\Sales.mdf` becomes `/var/opt/mssql/data/Sales.mdf`.

### C. Restore under a different name (side-by-side copy)
Type a *Target database name*. Files whose names start with the old name are renamed too, so two databases never fight over one file.

### D. Overwrite an existing database
Tick **Replace existing database** (`WITH REPLACE`). If users are connected, also tick **Force disconnect** (`SINGLE_USER WITH ROLLBACK IMMEDIATE`, then back to `MULTI_USER`). The tool warns in red before it does this.

### E. Full + differential + log chain
List the files **in order**, first = full. Every step except the last uses `NORECOVERY` (database shows "Restoring…"), the last uses `RECOVERY` (database goes online). For files with many backup sets the tool takes: newest **full** (first file); newest **differential**, else **all log backups** (later files).

### F. Backup written as several stripe files
Enter all files and tick *"The files are stripes of ONE backup"*.

---

## 6. How the code works — small step by step

```
run.py ──► mssql_xplat/cli.py ──► gui  → web.py → page.py (the browser page)
                              └─► inspect / restore / backup → engine.py
engine.py uses: paths.py (path rewriting)  versions.py (version tables)  errors.py (error translation)
```

### 6.1 `versions.py` — what we know about versions
Plain dictionaries: major number → product name → native compatibility level, plus constants (oldest restorable = 2005, first Linux version = 2017, Express 10 GB). **Why separate:** when SQL Server 2028 appears you edit one line, nothing else.

### 6.2 `paths.py` — rewriting file locations (pure functions, no database)
| Function | What | Why |
|---|---|---|
| `detect_style(path)` | Is it `C:\...`/`\\server\share` (windows) or `/...` (posix)? | Catches "you typed a Windows path for a Linux server" early. |
| `basename_any(path)` | File name from either style | `os.path.basename` on Linux does **not** split on `\`, so we do it ourselves. |
| `sanitize_component(name, style)` | Replace characters illegal on the target (`: * ? " < > \|`, reserved names like `CON`, trailing dots) | A Linux file called `a:b.mdf` can't live on Windows. |
| `normalize_dir(dir, style)` | Correct separators, remove doubles / trailing slash | You may type `C:/Data/` — SQL Server wants `C:\Data`. |
| `join_dir`, `parent_dir` | Build / go up one level in the target style | Same reason: never use `os.path` for a foreign OS. |
| `plan_target_paths(...)` | For each file: pick data or log folder by file type, keep the file name, rename if the DB is renamed, make names unique (case-insensitively) | Produces the `MOVE` targets. |

### 6.3 `errors.py` — SQL error → explanation
Extracts the SQL Server error number from pyodbc's text (e.g. `(3201)`) and looks it up in a table of *title / why / what to do*. Also reads `Operating system error 5(...)` and adds a hint (access denied, folder missing, disk full…). Connection problems (TLS certificate, timeout, missing driver) have their own patterns. Unknown errors are shown raw with a generic hint — never swallowed.

### 6.4 `engine.py` — the logic, in the order it runs
1. **`connect(cfg)`** — picks the newest installed ODBC driver; `autocommit=True` (BACKUP/RESTORE cannot run inside a transaction); no query timeout (restores can take hours); passwords are brace-escaped for the ODBC string.
2. **`get_server_info()`** — version (`SERVERPROPERTY('ProductVersion')`), edition, **OS** (`sys.dm_os_host_info`; servers older than 2017 are always Windows), default data/log/backup folders. *Why:* the target decides which path style to produce.
3. **`file_exists()` / `list_dir()`** — `xp_fileexist` / `xp_dirtree` executed **by SQL Server**, so we test what the *service* can see — not what Python sees. (Undocumented but long-standing procedures; if your login can't run them the tool says "could not pre-check" and lets the real restore decide.)
4. **`read_headers()`** = `RESTORE HEADERONLY` → version, type (full/diff/log), database name, compression, checksums, encryption.
5. **`read_filelist()`** = `RESTORE FILELISTONLY` → logical names, **original paths**, file types, sizes, TDE thumbprint.
6. **`build_plan()`** — the brain, in this order, each step adding *ok/info/warn/block* messages:
   1. target is a normal SQL Server (not Azure SQL DB / Managed Instance);
   2. each path matches the target OS; each file visible to SQL Server;
   3. read the backup(s); choose the backup set(s); first must be FULL;
   4. **version gate** (newer→older blocked; <2005 blocked; upgrade/same-version info);
   5. compatibility level notes;
   6. feature checks (FILESTREAM, full-text, TDE cert, encrypted backup, Express size, collation);
   7. target database exists? (needs *Replace*);
   8. folders exist? **path mapping** (your edits win);
   9. generate T-SQL with `MOVE`, `CHECKSUM` (only if the backup has checksums — otherwise SQL Server errors), `NORECOVERY`/`RECOVERY`, `REPLACE`, `STATS`.
   `can_run` is `False` if anything is *block*. Nothing is executed during analysis.
7. **`execute_restore()`** — runs the steps in order on one connection; a **second connection** polls `sys.dm_exec_requests.percent_complete` for the progress bar; on failure explains the error and tells you if the database is left in *Restoring*; on success runs `post_restore_report()`.
8. **`post_restore_report()`** — state/compat/collation, then **orphaned users** (database users with no matching server login).
9. **`execute_backup()`** — refuses to overwrite files, checks the folder, `BACKUP DATABASE ... COPY_ONLY, CHECKSUM, COMPRESSION` (retries without compression on editions that can't), `RESTORE VERIFYONLY`, prints size and the version the file needs.
10. **Quoting helpers:** `qlit()` / `qname()` double quotes/brackets so odd names (`O'Brien`, `My]DB`) can't break or inject SQL.

### 6.5 `web.py` + `page.py` — the interface
- Standard-library HTTP server (no Flask). Endpoints: `/api/connect`, `/api/ls`, `/api/analyze`, `/api/restore`, `/api/backup`, `/api/job`.
- Restore/backup run in a **background thread**; the page polls `/api/job` every second and appends messages (so a 3-hour restore doesn't hit a browser timeout).
- Security: loopback only, random token, Host-header check, strict CSP, and the page inserts server text with `textContent` — a database called `<script>…` inside a hostile backup cannot execute in your browser.

### 6.6 Why a *file path box* and not "upload"
A backup can be hundreds of GB; browsers are poor at that, and the file would still have to land where the **SQL Server service** can read it. So you point to the file where it already is (or copy it with `scp`/SMB as in §5) and the tool browses folders *through SQL Server*.

---

## 7. What every message means

| Level | Meaning |
|---|---|
| **OK** (green) | Check passed. |
| **INFO** (blue) | Something to know, no action needed. |
| **WARNING** (orange) | Restore may work, but read it (e.g., FILESTREAM on Linux, database will be overwritten). |
| **BLOCKED / ERROR** (red) | Restore won't start (analysis) or failed (run). The *Why* and *What to do* lines tell you the fix. Nothing was changed on analysis-time blocks. |
| **STEP** (purple) | A step being executed, with its reason. |

Common ones:

| Message | Cause → Fix |
|---|---|
| *Backup is from SQL Server 2022 but the target is 2019* | Newer→older. Use a ≥2022 server, or §9. |
| *'C:\...' is written for the wrong operating system* | You typed a Windows path for a Linux server (or reverse). Copy the file to the server and use its local path. |
| *SQL Server cannot see '…'* | Missing file, wrong case on Linux, or no permission. Linux: `chown mssql:mssql` + `chmod o+x` on parent folders. |
| *Target folder … does not exist* | `sudo mkdir -p DIR && sudo chown mssql:mssql DIR` (Linux) / create it (Windows). |
| *A database named X already exists* | Pick another name or tick *Replace*. |
| *Database is TDE-encrypted — certificate NOT found* | §10. |
| *N database users have no matching login* | §11. |

---

## 8. If the tool can't be used — do it by hand (T-SQL)

The *Analyze* output is exactly this, so you can copy it. Manual version:

```sql
-- 1) What version/type is this backup?
RESTORE HEADERONLY FROM DISK = N'/var/opt/mssql/backups/Sales.bak';
-- look at: SoftwareVersionMajor (16 = 2022), BackupType (1 = full), CompatibilityLevel

-- 2) What files does it contain and where did they live?
RESTORE FILELISTONLY FROM DISK = N'/var/opt/mssql/backups/Sales.bak';
-- look at: LogicalName, PhysicalName (the OLD Windows path)

-- 3) Restore with new locations (one MOVE per file)
RESTORE DATABASE [Sales]
FROM DISK = N'/var/opt/mssql/backups/Sales.bak'
WITH MOVE N'Sales'     TO N'/var/opt/mssql/data/Sales.mdf',
     MOVE N'Sales_log' TO N'/var/opt/mssql/data/Sales_log.ldf',
     CHECKSUM, RECOVERY, STATS = 5;     -- add REPLACE only if you mean to overwrite
```
Run with `sqlcmd` on Ubuntu (tools 18): `/opt/mssql-tools18/bin/sqlcmd -S localhost -U sa -C -Q "…"` (`-C` trusts the certificate).
Windows → Linux in reverse is the same; the `TO` paths are `C:\...`.

**Version is a problem? Use a container as a stepping stone** (works on any Docker host):
```bash
docker run -e ACCEPT_EULA=Y -e MSSQL_SA_PASSWORD='Str0ng!Passw0rd' -p 1433:1433 \
  -v /path/with/backups:/backups -d mcr.microsoft.com/mssql/server:2022-latest
```
Useful to upgrade an old database (e.g. 2008 → 2022) when you don't want to install a new server.

**Other alternatives to backup/restore:** detach/attach `.mdf/.ldf` (same version rules, needs the instance stopped/offline DB); Always On availability group across Windows/Linux (Microsoft documents it as a migration path); `bcp`/Import-Export for data only.

---

## 9. If the target is older than the backup (downgrade)

SQL Server cannot do this. Compatibility level ≠ downgrade (it changes behaviour, not the file format). Options:
1. **Install a newer SQL Server** (free Developer edition, or Docker) — usually easiest.
2. **Script it:** SSMS → right-click DB → *Tasks → Generate Scripts* → *Advanced*: **Script for the database engine type / server version = target**, **Types of data to script = Schema and data**. Run the script on the older server. Slow for big data; some features (newer data types, JSON, etc.) can't be scripted for old versions.
3. **bcp** (or Import/Export wizard) for tables + scripted schema.
4. **BACPAC/DACPAC (SqlPackage):** works only if the database uses features the older server understands; try `SqlPackage /Action:Export` then `Import`.

---

## 10. Encrypted backups (TDE)

A TDE database restores only where the **certificate** (with its private key) already exists in `master`. Do this **before** restoring:

*Source:*
```sql
USE master;
BACKUP CERTIFICATE MyTdeCert TO FILE = N'/tmp/MyTdeCert.cer'
WITH PRIVATE KEY (FILE = N'/tmp/MyTdeCert.pvk', ENCRYPTION BY PASSWORD = N'Str0ng!Pass1');
```
*Target (copy both files there; on Linux they must be readable by `mssql`):*
```sql
USE master;
IF NOT EXISTS (SELECT 1 FROM sys.symmetric_keys WHERE name = '##MS_DatabaseMasterKey##')
    CREATE MASTER KEY ENCRYPTION BY PASSWORD = N'Another!Pass2';
CREATE CERTIFICATE MyTdeCert FROM FILE = N'/var/opt/mssql/data/MyTdeCert.cer'
WITH PRIVATE KEY (FILE = N'/var/opt/mssql/data/MyTdeCert.pvk', DECRYPTION BY PASSWORD = N'Str0ng!Pass1');
```
Keep the certificate backup safe — **without it the data is unrecoverable.**

---

## 11. After the restore (checklist)

The tool prints these reminders; here is the detail.

1. **Orphaned users.** Fix per user: create the login with the *same SID* as on the source:
   ```sql
   -- source:  SELECT name, sid FROM sys.server_principals WHERE name = 'appuser';
   CREATE LOGIN appuser WITH PASSWORD = N'…', SID = 0x<hex from source>;   -- target
   ```
   or, if the login exists with a different SID: `ALTER USER appuser WITH LOGIN = appuser;`.
   Windows-account users (`DOMAIN\x`) won't authenticate on Linux without Active Directory integration — use SQL logins or set up AD.
2. **Compatibility level.** Kept as in the source. After testing: `ALTER DATABASE [Sales] SET COMPATIBILITY_LEVEL = 160;` (use your version's number). Raising it can change query plans.
3. **Statistics / integrity.** `EXEC sp_updatestats;` and `DBCC CHECKDB` (the tool has a checkbox).
4. **Not in the backup:** SQL Agent jobs, linked servers, server logins, credentials, `sp_configure` settings, Database Mail. Script them from the source. Jobs/linked servers/SSIS that use `C:\` paths or `xp_cmdshell` must be rewritten for Linux. CLR assemblies and Windows-only features may need changes.
5. **Linux full-text:** install `mssql-server-fts`.
6. **Keep the original `.bak`** — an upgrade restore can't be undone.

---

## 12. Troubleshooting & known limits

| Symptom | Fix |
|---|---|
| `Can't open lib 'ODBC Driver 18…'` / *No ODBC driver* | Install `msodbcsql18` (§3). |
| *Login timeout expired* | Wrong host/port, service stopped, firewall (TCP 1433). Linux: `systemctl status mssql-server`. |
| *certificate verify failed* | Tick **Trust server certificate**. |
| Error 3201 + OS error 5/13 | Permissions: `sudo chown mssql:mssql <file>`; Windows: service account needs Read. |
| Error 3169 | Backup newer than server (§9). |
| Error 33111 | TDE certificate missing (§10). |
| Folder list empty | The login can't run `xp_dirtree`, or the service account can't list it. Type the path manually. |
| Pre-check says "could not pre-check" | `xp_fileexist` not permitted; harmless. |
| Restore killed midway | DB stays *Restoring*: re-run, or `DROP DATABASE [x];` |

**Known limits (honest list)**
- Not exercised against a live SQL Server by the author; logic is unit-tested with a simulated server (`python -m unittest discover -s tests -v`). Use **Analyze** first.
- Windows Integrated Authentication only works when the *tool* runs on Windows; from Linux use SQL logins (Kerberos not configured by the tool).
- Disk free-space is **not** pre-checked (SQL Server reports error 112 / 5149 if full): ensure free space ≥ the sum of file sizes shown in the file list.
- Partial/file-group backups, tail-log backups, `STOPAT` point-in-time, and snapshot (VSS) backups are not handled automatically; use the generated T-SQL as a starting point.
- Azure SQL Database / Managed Instance targets are blocked (they don't restore from disk).
- `xp_fileexist`/`xp_dirtree` are undocumented procedures; Microsoft could change them (the tool degrades gracefully).
- SQL Server feature support changes; re-check §2 against Microsoft's pages.

## 13. Security notes
- Passwords exist only in your browser tab and are sent to the local tool per request; never written to disk or logs.
- Use a dedicated SQL login (or sysadmin only while doing the migration).
- Backups contain all your data: transport them encrypted (`scp`), delete temporary copies, set restrictive permissions.

## 14. Files
```
run.py                  launcher
requirements.txt        pyodbc
mssql_xplat/
  versions.py           version tables (edit here for new SQL versions)
  paths.py              Windows<->Linux path rewriting (pure functions)
  errors.py             SQL error number -> explanation
  engine.py             analysis, plan, restore, backup
  web.py / page.py      browser interface
  cli.py                command line
tests/test_core.py      20 tests, no SQL Server needed
```
