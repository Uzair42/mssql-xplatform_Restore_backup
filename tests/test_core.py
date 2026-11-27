"""
Tests that need NO SQL Server and NO pyodbc.
Run:  python -m unittest discover -s tests -v

The second half uses a tiny fake database (monkey-patched engine.query / engine.file_exists) so the
decision logic of build_plan() - version gate, path rewrite, T-SQL generation - is tested end to end.
"""
import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from mssql_xplat import engine, errors, paths, versions  # noqa: E402


class PathTests(unittest.TestCase):
    def test_detect_style(self):
        self.assertEqual(paths.detect_style(r"C:\Data\a.mdf"), "windows")
        self.assertEqual(paths.detect_style("C:/Data/a.mdf"), "windows")
        self.assertEqual(paths.detect_style(r"\\srv\share\a.bak"), "windows")
        self.assertEqual(paths.detect_style("/var/opt/mssql/data/a.mdf"), "posix")

    def test_basename_works_for_foreign_style(self):
        self.assertEqual(paths.basename_any(r"C:\Program Files\MSSQL\DATA\Sales.mdf"), "Sales.mdf")
        self.assertEqual(paths.basename_any("/var/opt/mssql/data/Sales_log.ldf"), "Sales_log.ldf")

    def test_sanitize(self):
        self.assertEqual(paths.sanitize_component("a:b?.mdf", "windows"), "a_b_.mdf")
        self.assertEqual(paths.sanitize_component("a:b?.mdf", "posix"), "a:b?.mdf")
        self.assertEqual(paths.sanitize_component("CON.mdf", "windows"), "_CON.mdf")
        self.assertEqual(paths.sanitize_component("name. ", "windows"), "name")

    def test_normalize_and_join(self):
        self.assertEqual(paths.normalize_dir("C:/Data//SQL/", "windows"), "C:\\Data\\SQL")
        self.assertEqual(paths.normalize_dir("C:\\", "windows"), "C:\\")
        self.assertEqual(paths.normalize_dir("\\var\\opt\\mssql\\", "posix"), "/var/opt/mssql")
        self.assertEqual(paths.normalize_dir("/", "posix"), "/")
        self.assertEqual(paths.join_dir("/", "a.mdf", "posix"), "/a.mdf")
        self.assertEqual(paths.join_dir("C:\\", "a.mdf", "windows"), "C:\\a.mdf")
        self.assertEqual(paths.join_dir("/var/x", "a.mdf", "posix"), "/var/x/a.mdf")

    def test_parent(self):
        self.assertEqual(paths.parent_dir("/var/opt/mssql/data", "posix"), "/var/opt/mssql")
        self.assertEqual(paths.parent_dir("/var", "posix"), "/")
        self.assertEqual(paths.parent_dir("C:\\Data\\x", "windows"), "C:\\Data")

    def test_plan_windows_to_linux(self):
        files = [
            {"LogicalName": "Sales", "PhysicalName": r"C:\Program Files\MSSQL\DATA\Sales.mdf", "Type": "D"},
            {"LogicalName": "Sales_log", "PhysicalName": r"C:\Program Files\MSSQL\DATA\Sales_log.ldf", "Type": "L"},
        ]
        out = paths.plan_target_paths(files, "/var/opt/mssql/data", "/var/opt/mssql/log", "posix", "Sales", "Sales", set())
        self.assertEqual(out[0]["target"], "/var/opt/mssql/data/Sales.mdf")
        self.assertEqual(out[1]["target"], "/var/opt/mssql/log/Sales_log.ldf")

    def test_plan_linux_to_windows_and_rename_and_collision(self):
        files = [{"LogicalName": "Sales", "PhysicalName": "/var/opt/mssql/data/Sales.mdf", "Type": "D"},
                 {"LogicalName": "Sales_log", "PhysicalName": "/var/opt/mssql/data/Sales_log.ldf", "Type": "L"}]
        out = paths.plan_target_paths(files, "D:\\Data", "E:\\Logs", "windows", "Sales", "SalesCopy", set())
        self.assertEqual(out[0]["target"], "D:\\Data\\SalesCopy.mdf")
        self.assertEqual(out[1]["target"], "E:\\Logs\\SalesCopy_log.ldf")
        out = paths.plan_target_paths(files, "D:\\Data", "D:\\Data", "windows", "Sales", "Sales", {"d:\\data\\sales.mdf"})
        self.assertEqual(out[0]["target"], "D:\\Data\\Sales_2.mdf")  # case-insensitive collision


class ErrorTests(unittest.TestCase):
    def test_known_number_with_os_error(self):
        e = Exception("('42000', \"[42000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Cannot open backup device "
                      "'/x.bak'. Operating system error 5(Access is denied.). (3201) (SQLExecDirectW)\")")
        r = errors.explain(e)
        self.assertEqual(r["code"], 3201)
        self.assertIn("access denied", r["fix"])

    def test_version_error(self):
        r = errors.explain(Exception("[SQL Server]The database was backed up on a server running version 16. (3169)"))
        self.assertEqual(r["code"], 3169)

    def test_connection_pattern(self):
        r = errors.explain(Exception("[Microsoft][ODBC Driver 18]SSL Provider: certificate verify failed:self-signed"))
        self.assertIn("certificate", r["title"].lower())


class VersionTests(unittest.TestCase):
    def test_names(self):
        self.assertEqual(versions.product_name(16), "SQL Server 2022")
        self.assertEqual(versions.product_name(10, 50), "SQL Server 2008 R2")
        self.assertEqual(versions.parse_version("16.0.4195.2"), (16, 0, 4195, 2))


# ----------------------------------------------------------------------------- fake server
def header(major=15, minor=0, build=2000, btype=1, pos=1, db="Sales", compat=150, checksums=1, finish=None, enc=None):
    return {"Position": pos, "BackupType": btype, "DatabaseName": db, "ServerName": "SRC", "SoftwareVersionMajor": major,
            "SoftwareVersionMinor": minor, "SoftwareVersionBuild": build, "CompatibilityLevel": compat, "Collation": "SQL_Latin1_General_CP1_CI_AS",
            "BackupSize": 5 * 1024 ** 2, "BackupFinishDate": finish or dt.datetime(2026, 1, pos), "Compressed": 1,
            "HasBackupChecksums": checksums, "EncryptorThumbprint": enc}


WIN_FILES = [
    {"LogicalName": "Sales", "PhysicalName": r"C:\Program Files\Microsoft SQL Server\MSSQL15.MSSQLSERVER\MSSQL\DATA\Sales.mdf", "Type": "D", "Size": 1000, "IsPresent": 1, "TDEThumbprint": None},
    {"LogicalName": "Sales_log", "PhysicalName": r"C:\Program Files\Microsoft SQL Server\MSSQL15.MSSQLSERVER\MSSQL\DATA\Sales_log.ldf", "Type": "L", "Size": 500, "IsPresent": 1, "TDEThumbprint": None},
]


class FakeServer:
    def __init__(self, os_name="Linux", version="16.0.4195.2", headers=None, files=None, existing=None, existing_dbs=None, edition_id=3):
        self.os_name, self.version = os_name, version
        self.headers, self.files = headers or [header()], files or WIN_FILES
        self.existing = existing or {}  # path -> 'file'|'dir'
        self.existing_dbs = existing_dbs or []
        self.edition_id = edition_id
        self.linux = os_name == "Linux"

    def query(self, conn, sql):
        if "ProductVersion" in sql:
            d = "/var/opt/mssql/data/" if self.linux else "C:\\SQL\\DATA\\"
            return [{"pv": self.version, "ed": "Developer Edition (64-bit)", "ee": self.edition_id, "dd": d, "ld": d, "bd": None,
                     "full_version": "Microsoft SQL Server on " + self.os_name}]
        if "host_platform" in sql:
            return [{"host_platform": self.os_name}]
        if "RESTORE HEADERONLY" in sql:
            return self.headers
        if "RESTORE FILELISTONLY" in sql:
            return self.files
        if "fn_helpcollations" in sql:
            return [{"n": 1}]
        if "FROM sys.databases WHERE name" in sql:
            return [{"name": "x", "state_desc": "ONLINE"}] if self.existing_dbs else []
        if "sys.master_files" in sql:
            return []
        if "sys.certificates" in sql:
            return [{"n": 0}]
        raise AssertionError("unexpected SQL: " + sql)

    def file_exists(self, conn, path):
        if path in self.existing:
            k = self.existing[path]
            return {"file": k == "file", "dir": k == "dir", "parent": True}
        return {"file": False, "dir": False, "parent": True}

    def install(self):
        self._q, self._f = engine.query, engine.file_exists
        engine.query, engine.file_exists = self.query, self.file_exists

    def uninstall(self):
        engine.query, engine.file_exists = self._q, self._f


class PlanTests(unittest.TestCase):
    def run_plan(self, fake, payload):
        fake.install()
        try:
            return engine.build_plan(None, payload)
        finally:
            fake.uninstall()

    def levels(self, plan):
        return [f["level"] for f in plan["findings"]]

    def test_windows_backup_to_linux_ok(self):
        fake = FakeServer(existing={"/var/opt/mssql/data/Sales.bak": "file", "/var/opt/mssql/data": "dir"})
        plan = self.run_plan(fake, {"files": ["/var/opt/mssql/data/Sales.bak"]})
        self.assertTrue(plan["can_run"], [f["title"] for f in plan["findings"]])
        sql = plan["steps"][-1]["sql"]
        self.assertIn("MOVE N'Sales' TO N'/var/opt/mssql/data/Sales.mdf'", sql)
        self.assertIn("MOVE N'Sales_log' TO N'/var/opt/mssql/data/Sales_log.ldf'", sql)
        self.assertIn("RECOVERY", sql)
        self.assertIn("CHECKSUM", sql)
        self.assertNotIn("C:\\", sql)

    def test_newer_backup_on_older_server_is_blocked(self):
        fake = FakeServer(version="15.0.4000.1", headers=[header(major=16, build=4000, compat=160)],
                          existing={"/b.bak": "file"})
        plan = self.run_plan(fake, {"files": ["/b.bak"]})
        self.assertFalse(plan["can_run"])
        self.assertIn("block", self.levels(plan))
        self.assertEqual(plan["steps"], [])

    def test_wrong_os_path_blocked_before_any_sql(self):
        fake = FakeServer()
        plan = self.run_plan(fake, {"files": [r"C:\Backups\Sales.bak"]})
        self.assertFalse(plan["can_run"])
        self.assertIn("wrong operating system", plan["findings"][1]["title"])

    def test_missing_target_folder_blocked(self):
        fake = FakeServer(existing={"/b.bak": "file"})  # data dir does not exist
        plan = self.run_plan(fake, {"files": ["/b.bak"]})
        self.assertFalse(plan["can_run"])
        self.assertTrue(any("does not exist" in f["title"] for f in plan["findings"]))

    def test_existing_db_needs_replace(self):
        fake = FakeServer(existing={"/b.bak": "file", "/var/opt/mssql/data": "dir"}, existing_dbs=["Sales"])
        self.assertFalse(self.run_plan(fake, {"files": ["/b.bak"]})["can_run"])
        plan = self.run_plan(fake, {"files": ["/b.bak"], "replace": True, "force": True})
        self.assertTrue(plan["can_run"])
        self.assertIn("SINGLE_USER", plan["steps"][0]["sql"])
        self.assertIn("REPLACE", plan["steps"][1]["sql"])
        self.assertIn("MULTI_USER", plan["steps"][-1]["sql"])

    def test_linux_backup_to_windows_ok(self):
        files = [{"LogicalName": "Sales", "PhysicalName": "/var/opt/mssql/data/Sales.mdf", "Type": "D", "Size": 1, "IsPresent": 1},
                 {"LogicalName": "Sales_log", "PhysicalName": "/var/opt/mssql/data/Sales_log.ldf", "Type": "L", "Size": 1, "IsPresent": 1}]
        fake = FakeServer(os_name="Windows", version="16.0.1000.6", headers=[header(major=14, compat=140)], files=files,
                          existing={"D:\\Backups\\Sales.bak": "file", "C:\\SQL\\DATA": "dir"})
        plan = self.run_plan(fake, {"files": ["D:\\Backups\\Sales.bak"]})
        self.assertTrue(plan["can_run"], [f["title"] for f in plan["findings"]])
        self.assertIn("MOVE N'Sales' TO N'C:\\SQL\\DATA\\Sales.mdf'", plan["steps"][-1]["sql"])

    def test_chain_full_plus_log(self):
        fake = FakeServer(existing={"/f.bak": "file", "/l.trn": "file", "/var/opt/mssql/data": "dir"})
        calls = {"n": 0}
        orig = fake.query

        def q(conn, sql):
            if "RESTORE HEADERONLY" in sql:
                return [header()] if "f.bak" in sql else [header(btype=2, pos=1), header(btype=2, pos=2)]
            return orig(conn, sql)
        fake.query = q
        plan = self.run_plan(fake, {"files": ["/f.bak", "/l.trn"]})
        sqls = [s["sql"] for s in plan["steps"] if s["kind"] == "restore"]
        self.assertEqual(len(sqls), 3)
        self.assertIn("NORECOVERY", sqls[0])
        self.assertIn("RESTORE LOG", sqls[1])
        self.assertTrue(sqls[2].count("RECOVERY") == 1 and "NORECOVERY" not in sqls[2])

    def test_sql2000_blocked_and_azure_blocked(self):
        fake = FakeServer(headers=[header(major=8, compat=80)], existing={"/b.bak": "file"})
        self.assertFalse(self.run_plan(fake, {"files": ["/b.bak"]})["can_run"])
        fake = FakeServer(edition_id=5)
        self.assertFalse(self.run_plan(fake, {"files": ["/b.bak"]})["can_run"])

    def test_quoting(self):
        self.assertEqual(engine.qlit("O'Brien"), "N'O''Brien'")
        self.assertEqual(engine.qname("My]DB"), "[My]]DB]")


if __name__ == "__main__":
    unittest.main()
