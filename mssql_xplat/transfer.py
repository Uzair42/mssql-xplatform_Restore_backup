"""
transfer.py - move or copy files between YOUR folders (Desktop, Downloads...) and the SQL SERVER folders,
solving the permission problems for you.

THE PROBLEM
  The SQL Server service opens .bak files, not you.
    Linux  : the service user is 'mssql'. It cannot read /home/you/Desktop, and you cannot write /var/opt/mssql/*.
    Windows: the service account (e.g. NT SERVICE\\MSSQLSERVER) cannot read C:\\Users\\you\\Desktop, and Program Files
             is write-protected for normal users.

THE SOLUTION (tried in this order, the first that works wins)
  1. Plain copy            - if the permissions already allow it (e.g. after the one-time setup), no rights needed.
  2. Linux  : sudo          - `install -o OWNER -g GROUP -m MODE src dst` copies AND sets owner/permissions in one step.
     Windows: UAC prompt    - an elevated PowerShell copies the file and grants the SQL Server service account Read (icacls).
  3. If neither is possible you get the exact commands to run by hand.

SAFETY
  * Copy first, verify (size, optionally SHA-256), only then delete the original (when you chose "Move").
  * The sudo password is used once, passed to sudo on stdin, and never stored or logged.
  * Existing files are never overwritten silently.
These functions only work on the computer that RUNS this tool, so SQL Server must be on that same computer
(for a remote server use scp/SMB, see README).
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time

from . import handoff, paths
from .engine import (EngineError, choose_sets, connect, file_exists, fmt_seconds, get_server_info, get_service_account,
                     query, read_filelist, read_headers)

IS_WINDOWS = os.name == "nt"
SHARED_FOLDER = {"posix": "/var/opt/mssql/backups", "windows": "C:\\SQLBackups"}
CHUNK = 8 * 1024 * 1024


class TransferError(EngineError):
    def __init__(self, title, why="", fix="", code=None):
        super().__init__(title, why, fix)
        self.code = code


def local_style():
    return "windows" if IS_WINDOWS else "posix"


# ----------------------------------------------------------------------------- who/where
def is_local_server(host):
    """True when the SQL Server host name means 'this computer'."""
    h = (host or "").strip().lower()
    if h in ("", ".", "(local)", "localhost", "127.0.0.1", "::1"):
        return True
    h = h.split("\\")[0].split(",")[0]
    try:
        mine = {socket.gethostname().lower(), socket.getfqdn().lower()}
        if h in mine or h.split(".")[0] in {m.split(".")[0] for m in mine}:
            return True
        return socket.gethostbyname(h) in set(socket.gethostbyname_ex(socket.gethostname())[2]) | {"127.0.0.1"}
    except OSError:
        return False


def desktop_of(home):
    """Real Desktop folder of a home directory (honours XDG on Linux and OneDrive on Windows)."""
    if not IS_WINDOWS:
        try:
            with open(os.path.join(home, ".config", "user-dirs.dirs"), encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("XDG_DESKTOP_DIR"):
                        val = line.split("=", 1)[1].strip().strip('"').replace("$HOME", home)
                        if os.path.isdir(val):
                            return val
        except OSError:
            pass
    cands = [os.path.join(home, "OneDrive", "Desktop"), os.path.join(home, "Desktop")] if IS_WINDOWS else [os.path.join(home, "Desktop")]
    return next((c for c in cands if os.path.isdir(c)), home)


def list_targets():
    """Desktop folders of the users on this computer (so you can put a file on someone else's Desktop)."""
    me, out = getpass.getuser(), []
    if IS_WINDOWS:
        base = os.path.join(os.environ.get("SystemDrive", "C:") + os.sep, "Users")
        try:
            names = sorted(os.listdir(base))
        except OSError:
            names = []
        for n in names:
            home = os.path.join(base, n)
            if n.lower() in {"default", "default user", "all users", "desktop.ini"} or not os.path.isdir(home):
                continue
            out.append({"user": n, "home": home, "desktop": desktop_of(home), "me": n.lower() == me.lower()})
    else:
        import pwd
        for p in pwd.getpwall():
            if 1000 <= p.pw_uid < 60000 and os.path.isdir(p.pw_dir) and not p.pw_shell.endswith(("nologin", "false")):
                out.append({"user": p.pw_name, "home": p.pw_dir, "desktop": desktop_of(p.pw_dir), "me": p.pw_name == me})
        if not any(o["me"] for o in out):
            home = os.path.expanduser("~")
            out.append({"user": me, "home": home, "desktop": desktop_of(home), "me": True})
    out.sort(key=lambda x: (not x["me"], x["user"].lower()))
    return out


def list_local(path):
    """Folder listing of THIS computer as the tool's own user (for picking a source/destination)."""
    if not path:
        path = next((t["desktop"] for t in list_targets() if t["me"]), os.path.expanduser("~"))
    path = paths.normalize_dir(path, local_style())
    try:
        items = [{"name": e.name, "is_file": e.is_file()} for e in os.scandir(path)]
    except PermissionError:
        raise TransferError(f"You are not allowed to list '{path}'",
                            "That is normal for the SQL Server folder: only the SQL Server user can see inside it.",
                            "You can still type a path there; the tool uses administrator rights when it copies.")
    except OSError as e:
        raise TransferError(f"Cannot open '{path}'", str(e), "Check the path.")
    items.sort(key=lambda x: (x["is_file"], x["name"].lower()))
    return {"path": path, "parent": paths.parent_dir(path, local_style()), "items": items, "sep": "\\" if IS_WINDOWS else "/"}


# ----------------------------------------------------------------------------- Linux privilege helper
def sudo_state():
    """'root' | 'ok' (passwordless/cached sudo) | 'needs_password' | 'unavailable' | 'n/a' (Windows)."""
    if IS_WINDOWS:
        return "n/a"
    if os.geteuid() == 0:
        return "root"
    if not shutil.which("sudo"):
        return "unavailable"
    return "ok" if subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0 else "needs_password"


SETUP_HELP = ("ONE-TIME FIX (then no password is ever needed): press 'One-time permission setup', or run:\n"
              "  sudo mkdir -p /var/opt/mssql/backups && sudo chown mssql:mssql /var/opt/mssql/backups && sudo chmod 2770 /var/opt/mssql/backups\n"
              "  sudo usermod -aG mssql $USER      (then log out and in again)")


def _priv(args, password=None):
    """Run a command as root. Raises TransferError(code='need_sudo') when rights are missing."""
    if os.geteuid() == 0:
        cmd, stdin = list(args), None
    elif password:
        cmd, stdin = ["sudo", "-S", "-p", "", *args], password + "\n"
    elif shutil.which("sudo"):
        cmd, stdin = ["sudo", "-n", *args], None
    else:
        raise TransferError("Administrator rights are needed but 'sudo' is not installed", "Linux needs root to touch the SQL Server folder.",
                            "Run the tool as root, or do the copy by hand with a root shell.\n" + SETUP_HELP, "need_sudo")
    r = subprocess.run(cmd, input=stdin, capture_output=True, text=True)
    if r.returncode != 0:
        err = (r.stderr or "").lower()
        if cmd[0] == "sudo" and ("password" in err or "sudo:" in err and "terminal" in err):
            raise TransferError("Administrator (sudo) password needed" if not password else "The sudo password was not accepted",
                                "Linux only lets an administrator write into the SQL Server folder (owned by user 'mssql').",
                                "Type your sudo password in the box and try again.\n" + SETUP_HELP, "need_sudo")
        raise TransferError(f"Command failed: {args[0]}", (r.stderr or r.stdout or "").strip()[:400], "Check the paths and free disk space.")
    return r


def _user_group(user):
    import grp
    import pwd
    try:
        p = pwd.getpwnam(user)
    except KeyError:
        raise TransferError(f"User '{user}' does not exist on this computer", "", "Pick a user from the list.")
    return p.pw_name, grp.getgrgid(p.pw_gid).gr_name


# ----------------------------------------------------------------------------- measuring / verifying
def _sizeof(path, password=None):
    try:
        return os.path.getsize(path)
    except OSError:
        if IS_WINDOWS:
            return None
        try:
            return int(_priv(["stat", "-c", "%s", path], password).stdout.strip())
        except Exception:
            return None


def _sha256(path, password=None):
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(CHUNK), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        if IS_WINDOWS:
            return None
        return _priv(["sha256sum", path], password).stdout.split()[0]


def _poll_size(dst, total, job, stop):
    while not stop.wait(1.0):
        try:
            if total:
                job.set_progress(round(min(os.path.getsize(dst) * 100 / total, 99.9), 1))
        except OSError:
            pass


def _plain_possible(src, dst_dir):
    ok_src = os.access(src, os.R_OK)
    d = dst_dir
    while d and not os.path.isdir(d):  # nearest existing parent must be writable so we can create the folder
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return ok_src and os.path.isdir(d) and os.access(d, os.W_OK | os.X_OK)


def _plain_copy(src, dst, job, size):
    done, last = 0, 0.0
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        for chunk in iter(lambda: fi.read(CHUNK), b""):
            fo.write(chunk)
            done += len(chunk)
            if size and time.time() - last > 0.5:
                job.set_progress(round(done * 100 / size, 1))
                last = time.time()


# ----------------------------------------------------------------------------- the core: one file
def transfer_file(src, dst_dir, job, *, owner=None, group=None, mode="640", move=False, verify="size",
                  password=None, elevate=True, service_account=None, overwrite=False):
    """Copy (or move) one file and fix its permissions. Returns the destination path."""
    src = os.path.abspath(src) if not IS_WINDOWS else src
    name = paths.basename_any(src)
    dst = paths.join_dir(paths.normalize_dir(dst_dir, local_style()), name, local_style())
    if os.path.normcase(os.path.abspath(src)) == os.path.normcase(os.path.abspath(dst)):
        raise TransferError("Source and destination are the same file", "", "Choose a different destination folder.")
    if os.path.exists(dst) and not overwrite:
        raise TransferError(f"'{dst}' already exists", "The tool never overwrites a file silently.", "Pick another folder or tick 'Overwrite'.")
    if not os.path.exists(src):
        # On Linux a file inside /var/opt/mssql looks "missing" to a normal user, so ask root before deciding.
        not_found = TransferError(f"Source file not found: {src}", "", "Check the path (Linux is case-sensitive).")
        if IS_WINDOWS:
            raise not_found
        try:
            _priv(["test", "-f", src], password)
        except TransferError as e:
            raise e if e.code == "need_sudo" else not_found
    size = _sizeof(src, password)
    job.log("info", f"{'Moving' if move else 'Copying'} {name} ({size / 1024 ** 2:.1f} MB)" if size else f"{'Moving' if move else 'Copying'} {name}",
            f"From {os.path.dirname(src)}  to  {dst_dir}")
    t0 = time.time()
    stop = threading.Event()
    threading.Thread(target=_poll_size, args=(dst, size, job, stop), daemon=True).start()
    try:
        (_transfer_windows if IS_WINDOWS else _transfer_linux)(src, dst, dst_dir, size, job, owner, group, mode, move,
                                                               password, elevate, service_account)
    finally:
        stop.set()
        job.set_progress(None)

    dsize = _sizeof(dst, password)
    if size is not None and dsize is not None and size != dsize:
        raise TransferError("The copy is incomplete", f"Source {size} bytes, copy {dsize} bytes.",
                            "Free some disk space and try again. The original file was NOT deleted.")
    if verify == "sha256":
        job.log("step", "Comparing SHA-256 of source and copy", "Proves the copy is bit-for-bit identical (slow on big files).")
        a, b = _sha256(src, password), _sha256(dst, password)
        if a and b and a != b:
            raise TransferError("The copy does not match the original (SHA-256 differs)", "", "Copy again. The original file was NOT deleted.")
    job.log("ok", f"Copied in {fmt_seconds(time.time() - t0)} and verified", dst)
    if move:
        _delete_source(src, password, elevate)
        job.log("ok", "Original removed (move complete)", src)
    return dst


def _delete_source(src, password, elevate):
    try:
        os.remove(src)
    except PermissionError:
        if IS_WINDOWS:
            _run_elevated_ps(f"Remove-Item -LiteralPath '{_psq(src)}' -Force", elevate)
        else:
            _priv(["rm", "-f", src], password)


def _transfer_linux(src, dst, dst_dir, size, job, owner, group, mode, move, password, elevate, service_account):
    me = getpass.getuser()
    owner = owner or me
    if group is None:
        group = _user_group(owner)[1]
    if _plain_possible(src, dst_dir):
        job.log("step", "You already have the needed permissions - copying without administrator rights")
        os.makedirs(dst_dir, exist_ok=True)
        _plain_copy(src, dst, job, size)
        try:
            os.chmod(dst, int(mode, 8))
            if owner != me:
                import pwd
                os.chown(dst, pwd.getpwnam(owner).pw_uid, -1)
        except (PermissionError, KeyError):
            pass
        return
    job.log("step", "Using administrator rights (sudo) for this copy",
            "Either the source is only readable by another user (e.g. 'mssql') or the destination folder is not writable by you. "
            "'install' copies the file and sets its owner and permissions in one step.")
    if not os.path.isdir(dst_dir):
        _priv(["install", "-d", "-o", owner, "-g", group, "-m", "750", dst_dir], password)
    _priv(["install", "-o", owner, "-g", group, "-m", mode, src, dst], password)


def _psq(s):
    return str(s).replace("'", "''")


def _run_elevated_ps(script, elevate=True):
    """Run PowerShell as Administrator (UAC prompt). Output is not captured - callers verify by checking files."""
    if not elevate:
        raise TransferError("Administrator rights are needed", "Windows protects this folder.",
                            "Tick 'Ask for administrator rights', or start the terminal with 'Run as administrator'.", "need_sudo")
    enc = base64.b64encode(script.encode("utf-16-le")).decode()
    ps = ("Start-Process powershell -Verb RunAs -Wait -WindowStyle Hidden "
          f"-ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-EncodedCommand','{enc}'")
    r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True)
    if r.returncode != 0:
        raise TransferError("Administrator permission was not granted", (r.stderr or "").strip()[:300],
                            "Click 'Yes' on the Windows prompt, or run this tool from an Administrator terminal.", "need_sudo")


def _icacls_grant(path, account, container, job=None):
    spec = f"{account}:(OI)(CI)(R)" if container else f"{account}:(R)"
    r = subprocess.run(["icacls", path, "/grant", spec], capture_output=True, text=True)
    if r.returncode != 0 and job:
        job.log("warn", f"Could not grant '{account}' Read on {path}", (r.stdout + r.stderr).strip()[:200],
                f'Run as Administrator:  icacls "{path}" /grant "{account}:(OI)(CI)R"')
    return r.returncode == 0


def _transfer_windows(src, dst, dst_dir, size, job, owner, group, mode, move, password, elevate, service_account):
    try:
        os.makedirs(dst_dir, exist_ok=True)
        _plain_copy(src, dst, job, size)
        job.log("step", "Copied without administrator rights")
    except PermissionError:
        job.log("step", "Windows needs administrator rights for this folder - a permission prompt will appear",
                "Program Files and other users' folders are protected. The elevated helper copies the file and then gives the SQL Server "
                "service account permission to read it.")
        acct = f"'{_psq(service_account)}'" if service_account else "$null"
        ps = (f"$ErrorActionPreference='Stop'; $s='{_psq(src)}'; $d='{_psq(dst)}'; $f=Split-Path $d -Parent; "
              "New-Item -ItemType Directory -Force -Path $f | Out-Null; Copy-Item -LiteralPath $s -Destination $d -Force; "
              f"$a={acct}; if ($a) {{ icacls $d /grant ($a + ':(R)') | Out-Null }}")
        _run_elevated_ps(ps, elevate)
        if not os.path.exists(dst):
            raise TransferError("The elevated copy did not produce the file", "", "Try again, or copy it by hand in Explorer as Administrator.")
        return
    if service_account:
        _icacls_grant(dst, service_account, False, job)
        _icacls_grant(os.path.dirname(dst), service_account, True, job)


# ----------------------------------------------------------------------------- jobs used by the web page / CLI
def _check_local(cfg, p):
    if not p.get("assume_local") and not is_local_server(cfg.get("server")):
        raise TransferError(
            f"'{cfg.get('server')}' is a different computer",
            "Moving files with this tool only works on the computer where SQL Server runs (it needs access to that computer's disks).",
            "Run the tool ON the SQL Server machine, or copy with scp/SMB. If SQL Server really is this computer, tick 'SQL Server is on this computer'.")


def _dest_owner(p):
    user = p.get("dest_user") or getpass.getuser()
    if IS_WINDOWS:
        return user, None
    return _user_group(user)


def execute_move(cfg, p, job):
    """Move/copy ONE file. direction 'in' = into the SQL Server folder, 'out' = out of it to a user folder."""
    conn = None
    try:
        _check_local(cfg, p)
        conn = connect(cfg)
        srv = get_server_info(conn)
        account = None if srv["style"] == "posix" else get_service_account(conn)
        conn.close()
        conn = None
        src, dst_dir = (p.get("src") or "").strip(), (p.get("dst_dir") or "").strip()
        if not src:
            raise TransferError("No source file", "", "Type or browse to the file.")
        if not dst_dir:
            dst_dir = srv["backup_dir"] if p.get("direction") == "in" else next((t["desktop"] for t in list_targets() if t["me"]), "")
        if paths.detect_style(src) != local_style() or paths.detect_style(dst_dir) != local_style():
            raise TransferError("A path is written for the wrong operating system", f"This computer is {'Windows' if IS_WINDOWS else 'Linux'}.", "Fix the path.")
        if p.get("direction") == "in":
            owner, group, mode = ("mssql", "mssql", "640") if not IS_WINDOWS else (None, None, "640")
            if not IS_WINDOWS:
                _user_group("mssql")  # raises a friendly error if SQL Server's user has another name (e.g. Docker)
            job.log("info", f"Goal: let SQL Server ({'user mssql' if not IS_WINDOWS else account or 'its service account'}) read this file",
                    "A file on your Desktop is invisible to the SQL Server service; a copy in its own folder, owned by it, is not.")
        else:
            owner, group = _dest_owner(p)
            mode = "600"
            job.log("info", f"Goal: give {owner} a normal copy of the file",
                    "Files inside the SQL Server folder are owned by SQL Server's user; the copy gets YOU as owner so you can open/send it.")
        dst = transfer_file(src, dst_dir, job, owner=owner, group=group, mode=mode, move=bool(p.get("move")),
                            verify="sha256" if p.get("sha256") else "size", password=p.get("sudo_password"),
                            elevate=p.get("elevate", True), service_account=account, overwrite=bool(p.get("overwrite")))
        job.result = {"path": dst}
        if p.get("direction") == "in":
            job.log("info", "Next: Restore tab > paste this path > Analyze", dst)
        job.finish("done")
    except Exception as e:
        if getattr(e, "code", None) == "need_sudo":
            job.need_sudo = True
        job.log_exception(e)
        job.finish("failed")
    finally:
        if conn is not None:
            conn.close()


def read_backup_info(conn, backup_path):
    headers = read_headers(conn, [backup_path])
    chosen = choose_sets(headers, 0)
    if not chosen:
        raise TransferError("No FULL backup found in that file", "A hand-off package needs a full backup.", "Pick a full backup file.")
    first = chosen[0]
    return handoff.info_from_sql(first, read_filelist(conn, [backup_path], first["Position"]))


def execute_handoff(cfg, p, job):
    """
    Build a folder for the person who will restore on `platform` (windows|linux):
      <backup>.bak + RESTORE_<db>.sql (paths for that platform) + README-RESTORE.txt + manifest.json + SHA256SUMS.txt
    """
    conn, stage = None, None
    try:
        _check_local(cfg, p)
        platform = p.get("platform")
        if platform not in ("windows", "linux"):
            raise TransferError("Choose the platform that will restore this backup", "The restore script and instructions depend on it.", "Pick Windows or Linux.")
        bak = (p.get("backup_path") or "").strip()
        conn = connect(cfg)
        srv = get_server_info(conn)
        account = None if srv["style"] == "posix" else get_service_account(conn)
        job.log("step", "Reading the backup to learn its version and files", "RESTORE HEADERONLY / FILELISTONLY")
        info = read_backup_info(conn, bak)
        conn.close()
        conn = None
        job.log("info", f"Backup of '{info['database']}' made by {info['product']} on {info['source_os']}",
                f"It can be restored on {info['product']} or newer, on {'Windows' if platform == 'windows' else 'Linux'}.")
        if platform == "linux" and any(f["type"] == "S" for f in info["files"]):
            job.log("warn", "Contains FILESTREAM/FileTable data", "Not supported on SQL Server for Linux.", "Restore it on Windows instead.")
        if platform == "windows" and info["source_os"] == "Linux":
            job.log("info", "Linux paths inside the backup will be replaced", "The restore script maps every file to the Windows server's own data/log folders.")
        name = paths.basename_any(bak)
        target_folder = handoff.normalize_target_folder(p.get("target_folder"), platform)
        target_path = handoff.target_backup_path(target_folder, name, platform)

        stage = tempfile.mkdtemp(prefix="mssql-xplat-")
        nl = "\r\n" if platform == "windows" else "\n"

        def write(fname, text, enc="utf-8"):
            with open(os.path.join(stage, fname), "w", encoding=enc, newline="") as fh:
                fh.write(text.replace("\n", nl))
            return os.path.join(stage, fname)

        job.log("step", "Writing the restore script and instructions", f"Script restores from {target_path} on the {platform.title()} machine.")
        script = write(f"RESTORE_{paths.sanitize_component(info['database'], local_style())}.sql", handoff.restore_script(info, target_path, platform), "utf-8-sig")
        readme = write("README-RESTORE.txt", handoff.instructions(info, target_path, platform, account))

        dest_root = (p.get("dest_dir") or "").strip() or next((t["desktop"] for t in list_targets() if t["me"]), "")
        if not dest_root:
            raise TransferError("No destination folder", "", "Choose a Desktop/folder.")
        bundle_dir = paths.join_dir(paths.normalize_dir(dest_root, local_style()),
                                    paths.sanitize_component(f"{info['database']}_for_{platform}_{time.strftime('%Y%m%d_%H%M%S')}", local_style()), local_style())
        owner, group = _dest_owner(p)
        pw, elev = p.get("sudo_password"), p.get("elevate", True)

        job.log("step", f"Creating the package folder {bundle_dir}")
        if not IS_WINDOWS and not _plain_possible(script, bundle_dir):
            _priv(["install", "-d", "-o", owner, "-g", group, "-m", "750", bundle_dir], pw)
        else:
            os.makedirs(bundle_dir, exist_ok=True)

        dst = transfer_file(bak, bundle_dir, job, owner=owner, group=group, mode="600", move=bool(p.get("move")),
                            verify="sha256" if p.get("sha256") else "size", password=pw, elevate=elev)
        sha = None
        if p.get("sha256"):
            sha = _sha256(dst)
        manifest = write("manifest.json", handoff.manifest(info, name, platform, sha))
        extra = [script, readme, manifest]
        if sha:
            extra.append(write("SHA256SUMS.txt", f"{sha} *{name}\n"))
        for f in extra:
            transfer_file(f, bundle_dir, job, owner=owner, group=group, mode="600", password=pw, elevate=elev, overwrite=True)
        job.result = {"path": bundle_dir}
        job.log("ok", f"Package ready: {bundle_dir}", "Contains the backup, the restore script, instructions, manifest" + (" and SHA-256." if sha else "."))
        job.log("info", f"Give this whole folder to the {platform.title()} person",
                f"They copy the .bak to {target_folder} on their SQL Server machine, open the .sql in SSMS, press Execute. "
                "No path editing, no conversion.")
        job.finish("done")
    except Exception as e:
        if getattr(e, "code", None) == "need_sudo":
            job.need_sudo = True
        job.log_exception(e)
        job.finish("failed")
    finally:
        if conn is not None:
            conn.close()
        if stage:
            shutil.rmtree(stage, ignore_errors=True)


def execute_setup(cfg, p, job):
    """One-time permission setup so later copies need no password (Linux) / no prompt (Windows)."""
    conn = None
    try:
        _check_local(cfg, p)
        conn = connect(cfg)
        srv = get_server_info(conn)
        account = None if srv["style"] == "posix" else get_service_account(conn)
        conn.close()
        conn = None
        folder = paths.normalize_dir(p.get("folder") or SHARED_FOLDER[local_style()], local_style())
        me = getpass.getuser()
        pw = p.get("sudo_password")
        if IS_WINDOWS:
            job.log("step", f"Creating {folder} and letting the SQL Server service use it",
                    "A folder you create yourself is not readable by the SQL Server service until it is granted access.")
            try:
                os.makedirs(folder, exist_ok=True)
                ok = _icacls_grant(folder, account or "NT SERVICE\\MSSQLSERVER", True, job)
                if not ok:
                    raise PermissionError
            except PermissionError:
                acct = _psq(account or "NT SERVICE\\MSSQLSERVER")
                _run_elevated_ps(f"New-Item -ItemType Directory -Force -Path '{_psq(folder)}' | Out-Null; icacls '{_psq(folder)}' /grant ('{acct}' + ':(OI)(CI)(M)') | Out-Null",
                                 p.get("elevate", True))
            job.log("ok", f"Folder ready: {folder}", "Put or create backups here; SQL Server can read and write it.")
        else:
            _user_group("mssql")
            job.log("step", f"Creating {folder} owned by mssql, group-writable, and adding you ({me}) to group mssql",
                    "setgid (the 2 in 2770) makes new files inherit group 'mssql', so you and SQL Server can both read/write them.")
            _priv(["install", "-d", "-o", "mssql", "-g", "mssql", "-m", "2770", folder], pw)
            _priv(["usermod", "-aG", "mssql", me], pw)
            job.log("ok", f"Folder ready: {folder}")
            job.log("warn", "Log out and back in once so your new group membership applies",
                    "Until then the tool still works - it just asks for sudo.", "Or run:  newgrp mssql")
            job.log("info", "Optional: make SQL Server use this folder for its own backups",
                    "", f"sudo /opt/mssql/bin/mssql-conf set filelocations.defaultbackupdir {folder} && sudo systemctl restart mssql-server")
        job.result = {"path": folder}
        job.finish("done")
    except Exception as e:
        if getattr(e, "code", None) == "need_sudo":
            job.need_sudo = True
        job.log_exception(e)
        job.finish("failed")
    finally:
        if conn is not None:
            conn.close()


def transfer_info(cfg):
    """Everything the page needs to show the Move tab."""
    conn = connect(cfg)
    try:
        srv = get_server_info(conn)
        shared = SHARED_FOLDER[srv["style"]]
        ex = file_exists(conn, shared)
        return {
            "server": srv, "is_local": is_local_server(cfg.get("server")), "local_os": "Windows" if IS_WINDOWS else "Linux",
            "user": getpass.getuser(), "sudo": sudo_state(), "targets": list_targets(), "shared_folder": shared,
            "shared_exists": bool(ex and ex["dir"]), "service_account": None if srv["style"] == "posix" else get_service_account(conn),
            "default_target_folder": handoff.DEFAULT_TARGET_FOLDER,
        }
    finally:
        conn.close()
