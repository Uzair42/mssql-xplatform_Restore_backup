"""Tests for hand-off script generation and permission-aware file transfer (no SQL Server, no root needed)."""
import getpass
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from mssql_xplat import engine, handoff, transfer  # noqa: E402

INFO = {"database": "Sales", "product": "SQL Server 2022", "major": 16, "minor": 0, "build": 4195, "compat": 160, "collation": "X",
        "checksums": True, "position": 1, "tde": False, "encrypted_backup": False, "source_os": "Linux",
        "files": [{"logical": "Sales", "type": "D", "basename": "Sales.mdf"}, {"logical": "Sales_log", "type": "L", "basename": "Sales_log.ldf"}]}


class HandoffTests(unittest.TestCase):
    def test_script_windows(self):
        sql = handoff.restore_script(INFO, "C:\\SQLBackups\\Sales.bak", "windows")
        self.assertIn("DECLARE @BackupFile nvarchar(4000) = N'C:\\SQLBackups\\Sales.bak'", sql)
        self.assertIn("IF @major < 16", sql)
        self.assertIn("InstanceDefaultDataPath", sql)
        self.assertIn("MOVE N''Sales'' TO N'''", sql)
        self.assertIn("MOVE N''Sales_log'' TO N'''", sql)
        self.assertIn("@LogDir + (", sql)               # log file goes to the log folder
        self.assertIn("CHECKSUM, RECOVERY, STATS = 10", sql)
        self.assertNotIn("/var/opt/mssql/data/Sales.mdf", sql)  # no hard-coded source path survives

    def test_script_quotes_are_escaped(self):
        info = dict(INFO, database="O'Brien")
        sql = handoff.restore_script(info, "/var/opt/mssql/backups/O'Brien.bak", "linux")
        self.assertIn("N'/var/opt/mssql/backups/O''Brien.bak'", sql)
        self.assertIn("N'O''Brien'", sql)

    def test_instructions_per_platform(self):
        w = handoff.instructions(INFO, "C:\\SQLBackups\\Sales.bak", "windows", "NT SERVICE\\MSSQLSERVER")
        self.assertIn('icacls "C:\\SQLBackups" /grant "NT SERVICE\\MSSQLSERVER:(OI)(CI)R"', w)
        l = handoff.instructions(INFO, "/var/opt/mssql/backups/Sales.bak", "linux")
        self.assertIn("sudo chown -R mssql:mssql /var/opt/mssql/backups", l)
        self.assertIn("SQL Server 2022", l)

    def test_target_paths(self):
        self.assertEqual(handoff.target_backup_path("C:/SQLBackups/", "a.bak", "windows"), "C:\\SQLBackups\\a.bak")
        self.assertEqual(handoff.target_backup_path("", "a.bak", "linux"), "/var/opt/mssql/backups/a.bak")


class FakeJob:
    def __init__(self):
        self.lines = []

    def log(self, level, title, why="", fix=""):
        self.lines.append((level, title))

    def set_progress(self, *a, **k):
        pass


@unittest.skipIf(os.name == "nt", "Linux branch")
class TransferLinuxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.src = os.path.join(self.tmp, "Sales.bak")
        with open(self.src, "wb") as f:
            f.write(os.urandom(300_000))
        self.dst_dir = os.path.join(self.tmp, "out", "nested")

    def test_plain_copy_keeps_original_and_verifies(self):
        job = FakeJob()
        dst = transfer.transfer_file(self.src, self.dst_dir, job, owner=getpass.getuser(), mode="600", verify="sha256")
        self.assertTrue(os.path.exists(self.src))
        self.assertEqual(open(dst, "rb").read(), open(self.src, "rb").read())
        self.assertEqual(oct(os.stat(dst).st_mode & 0o777), "0o600")

    def test_move_deletes_source_only_after_copy(self):
        dst = transfer.transfer_file(self.src, self.dst_dir, FakeJob(), owner=getpass.getuser(), move=True)
        self.assertFalse(os.path.exists(self.src))
        self.assertTrue(os.path.exists(dst))

    def test_never_overwrites_silently(self):
        transfer.transfer_file(self.src, self.dst_dir, FakeJob(), owner=getpass.getuser())
        with self.assertRaises(transfer.TransferError) as c:
            transfer.transfer_file(self.src, self.dst_dir, FakeJob(), owner=getpass.getuser())
        self.assertIn("already exists", c.exception.title)

    def test_uses_sudo_install_when_no_permission(self):
        calls = []

        def fake_priv(args, password=None):
            calls.append(args)
            if args[0] == "install" and args[1] != "-d":
                import shutil
                shutil.copyfile(self.src, args[-1])  # emulate what root would do
            return mock.Mock(stdout="", stderr="")
        with mock.patch.object(transfer, "_plain_possible", return_value=False), mock.patch.object(transfer, "_priv", fake_priv), \
                mock.patch.object(transfer, "_user_group", return_value=("mssql", "mssql")):
            os.makedirs(self.dst_dir)
            transfer.transfer_file(self.src, self.dst_dir, FakeJob(), owner="mssql", group="mssql", mode="640")
        inst = [c for c in calls if c[0] == "install"][0]
        self.assertEqual(inst[:7], ["install", "-o", "mssql", "-g", "mssql", "-m", "640"])

    def test_sudo_password_required_is_reported_as_need_sudo(self):
        fake = mock.Mock(returncode=1, stderr="sudo: a password is required", stdout="")
        with mock.patch("os.geteuid", return_value=1000), mock.patch("shutil.which", return_value="/usr/bin/sudo"), \
                mock.patch("subprocess.run", return_value=fake):
            with self.assertRaises(transfer.TransferError) as c:
                transfer._priv(["install", "a", "b"])
        self.assertEqual(c.exception.code, "need_sudo")
        self.assertIn("sudo", c.exception.fix)

    def test_password_goes_to_stdin_not_argv(self):
        fake = mock.Mock(returncode=0, stderr="", stdout="")
        with mock.patch("os.geteuid", return_value=1000), mock.patch("subprocess.run", return_value=fake) as run:
            transfer._priv(["true"], password="s3cret")
        argv = run.call_args[0][0]
        self.assertNotIn("s3cret", " ".join(argv))
        self.assertEqual(run.call_args[1]["input"], "s3cret\n")

    def test_desktop_discovery_xdg(self):
        home = tempfile.mkdtemp()
        os.makedirs(os.path.join(home, ".config"))
        os.makedirs(os.path.join(home, "Schreibtisch"))
        with open(os.path.join(home, ".config", "user-dirs.dirs"), "w") as f:
            f.write('XDG_DESKTOP_DIR="$HOME/Schreibtisch"\n')
        self.assertEqual(transfer.desktop_of(home), os.path.join(home, "Schreibtisch"))
        self.assertEqual(transfer.desktop_of(tempfile.mkdtemp()) != "", True)

    def test_is_local_server(self):
        for h in ("localhost", "127.0.0.1", ".", "(local)", ""):
            self.assertTrue(transfer.is_local_server(h))
        self.assertFalse(transfer.is_local_server("203.0.113.77"))


class ExecuteMoveGuard(unittest.TestCase):
    def test_remote_server_is_refused_with_explanation(self):
        job = engine.Job()
        transfer.execute_move({"server": "203.0.113.77"}, {"src": "/a", "direction": "in"}, job)
        self.assertEqual(job.status, "failed")
        self.assertIn("different computer", job.lines[-1]["title"])


if __name__ == "__main__":
    unittest.main()
