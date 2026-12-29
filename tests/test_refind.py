"""Unit tests for refind.

Covers CLAUDE.md "Experimental companion programs" / refind: basename-only
matching (a match in a parent's name doesn't report the file), derived
directories reported once, -i, sorted absolute output, the macOS firmlink
rel_path recomposing through normpath, the ls -F indicators (live lstat,
then the database fallback when the path is gone), and grep-style exit
codes 0/1/2.

Databases are fabricated directly (store schema + handcrafted rows), as in
test_dbmerge. Rows under an invented mountpoint (/Volumes/tank1) never
exist on disk, which exercises the database fallback; rows under a real
temporary directory exercise the live lstat.
"""

from __future__ import annotations

import contextlib
import io
import os
import sqlite3
import stat
import tempfile
import unittest
import unittest.mock

from sumtag import refind
from sumtag.store import _SCHEMA_SQL


def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = refind.main(argv)
    return code, out.getvalue(), err.getvalue()


def _make_db(path: str, rows: dict[str, list[tuple]]) -> None:
    """Create a sumtag database; rows maps mountpoint path -> a list of
    (rel_path,) or (rel_path, mode) tuples."""
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA_SQL)
    for mount, files in rows.items():
        conn.execute("INSERT INTO mountpoints(path) VALUES (?)", (mount,))
        mp_id = conn.execute("SELECT id FROM mountpoints WHERE path = ?",
                             (mount,)).fetchone()[0]
        for spec in files:
            mode = spec[1] if len(spec) > 1 else None
            conn.execute(
                "INSERT INTO files (mountpoint_id, rel_path, inode, algo, "
                "digest, file_mtime, hashed_at, run_started_at, version, mode) "
                "VALUES (?, ?, 1, 'xxh3', 'd', 't', 't', 't', '0.1.0', ?)",
                (mp_id, spec[0], mode))
    conn.commit()
    conn.close()


class RefindTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.db = os.path.join(self.tmp, "db.sqlite")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_matches_file_basenames_only(self) -> None:
        _make_db(self.db, {"/Volumes/tank1": [
            ("src/linus.txt",), ("src/Linus-notes.md",), ("src/other.txt",),
            ("linusland/readme",)]})
        code, out, _ = _run(["--database", self.db, "[Ll]inus"])
        self.assertEqual(code, 0)
        # linusland/readme is not reported: only its directory matches.
        self.assertEqual(out.splitlines(), [
            "/Volumes/tank1/linusland/",
            "/Volumes/tank1/src/Linus-notes.md",  # casefolded: '-' < '.'
            "/Volumes/tank1/src/linus.txt",
        ])

    def test_derived_directory_reported_once(self) -> None:
        _make_db(self.db, {"/Volumes/tank1": [
            ("torvalds/a",), ("torvalds/b",), ("torvalds/sub/c",)]})
        code, out, _ = _run(["--database", self.db, "torvalds"])
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["/Volumes/tank1/torvalds/"])

    def test_ancestors_above_the_mount_are_directories_too(self) -> None:
        _make_db(self.db, {"/Volumes/tank1": [("a/f",)]})
        code, out, _ = _run(["--database", self.db, "^tank"])
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["/Volumes/tank1/"])

    def test_ignore_case(self) -> None:
        _make_db(self.db, {"/Volumes/tank1": [("LINUS",), ("bob",)]})
        self.assertEqual(_run(["--database", self.db, "linus"])[0], 1)
        code, out, _ = _run(["--database", self.db, "-i", "linus"])
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["/Volumes/tank1/LINUS"])

    def test_sorted_case_insensitively_across_mountpoints(self) -> None:
        _make_db(self.db, {
            "/Volumes/tank2": [("Zeta.x",)],
            "/Volumes/tank1": [("beta.x",), ("Alpha.x",)]})
        code, out, _ = _run(["--database", self.db, r"\.x$"])
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [
            "/Volumes/tank1/Alpha.x", "/Volumes/tank1/beta.x",
            "/Volumes/tank2/Zeta.x"])

    def test_firmlink_rel_path_recomposes(self) -> None:
        # The escaping form stamping records for a firmlinked macOS path.
        _make_db(self.db, {"/System/Volumes/Data": [
            ("../../../Users/x/linus.txt",)]})
        code, out, _ = _run(["--database", self.db, "linus"])
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["/Users/x/linus.txt"])

    def test_root_mount_and_unnormalized_paths(self) -> None:
        # The fast path concatenates; these are the shapes it must still
        # normalize: a / mount (no '//'), './' and '..' components, a
        # doubled slash, a trailing-slash mount, and hidden names (which
        # take the normpath branch harmlessly).
        _make_db(self.db, {
            "/": [("home/linus/a",)],
            "/Volumes/tank1/": [("x/./linus.c",), ("y//linus.h",),
                                ("z/../linus.o",), ("q/.linusrc",)]})
        code, out, _ = _run(["--database", self.db, "linus"])
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [
            "/home/linus/",
            "/Volumes/tank1/linus.o",
            "/Volumes/tank1/q/.linusrc",
            "/Volumes/tank1/x/linus.c",
            "/Volumes/tank1/y/linus.h"])

    def test_root_is_never_reported(self) -> None:
        # A pattern matching the empty string matches every name; / itself
        # (whose name is empty) must still never appear.
        _make_db(self.db, {"/": [("a",)], "//": [("b/c",)]})
        code, out, _ = _run(["--database", self.db, "^$|a|b|c"])
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["/a", "/b/", "/b/c"])

    def test_offline_indicator_falls_back_to_stored_mode(self) -> None:
        _make_db(self.db, {"/Volumes/tank1": [
            ("bin/run-linus", stat.S_IFREG | 0o755),
            ("doc/linus.txt", stat.S_IFREG | 0o644),
            ("doc/linus.md",)]})
        code, out, _ = _run(["--database", self.db, "linus"])
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [
            "/Volumes/tank1/bin/run-linus*",
            "/Volumes/tank1/doc/linus.md",
            "/Volumes/tank1/doc/linus.txt"])

    def test_live_indicators(self) -> None:
        root = os.path.join(self.tmp, "vol")
        os.makedirs(os.path.join(root, "linusdir"))
        for name, perms in (("linus.sh", 0o755), ("linus.txt", 0o644)):
            p = os.path.join(root, "linusdir", name)
            with open(p, "w"):
                pass
            os.chmod(p, perms)
        # A stamped path that has since become a symlink: lstat tells the
        # truth about what is there now, ahead of the stored mode.
        os.symlink("linus.txt", os.path.join(root, "linusdir", "linus.lnk"))
        _make_db(self.db, {root: [
            ("linusdir/linus.sh",), ("linusdir/linus.txt",),
            ("linusdir/linus.lnk", stat.S_IFREG | 0o644)]})
        code, out, _ = _run(["--database", self.db, "linus"])
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [
            f"{root}/linusdir/",
            f"{root}/linusdir/linus.lnk@",
            f"{root}/linusdir/linus.sh*",
            f"{root}/linusdir/linus.txt"])

    def test_plain_omits_indicators(self) -> None:
        root = os.path.join(self.tmp, "vol")
        os.makedirs(os.path.join(root, "linusdir"))
        p = os.path.join(root, "linusdir", "linus.sh")
        with open(p, "w"):
            pass
        os.chmod(p, 0o755)
        os.symlink("linus.sh", os.path.join(root, "linusdir", "linus.lnk"))
        _make_db(self.db, {
            root: [("linusdir/linus.sh",), ("linusdir/linus.lnk",)],
            # Offline: the stored-mode fallback is suppressed too.
            "/Volumes/tank1": [("bin/run-linus", stat.S_IFREG | 0o755)]})
        for flag in ("-p", "--plain"):
            code, out, _ = _run(["--database", self.db, flag, "linus"])
            self.assertEqual(code, 0)
            self.assertEqual(out.splitlines(), sorted([
                f"{root}/linusdir",
                f"{root}/linusdir/linus.lnk",
                f"{root}/linusdir/linus.sh",
                "/Volumes/tank1/bin/run-linus"],
                key=lambda s: (s.casefold(), s)))

    def test_multiple_databases_merge_into_one_sorted_list(self) -> None:
        db2 = os.path.join(self.tmp, "db2.sqlite")
        _make_db(self.db, {"/Volumes/tank1": [("linus/b",), ("zz-linus",)]})
        _make_db(db2, {"/Volumes/tank2": [("Linus.txt",)],
                       # Same path as db's: printed once.
                       "/Volumes/tank1": [("linus/a",)]})
        code, out, _ = _run(["--database", self.db, "--database", db2,
                             "[Ll]inus"])
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [
            "/Volumes/tank1/linus/",
            "/Volumes/tank1/zz-linus",
            "/Volumes/tank2/Linus.txt"])

    def test_file_row_beats_derived_directory_across_databases(self) -> None:
        db2 = os.path.join(self.tmp, "db2.sqlite")
        _make_db(self.db, {"/Volumes/tank1": [("linus/a",)]})
        _make_db(db2, {"/Volumes/tank1": [("linus",)]})
        for order in ([self.db, db2], [db2, self.db]):
            argv = [a for db in order for a in ("--database", db)]
            code, out, _ = _run(argv + ["linus"])
            self.assertEqual(code, 0)
            self.assertEqual(out.splitlines(), ["/Volumes/tank1/linus"])

    def test_one_bad_database_means_no_output(self) -> None:
        _make_db(self.db, {"/Volumes/tank1": [("linus",)]})
        missing = os.path.join(self.tmp, "missing.sqlite")
        for argv in (["--database", self.db, "--database", missing],
                     ["--database", missing, "--database", self.db]):
            code, out, err = _run(argv + ["linus"])
            self.assertEqual(code, 2)
            self.assertEqual(out, "")
            self.assertIn("no such database", err)
        self.assertFalse(os.path.exists(missing))

    def test_non_database_file_exits_2(self) -> None:
        junk = os.path.join(self.tmp, "junk.sqlite")
        with open(junk, "w") as f:
            f.write("not a database at all, just text " * 10)
        _make_db(self.db, {"/Volumes/tank1": [("linus",)]})
        code, out, err = _run(["--database", self.db, "--database", junk,
                               "linus"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn(junk, err)

    def _tiny_chunks(self) -> contextlib.ExitStack:
        """Force the parallel path on a tiny corpus: 3-rowid chunks, no
        size threshold. Chunking happens in the parent, so patching the
        parent's module is enough even under forkserver."""
        stack = contextlib.ExitStack()
        stack.enter_context(unittest.mock.patch.object(refind, "CHUNK_ROWS", 3))
        stack.enter_context(
            unittest.mock.patch.object(refind, "PARALLEL_MIN_ROWS", 0))
        return stack

    def test_parallel_matches_serial(self) -> None:
        db2 = os.path.join(self.tmp, "db2.sqlite")
        # Directories spanning chunk boundaries, a file row in one database
        # shadowing a derived directory in the other (both orders), and the
        # same path in two databases.
        _make_db(self.db, {"/Volumes/tank1": [
            (f"linus/d{i}/linus-{i}",) for i in range(10)] + [
            ("shadow/linus/x",), ("both/linus.c",)]})
        _make_db(db2, {"/Volumes/tank1": [
            ("shadow/linus", stat.S_IFREG | 0o755), ("both/linus.c",),
            ("z/linus/q",)]})
        for order in ([self.db, db2], [db2, self.db]):
            argv = [a for db in order for a in ("--database", db)]
            serial = _run(argv + ["--jobs", "1", "linus"])
            with self._tiny_chunks(), unittest.mock.patch.object(
                    refind, "_search_parallel",
                    wraps=refind._search_parallel) as spy:
                parallel = _run(argv + ["--jobs", "3", "linus"])
            spy.assert_called_once()  # the workers really ran
            self.assertGreater(len(spy.call_args.args[0]), 3)  # many chunks
            self.assertEqual(serial[0], 0)
            self.assertEqual(parallel, serial)
            self.assertIn("/Volumes/tank1/shadow/linus*", serial[1])

    def test_parallel_no_match_and_empty_database(self) -> None:
        empty = os.path.join(self.tmp, "empty.sqlite")
        _make_db(empty, {})
        _make_db(self.db, {"/Volumes/tank1": [(f"f{i}",) for i in range(7)]})
        with self._tiny_chunks():
            self.assertEqual(
                _run(["--database", empty, "--database", self.db,
                      "--jobs", "2", "zzz"]), (1, "", ""))

    def test_jobs_must_be_positive(self) -> None:
        _make_db(self.db, {"/Volumes/tank1": [("a",)]})
        with self.assertRaises(SystemExit) as cm, \
                contextlib.redirect_stderr(io.StringIO()):
            refind.main(["--database", self.db, "--jobs", "0", "a"])
        self.assertEqual(cm.exception.code, 2)

    def test_no_match_exits_1(self) -> None:
        _make_db(self.db, {"/Volumes/tank1": [("a",)]})
        self.assertEqual(_run(["--database", self.db, "zzz"]), (1, "", ""))

    def test_bad_regex_exits_2(self) -> None:
        _make_db(self.db, {"/Volumes/tank1": [("a",)]})
        code, out, err = _run(["--database", self.db, "[unclosed"])
        self.assertEqual(code, 2)
        self.assertIn("bad regex", err)

    def test_missing_database_exits_2_and_is_not_created(self) -> None:
        code, _, err = _run(["--database", self.db, "x"])
        self.assertEqual(code, 2)
        self.assertIn("no such database", err)
        self.assertFalse(os.path.exists(self.db))

    def test_non_sumtag_database_exits_2(self) -> None:
        sqlite3.connect(self.db).close()
        code, _, err = _run(["--database", self.db, "x"])
        self.assertEqual(code, 2)
        self.assertIn("not a sumtag database", err)


if __name__ == "__main__":
    unittest.main()
