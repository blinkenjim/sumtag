"""Fatal database errors: a full disk, a file that isn't a database.

Added 2027-01-01 after a stamping run died with a bare traceback
("sqlite3.OperationalError: database or disk is full") when the disk
holding its database filled -- and, because the pass committed only at the
end, SQLite's automatic rollback took every row the run had written.

The full disk is real, not mocked: SQLite's max_page_count pragma caps the
database's size, and hitting the cap raises the very same SQLITE_FULL
("database or disk is full") with the same automatic rollback.
"""

from __future__ import annotations

import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from sumtag import cli, engine, schema, xattr
from sumtag import store as store_mod

N_FILES = 80


def run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


def squeeze(text: str) -> str:
    import re
    return re.sub(r" {2,}", " ", text)


@contextlib.contextmanager
def disk_fills_after(extra_pages: int):
    """Let the database grow by only ``extra_pages`` pages past its freshly
    created size; the next allocation fails with SQLITE_FULL."""
    real_open = store_mod.open_store

    def capped(value, mode="rwc"):
        st = real_open(value, mode)
        pages = st._conn.execute("PRAGMA page_count").fetchone()[0]
        st._conn.execute(f"PRAGMA max_page_count = {pages + extra_pages}")
        return st

    with mock.patch.object(store_mod, "open_store", capped):
        yield


class DbErrorFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.join(self._tmp.name, "tree")
        os.mkdir(self.root)
        self.db = os.path.join(self._tmp.name, "db.sqlite")
        probe = os.path.join(self._tmp.name, "probe")
        with open(probe, "w") as f:
            f.write("x")
        try:
            xattr.set(probe, schema.XATTR_NAME, b"p")
        except OSError as e:
            self.skipTest(f"no xattr support: {e}")
        # Long names fill pages fast (rel_path is stored in the row and in
        # its UNIQUE index), so a small cap fails well inside the tree.
        self.paths = []
        for i in range(N_FILES):
            p = os.path.join(self.root, f"{i:03d}-" + "n" * 150)
            with open(p, "w") as f:
                f.write(f"content {i}")
            self.paths.append(p)

    def stamped(self) -> int:
        return sum(xattr.get(p, schema.XATTR_NAME) is not None
                   for p in self.paths)

    def rows(self) -> int:
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("SELECT count(*) FROM files").fetchone()[0]
        finally:
            conn.close()


class DiskFullTests(DbErrorFixture):

    def test_explained_not_a_traceback(self):
        # No periodic commit lands mid-run: the whole run's rows are in one
        # transaction, which SQLite rolls back.
        with disk_fills_after(2), \
                mock.patch.object(engine, "COMMIT_SECONDS", 1e9):
            code, out, err = run(["--sum", "--database", self.db, self.root])
        self.assertEqual(code, engine.EXIT_ERRORS)
        self.assertNotIn("Traceback", err)
        self.assertIn(f"sumtag: {self.db}: database write failed: out of "
                      f"disk space", err)
        lost = self.stamped() - 1  # the failing file's own row never landed
        self.assertGreater(lost, 0)
        self.assertLess(self.stamped(), N_FILES)  # the run really stopped
        self.assertIn(f"the last {lost} database rows, written since the "
                      f"last commit, were not saved", err)
        self.assertIn("every stamp already written to a file's xattr is "
                      "intact", err)
        self.assertIn("free space on the disk holding the database, then "
                      "rerun the same command: files already stamped are "
                      "skipped, not re-hashed", err)
        # The summary still prints, and owns up to the loss.
        summary = squeeze(out)
        self.assertIn(f"hashed: {self.stamped()} files", summary)
        self.assertIn("errors: 1", summary)
        self.assertIn(f"database: {self.db} ({lost} rows not saved)", summary)
        self.assertEqual(self.rows(), 0)  # rolled back, as reported

    def test_periodic_commits_keep_earlier_rows(self):
        # A commit after every file: the failure costs only the failing
        # file's own row, so nothing is reported lost.
        with disk_fills_after(2), \
                mock.patch.object(engine, "COMMIT_SECONDS", 0):
            code, out, err = run(["--sum", "--database", self.db, self.root])
        self.assertEqual(code, engine.EXIT_ERRORS)
        self.assertGreater(self.rows(), 0)
        self.assertEqual(self.rows(), self.stamped() - 1)
        self.assertNotIn("were not saved", err)
        self.assertNotIn("not saved", out)

    def test_rerun_recovers_without_rehashing(self):
        # The recovery the hint promises: once space is freed, rerunning
        # the same command mirrors every file and hashes only the rest.
        with disk_fills_after(2), \
                mock.patch.object(engine, "COMMIT_SECONDS", 1e9):
            run(["--sum", "--database", self.db, self.root])
        already = self.stamped()
        code, out, _ = run(["--sum", "--database", self.db, self.root])
        self.assertEqual(code, engine.EXIT_OK)
        self.assertEqual(self.rows(), N_FILES)
        summary = squeeze(out)
        self.assertIn(f"hashed: {N_FILES - already} files", summary)
        self.assertIn(f"skipped: {already} files", summary)


class NotADatabaseTests(DbErrorFixture):

    def test_garbage_database_file_is_explained(self):
        with open(self.db, "w") as f:
            f.write("this is not a database\n" * 200)
        code, out, err = run(["--sum", "--database", self.db, self.root])
        self.assertEqual(code, engine.EXIT_ERRORS)
        self.assertNotIn("Traceback", err)
        self.assertIn(f"sumtag: {self.db}: database error: file is not a "
                      f"database", err)
        self.assertNotIn("free space", err)  # not a disk-space problem
        self.assertIn("errors: 1", squeeze(out))


if __name__ == "__main__":
    unittest.main()
