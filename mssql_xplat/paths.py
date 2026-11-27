"""
paths.py - pure functions (no database, no OS calls) that rewrite file locations.

WHY THIS EXISTS
  A .bak file remembers the full path of every database file on the SOURCE machine,
  e.g.  C:\\Program Files\\Microsoft SQL Server\\MSSQL15.MSSQLSERVER\\MSSQL\\DATA\\Sales.mdf
  A Linux server cannot create that path.  RESTORE ... WITH MOVE tells SQL Server
  "put this logical file at THIS new path instead".  These functions decide the new path.

WHY NOT os.path / pathlib?
  The Python process may run on Linux while the path is a *Windows* path (or the reverse).
  os.path.basename('C:\\\\x\\\\Sales.mdf') on Linux returns the whole string, because on
  Linux a backslash is a legal file-name character.  So we split on BOTH separators ourselves.

Style names:  "windows"  (C:\\dir\\file, \\\\server\\share)   |   "posix"  (/dir/file)
"""
import ntpath
import re

_WIN_BAD = set('<>:"/\\|?*')
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}


def detect_style(path):
    """Guess whether a path is written the Windows way or the Linux way."""
    p = (path or "").strip()
    if re.match(r"^[A-Za-z]:([\\/]|$)", p) or p.startswith("\\\\"):
        return "windows"
    if p.startswith("/"):
        return "posix"
    return "windows" if "\\" in p else "posix"


def basename_any(path):
    """Last path component, splitting on both / and \\ ."""
    parts = [x for x in re.split(r"[\\/]+", (path or "").strip()) if x]
    return parts[-1] if parts else ""


def split_ext(name):
    """'Sales_log.ldf' -> ('Sales_log', '.ldf').  '.hidden' keeps its dot in the stem."""
    i = name.rfind(".")
    if i <= 0:
        return name, ""
    return name[:i], name[i:]


def sanitize_component(name, style):
    """Make ONE file name legal for the target OS (never touches directory parts)."""
    cleaned = "".join(
        "_" if (ord(c) < 32 or c == "/" or (style == "windows" and c in _WIN_BAD)) else c for c in name
    )
    if style == "windows":
        cleaned = cleaned.rstrip(" .")
        stem, _ = split_ext(cleaned)
        if stem.upper() in _WIN_RESERVED:
            cleaned = "_" + cleaned
    return cleaned or "unnamed"


def normalize_dir(directory, style):
    """Use the target OS's separators, collapse doubles, drop a trailing separator."""
    d = (directory or "").strip()
    if not d:
        return d
    if style == "windows":
        d = d.replace("/", "\\")
        unc = d.startswith("\\\\")
        d = re.sub(r"\\+", r"\\", d)
        if unc:
            d = "\\" + d
        is_root = bool(re.match(r"^[A-Za-z]:\\$", d))
        sep = "\\"
    else:
        d = re.sub(r"/+", "/", d.replace("\\", "/"))
        is_root = d == "/"
        sep = "/"
    return d if is_root else d.rstrip(sep)


def join_dir(directory, filename, style):
    sep = "\\" if style == "windows" else "/"
    return directory + filename if directory.endswith(sep) else directory + sep + filename


def parent_dir(path, style):
    if style == "windows":
        p = path.rstrip("\\")
        return ntpath.split(p)[0] or path
    p = path.rstrip("/")
    if not p:
        return "/"
    i = p.rfind("/")
    return p[:i] or "/"


def plan_target_paths(files, data_dir, log_dir, style, src_db, dst_db, taken_lower):
    """
    Decide the new physical path for every file inside the backup.

    files        rows from RESTORE FILELISTONLY (need LogicalName, PhysicalName, Type)
    data_dir     folder for data files            log_dir  folder for log files
    style        "windows" | "posix" (the TARGET server's OS)
    src_db/dst_db  original / new database name (if different, a leading src name in the file
                   name is replaced so two copies of one database never share a file)
    taken_lower  lower-cased paths already used by other databases on the target

    Returns a list of dicts: logical, type, source, target, note.
    """
    used = set(taken_lower)
    out = []
    for f in files:
        ftype = (f.get("Type") or "D").upper()
        src = f["PhysicalName"]
        base = sanitize_component(basename_any(src), style)
        stem, ext = split_ext(base)
        notes = []
        if base != basename_any(src):
            notes.append("file name had characters that are illegal on the target OS - replaced with '_'")
        if dst_db and src_db and dst_db.lower() != src_db.lower() and stem.lower().startswith(src_db.lower()):
            stem = dst_db + stem[len(src_db):]
            base = sanitize_component(stem + ext, style)
            stem, ext = split_ext(base)
            notes.append("database renamed, so the file name was renamed too")
        folder = log_dir if ftype == "L" else data_dir
        candidate = join_dir(folder, base, style)
        n = 1
        while candidate.lower() in used:
            n += 1
            candidate = join_dir(folder, f"{stem}_{n}{ext}", style)
            notes.append("name already used by another file - number added")
        used.add(candidate.lower())
        out.append({
            "logical": f["LogicalName"], "type": ftype, "source": src,
            "target": candidate, "note": "; ".join(dict.fromkeys(notes)),
        })
    return out
