"""
versions.py - the ONLY place that holds version knowledge.

If Microsoft ships a new SQL Server version, add one line to each table.
Nothing else in the project hard-codes version numbers.

"Major" is the first number of the product version, e.g. 16 in 16.0.4195.2.
RESTORE HEADERONLY reports the same number for the server that CREATED the backup
(column SoftwareVersionMajor), so we can compare backup-vs-target with one integer.
"""

PRODUCT_NAMES = {
    8: "SQL Server 2000",
    9: "SQL Server 2005",
    10: "SQL Server 2008 / 2008 R2",
    11: "SQL Server 2012",
    12: "SQL Server 2014",
    13: "SQL Server 2016",
    14: "SQL Server 2017",
    15: "SQL Server 2019",
    16: "SQL Server 2022",
    17: "SQL Server 2025",
}

# Highest database compatibility level each engine runs natively.
NATIVE_COMPAT = {9: 90, 10: 100, 11: 110, 12: 120, 13: 130, 14: 140, 15: 150, 16: 160, 17: 170}

# Oldest backup a modern engine will accept (per Microsoft's upgrade documentation:
# backups with compatibility level 90 (SQL 2005) or higher can be restored; level 90 is
# bumped to 100). SQL Server 2000 backups cannot be restored by any current version.
OLDEST_RESTORABLE_MAJOR = 9

# SQL Server on Linux first shipped as SQL Server 2017 (major 14).
FIRST_LINUX_MAJOR = 14

EXPRESS_ENGINE_EDITION = 4
AZURE_SQL_DB_ENGINE_EDITION = 5
AZURE_MI_ENGINE_EDITION = 8
EXPRESS_DB_LIMIT_BYTES = 10 * 1024 ** 3  # 10 GB of data files per database


def product_name(major, minor=0):
    """Human name for a version number, e.g. (10, 50) -> 'SQL Server 2008 R2'."""
    if major == 10:
        return "SQL Server 2008 R2" if (minor or 0) >= 50 else "SQL Server 2008"
    return PRODUCT_NAMES.get(major, f"SQL Server (major version {major})")


def parse_version(text):
    """'16.0.4195.2' -> (16, 0, 4195, 2). Missing parts become 0."""
    parts = [int(x) for x in str(text).split(".") if x.strip().isdigit()]
    return tuple((parts + [0, 0, 0, 0])[:4])


def human_bytes(n):
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
