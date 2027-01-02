"""Tests for query, the subcommand query program (sumtag.query).

Databases are built row by row (no filesystem scan), which is also what
query itself relies on: it answers from the database alone.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from sumtag import query
from sumtag.store import _SCHEMA_SQL


def setUpModule():
    # Never read the developer's own ~/.queryrc: it could change any
    # output order. Tests that want an rc file set QUERYRC themselves.
    patcher = mock.patch.dict(os.environ, {"QUERYRC": ""})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = query.main(argv)
        except SystemExit as e:  # argparse usage errors
            code = e.code
    return code, out.getvalue(), err.getvalue()


def _make_db(path: str, rows: dict[str, list[tuple[str, int | None]]]) -> None:
    """Create a sumtag database; rows maps mountpoint path -> a list of
    (rel_path, size) tuples, size None meaning not recorded."""
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA_SQL)
    for mount, files in rows.items():
        conn.execute("INSERT INTO mountpoints(path) VALUES (?)", (mount,))
        mp_id = conn.execute("SELECT id FROM mountpoints WHERE path = ?",
                             (mount,)).fetchone()[0]
        for rel, size in files:
            conn.execute(
                "INSERT INTO files (mountpoint_id, rel_path, inode, algo, "
                "digest, file_mtime, hashed_at, run_started_at, version, size) "
                "VALUES (?, ?, 1, 'xxh3', 'd', 't', 't', 't', '0.1.0', ?)",
                (mp_id, rel, size))
    conn.commit()
    conn.close()


def _cols(out: str) -> list[tuple[str, int, str]]:
    """Parse output lines into (human, bytes, path)."""
    rows = []
    for line in out.splitlines():
        human, nbytes, path = line.split(None, 2)
        rows.append((human, int(nbytes), path))
    return rows


class DuHumanTests(unittest.TestCase):
    """du_human against values GNU `du -h --apparent-size` (coreutils 9.7)
    printed on real files, 2027-01-01 -- including the round-up and the
    carry into the next unit at 1024 (where uutils du, Ubuntu's default,
    differs: it prints 1048575 as 1024K)."""

    GNU = {0: "0", 1: "1", 999: "999", 1000: "1000", 1023: "1023",
           1024: "1.0K", 1025: "1.1K", 1536: "1.5K", 9216: "9.0K",
           10239: "10K", 10240: "10K", 10241: "11K", 102400: "100K",
           1048063: "1.0M", 1048575: "1.0M", 1048576: "1.0M",
           1048577: "1.1M", 1572864: "1.5M", 10485759: "10M",
           1073741824: "1.0G", 1610612736: "1.5G", 1099511627776: "1.0T"}

    def test_matches_gnu_du(self):
        for n, want in self.GNU.items():
            self.assertEqual(query.du_human(n), want, n)

    def test_matches_live_gnu_du_when_available(self):
        # Cross-check more sizes against a real GNU du -- `gnudu` where
        # uutils owns the `du` name (Ubuntu 25.10+), else `du` if it is
        # GNU. Sparse files, so nothing is actually written.
        gnu = None
        for cmd in ("gnudu", "du"):
            try:
                v = subprocess.run([cmd, "--version"], capture_output=True,
                                   text=True).stdout
            except OSError:
                continue
            if "GNU" in v:
                gnu = cmd
                break
        if gnu is None:
            self.skipTest("no GNU du")
        with tempfile.TemporaryDirectory() as d:
            for n in (2047, 2048, 2049, 10 * 1024 - 1, 1024**2 - 1,
                      1023 * 1024 + 1, 5 * 1024**2 + 1, 1024**3 - 1,
                      999 * 1024**3, 1024**4 - 1, 3 * 1024**5):
                p = os.path.join(d, str(n))
                with open(p, "wb") as f:
                    f.truncate(n)
                got = subprocess.run([gnu, "-h", "--apparent-size", p],
                                     capture_output=True, text=True).stdout
                self.assertEqual(query.du_human(n), got.split("\t")[0], n)


class DuTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = os.path.join(self._tmp.name, "db.sqlite")

    def du(self, *argv: str, dbs=None) -> tuple[int, str, str]:
        args = []
        for db in dbs or (self.db,):
            args += ["--database", db]
        return _run(args + ["du", *argv])

    def test_directory_lists_children_then_itself(self):
        _make_db(self.db, {"/tank": [
            ("photos/a.jpg", 1000), ("photos/b.jpg", 2000),
            ("photos/2024/c.jpg", 4096), ("photos/2024/deep/d.jpg", 1024),
            ("photos/Zebra.txt", 5), ("other/x", 7)]})
        code, out, err = self.du("/tank/photos")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(_cols(out), [
            ("5.0K", 5120, "/tank/photos/2024"),   # recursive sum
            ("1000", 1000, "/tank/photos/a.jpg"),
            ("2.0K", 2000, "/tank/photos/b.jpg"),
            ("5", 5, "/tank/photos/Zebra.txt"),     # case-insensitive order
            ("8.0K", 8125, "/tank/photos"),        # the total, last
        ])

    def test_columns_are_aligned(self):
        _make_db(self.db, {"/tank": [("d/a", 5), ("d/b", 1536000)]})
        _, out, _ = self.du("/tank/d")
        self.assertEqual(out.splitlines(), [
            "   5        5  /tank/d/a",
            "1.5M  1536000  /tank/d/b",
            "1.5M  1536005  /tank/d",
        ])

    def test_file_prints_one_line(self):
        _make_db(self.db, {"/tank": [("d/a.bin", 1048576), ("d/b", 1)]})
        code, out, _ = self.du("/tank/d/a.bin")
        self.assertEqual(code, 0)
        self.assertEqual(_cols(out), [("1.0M", 1048576, "/tank/d/a.bin")])

    def test_sort_size_largest_first_path_still_last(self):
        _make_db(self.db, {"/tank": [
            ("d/small", 1), ("d/big", 900), ("d/mid/x", 50), ("d/tie-b", 50),
            ("d/Tie-a", 50)]})
        _, out, _ = self.du("--sort", "size", "/tank/d")
        self.assertEqual([p for _, _, p in _cols(out)], [
            "/tank/d/big", "/tank/d/mid", "/tank/d/Tie-a", "/tank/d/tie-b",
            "/tank/d/small", "/tank/d"])

    def test_bad_sort_key_is_a_usage_error(self):
        _make_db(self.db, {"/tank": [("d/a", 1)]})
        code, _, err = self.du("--sort", "mtime", "/tank/d")
        self.assertEqual(code, 2)
        self.assertIn("invalid choice", err)

    def test_mount_point_itself(self):
        _make_db(self.db, {"/tank": [("a", 1), ("d/b", 2), ("d/c", 3)]})
        _, out, _ = self.du("/tank")
        self.assertEqual(_cols(out), [
            ("1", 1, "/tank/a"), ("5", 5, "/tank/d"), ("6", 6, "/tank")])

    def test_path_above_the_mount_point(self):
        _make_db(self.db, {"/Volumes/tank1": [("a", 10), ("d/b", 20)],
                           "/Volumes/tank2": [("c", 5)]})
        _, out, _ = self.du("/Volumes")
        self.assertEqual(_cols(out), [
            ("30", 30, "/Volumes/tank1"), ("5", 5, "/Volumes/tank2"),
            ("35", 35, "/Volumes")])

    def test_root_mount_and_root_path(self):
        _make_db(self.db, {"/": [("etc/hosts", 100), ("bin/sh", 200)]})
        _, out, _ = self.du("/")
        self.assertEqual(_cols(out), [
            ("200", 200, "/bin"), ("100", 100, "/etc"), ("300", 300, "/")])

    def test_firmlink_form_lands_where_the_user_knows_it(self):
        # macOS: a file under /Users is recorded relative to the Data
        # volume as an escaping ../../../Users/... path.
        _make_db(self.db, {"/System/Volumes/Data": [
            ("../../../Users/jim/a.txt", 3),
            ("../../../Users/jim/dev/b.txt", 4),
            ("private/var/log/x", 9)]})
        _, out, _ = self.du("/Users/jim")
        self.assertEqual(_cols(out), [
            ("3", 3, "/Users/jim/a.txt"), ("4", 4, "/Users/jim/dev"),
            ("7", 7, "/Users/jim")])
        # ...and not under the Data volume's own tree.
        _, out, _ = self.du("/System/Volumes/Data")
        self.assertEqual(_cols(out), [
            ("9", 9, "/System/Volumes/Data/private"),
            ("9", 9, "/System/Volumes/Data")])

    def test_trailing_slash_and_dot_segments(self):
        _make_db(self.db, {"/tank": [("d/a", 1)]})
        _, out, _ = self.du("/tank/d/")
        self.assertEqual(_cols(out)[-1], ("1", 1, "/tank/d"))
        _, out2, _ = self.du("/tank/./x/../d")
        self.assertEqual(out, out2)

    def test_similar_prefix_is_not_a_child(self):
        # /tank/d must not swallow /tank/d2 or /tank/d.old.
        _make_db(self.db, {"/tank": [("d/a", 1), ("d2/b", 10),
                                     ("d.old/c", 100)]})
        _, out, _ = self.du("/tank/d")
        self.assertEqual(_cols(out), [("1", 1, "/tank/d/a"),
                                      ("1", 1, "/tank/d")])

    def test_some_sizes_missing(self):
        _make_db(self.db, {"/tank": [("d/a", 100), ("d/b", None)]})
        code, out, err = self.du("/tank/d")
        self.assertEqual(code, 0)
        self.assertEqual(_cols(out), [("100", 100, "/tank/d/a"),
                                      ("0", 0, "/tank/d/b"),
                                      ("100", 100, "/tank/d")])
        self.assertEqual(err, "query: /tank/d: some files have no size data\n")

    def test_no_sizes_at_all(self):
        _make_db(self.db, {"/tank": [("d/a", None), ("d/e/b", None),
                                     ("elsewhere", 5)]})
        code, out, err = self.du("/tank/d")
        self.assertEqual(code, 0)
        self.assertEqual(_cols(out), [("0", 0, "/tank/d/a"),
                                      ("0", 0, "/tank/d/e"),
                                      ("0", 0, "/tank/d")])
        self.assertEqual(err, "query: /tank/d: No size data available.\n")

    def test_unknown_path_exit_1_others_still_answered(self):
        _make_db(self.db, {"/tank": [("d/a", 1)]})
        code, out, err = self.du("/tank/nope", "/tank/d")
        self.assertEqual(code, 1)
        self.assertIn("query: /tank/nope: not in any database", err)
        self.assertEqual(_cols(out)[-1], ("1", 1, "/tank/d"))

    def test_relative_path_resolves_against_cwd(self):
        _make_db(self.db, {self._tmp.name: [("d/a", 42)]})
        cwd = os.getcwd()
        os.chdir(self._tmp.name)
        self.addCleanup(os.chdir, cwd)
        _, out, _ = self.du("d")
        self.assertEqual(_cols(out)[-1],
                         ("42", 42, os.path.join(self._tmp.name, "d")))

    # --- hidden children and -a ---------------------------------------------

    def _hidden_tree(self):
        _make_db(self.db, {"/tank": [
            ("d/visible.txt", 10), ("d/.DS_Store", 6), ("d/.git/HEAD", 20),
            ("d/.git/objects/x", 300), ("d/sub/.hidden-inside", 4000),
            ("d/sub/shown", 1)]})

    def test_hidden_children_unlisted_but_counted(self):
        self._hidden_tree()
        code, out, err = self.du("/tank/d")
        self.assertEqual(code, 0, err)
        self.assertEqual(_cols(out), [
            ("4.0K", 4001, "/tank/d/sub"),     # hidden file inside counts
            ("10", 10, "/tank/d/visible.txt"),
            ("4.3K", 4337, "/tank/d"),         # true total, hidden included
        ])

    def test_all_lists_hidden_children(self):
        self._hidden_tree()
        for flag in ("-a", "--all"):
            _, out, _ = self.du(flag, "/tank/d")
            self.assertEqual([p for _, _, p in _cols(out)], [
                "/tank/d/.DS_Store", "/tank/d/.git", "/tank/d/sub",
                "/tank/d/visible.txt", "/tank/d"])
            self.assertEqual(_cols(out)[-1][1], 4337)  # same total either way

    def test_all_with_sort_size(self):
        self._hidden_tree()
        _, out, _ = self.du("-a", "--sort", "size", "/tank/d")
        self.assertEqual([p for _, _, p in _cols(out)], [
            "/tank/d/sub", "/tank/d/.git", "/tank/d/visible.txt",
            "/tank/d/.DS_Store", "/tank/d"])

    def test_only_hidden_children_leaves_just_the_total(self):
        _make_db(self.db, {"/tank": [("d/.a", 5), ("d/.b/c", 7)]})
        _, out, _ = self.du("/tank/d")
        self.assertEqual(_cols(out), [("12", 12, "/tank/d")])

    def test_dot_named_path_given_explicitly_is_shown(self):
        _make_db(self.db, {"/tank": [(".config/app.ini", 3),
                                     (".config/.secret", 4)]})
        _, out, _ = self.du("/tank/.config")
        self.assertEqual(_cols(out), [("3", 3, "/tank/.config/app.ini"),
                                      ("7", 7, "/tank/.config")])
        _, out, _ = self.du("/tank/.config/.secret")  # a hidden file by name
        self.assertEqual(_cols(out), [("4", 4, "/tank/.config/.secret")])

    def test_missing_size_note_counts_hidden_files(self):
        # The note describes the total, and hidden files are in the total.
        _make_db(self.db, {"/tank": [("d/a", 1), ("d/.b", None)]})
        _, _, err = self.du("/tank/d")
        self.assertEqual(err, "query: /tank/d: some files have no size data\n")

    # --- several databases ------------------------------------------------

    def test_each_path_answered_by_the_database_that_knows_it(self):
        db2 = os.path.join(self._tmp.name, "db2.sqlite")
        _make_db(self.db, {"/tank1": [("d/a", 1)]})
        _make_db(db2, {"/tank2": [("e/b", 2)]})
        code, out, _ = self.du("/tank1/d", "/tank2/e", dbs=(self.db, db2))
        self.assertEqual(code, 0)
        self.assertEqual([p for _, _, p in _cols(out)], [
            "/tank1/d/a", "/tank1/d", "/tank2/e/b", "/tank2/e"])

    def test_path_known_to_two_databases_is_refused(self):
        db2 = os.path.join(self._tmp.name, "db2.sqlite")
        _make_db(self.db, {"/tank": [("d/a", 1)]})
        _make_db(db2, {"/tank": [("d/b", 2)]})
        code, out, err = self.du("/tank/d", dbs=(self.db, db2))
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("known to more than one database", err)
        self.assertIn("pass only one of them", err)

    def test_same_database_twice_is_refused(self):
        _make_db(self.db, {"/tank": [("d/a", 1)]})
        again = os.path.join(self._tmp.name, ".", "db.sqlite")
        code, out, err = self.du("/tank/d", dbs=(self.db, again))
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("same database as", err)

    # --- errors -------------------------------------------------------------

    def test_missing_database_not_created(self):
        code, out, err = self.du("/tank")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("no such database", err)
        self.assertFalse(os.path.exists(self.db))

    def test_non_sumtag_database(self):
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE t (x)")
        conn.close()
        code, _, err = self.du("/tank")
        self.assertEqual(code, 2)
        self.assertIn("not a sumtag database", err)

    def test_not_a_database_file(self):
        with open(self.db, "w") as f:
            f.write("not sqlite\n" * 100)
        code, _, err = self.du("/tank")
        self.assertEqual(code, 2)
        self.assertIn("file is not a database", err)

    def test_subcommand_required(self):
        _make_db(self.db, {"/tank": [("d/a", 1)]})
        code, _, err = _run(["--database", self.db])
        self.assertEqual(code, 2)
        self.assertIn("COMMAND", err)

    def test_database_required(self):
        code, _, err = _run(["du", "/tank"])
        self.assertEqual(code, 2)
        self.assertIn("--database", err)

    def test_database_goes_before_the_subcommand(self):
        # --database is query's option, not du's (moved 2027-01-01).
        # argparse checks query's own required --database first; the usage
        # line it prints shows where the option goes.
        _make_db(self.db, {"/tank": [("d/a", 1)]})
        code, out, err = _run(["du", "--database", self.db, "/tank/d"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("usage: query [-h] --database DB [-i] COMMAND", err)
        self.assertIn("required: --database", err)
        # Given in both places, du's copy is rejected outright.
        code, out, err = _run(["--database", self.db, "du", "--database",
                               self.db, "/tank/d"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("unrecognized arguments: --database", err)

    def test_databases_checked_before_the_subcommand_runs(self):
        with mock.patch.object(query, "_du") as du:
            code, _, err = self.du("/tank")  # self.db does not exist
        self.assertEqual(code, 2)
        self.assertIn("no such database", err)
        du.assert_not_called()


class InteractiveTests(unittest.TestCase):
    """query -i: subcommands read from a prompt (here, from piped input --
    not a terminal, so no prompts print; the terminal path is exercised by
    hand through a pty)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = os.path.join(self._tmp.name, "db.sqlite")
        _make_db(self.db, {"/tank": [("d/a", 1), ("d/b", 2048),
                                     ("My Photos/p.jpg", 5)]})

    def session(self, *lines: str) -> tuple[int, str, str]:
        stdin = io.StringIO("".join(line + "\n" for line in lines))
        with mock.patch.object(sys, "stdin", stdin):
            return _run(["--database", self.db, "-i"])

    def test_runs_commands_in_order_without_prompts(self):
        code, out, err = self.session("du /tank/d", "du --sort size /tank/d")
        self.assertEqual(code, 0, err)
        self.assertNotIn("> ", out)
        self.assertEqual([p for _, _, p in _cols(out)], [
            "/tank/d/a", "/tank/d/b", "/tank/d",
            "/tank/d/b", "/tank/d/a", "/tank/d"])

    def test_options_after_the_path(self):
        _, out, _ = self.session("du /tank/d --sort size -a")
        self.assertEqual([p for _, _, p in _cols(out)],
                         ["/tank/d/b", "/tank/d/a", "/tank/d"])

    def test_exit_and_quit_end_the_session(self):
        for word in ("exit", "quit"):
            code, out, _ = self.session("du /tank/d", word, "du /tank")
            self.assertEqual(code, 0)
            self.assertNotIn("/tank/My Photos", out)  # never ran

    def test_mistakes_return_to_the_prompt(self):
        code, out, err = self.session(
            "du --sort mtime /tank/d",    # bad option value
            "du --bogus /tank/d",         # unknown option
            "frob",                       # no such subcommand
            'du "/tank/d',                # unclosed quote
            "du /nope",                   # in no database
            "du /tank/d")                 # ...and the session carries on
        self.assertEqual(code, 0)         # a session exits 0 regardless
        self.assertIn("invalid choice: 'mtime'", err)
        self.assertIn("du: error: unrecognized arguments: --bogus", err)
        self.assertIn("no such command: frob (try help)", err)
        self.assertIn("No closing quotation", err)
        self.assertIn("/nope: not in any database", err)
        self.assertEqual(_cols(out)[-1], ("2.1K", 2049, "/tank/d"))
        self.assertIn("usage: du ", err)  # usage reads as typed at the prompt

    def test_quotes_split_like_the_shell(self):
        _, out, err = self.session('du "/tank/My Photos"')
        self.assertEqual(err, "")
        self.assertEqual(_cols(out)[-1], ("5", 5, "/tank/My Photos"))

    def test_blank_lines_and_comments_are_ignored(self):
        code, out, err = self.session("", "   ", "# a note", "du /tank/d")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(_cols(out)[-1][2], "/tank/d")

    def test_help(self):
        _, out, _ = self.session("help")
        self.assertIn("du", out)
        self.assertIn("sizes of a path and its immediate children", out)
        self.assertIn("exit, quit", out)
        _, out, _ = self.session("help du")
        self.assertIn("usage: du [-h] [-a] [--sort {name,size}] [PATH ...]", out)
        _, out, _ = self.session("du -h", "du /tank/d")  # -h does not exit
        self.assertIn("usage: du", out)
        self.assertEqual(_cols(out.rstrip().splitlines()[-1])[-1][2], "/tank/d")
        _, _, err = self.session("help frob")
        self.assertIn("no such command: frob", err)

    def test_ctrl_c_mid_command_returns_to_the_prompt(self):
        # A real interrupt: the progress hook raising is exactly what a
        # pending Ctrl-C does there, and SQLite aborts with SQLITE_INTERRUPT.
        calls = []

        def interrupt():
            calls.append(1)
            if len(calls) == 1:
                raise KeyboardInterrupt
            return 0

        # (probe stubbed: the session's start-up lookup must not take the
        # one interrupt meant for the first du.)
        with mock.patch.object(query, "_let_signals_in", interrupt), \
                mock.patch.object(query, "PROGRESS_OPS", 1), \
                mock.patch.object(query, "probe", return_value=(False, True)):
            code, out, err = self.session("du /tank/d", "du /tank/d")
        self.assertEqual(code, 0)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("interrupted", err)      # no raw SQLite error
        self.assertEqual(len(_cols(out)), 3)      # only the second ran

    def test_ctrl_c_while_finding_the_start_directory_exits_130(self):
        with mock.patch.object(query, "_let_signals_in",
                               mock.Mock(side_effect=KeyboardInterrupt)), \
                mock.patch.object(query, "PROGRESS_OPS", 1):
            code, out, err = self.session("pwd")
        self.assertEqual((code, out), (130, ""))
        self.assertNotIn("Traceback", err)

    def test_ctrl_c_during_cd_returns_to_the_prompt(self):
        # How a Ctrl-C noticed mid-lookup surfaces: SQLite's interrupt error.
        interrupted = sqlite3.OperationalError("interrupted")
        interrupted.sqlite_errorname = "SQLITE_INTERRUPT"
        real_probe, calls = query.probe, []

        def probe(conn, target):
            calls.append(target)
            if target == "/tank/d" and calls.count(target) == 1:
                raise interrupted
            return real_probe(conn, target)

        with mock.patch.object(query, "probe", probe):
            code, out, err = self.session("cd /tank/d", "cd /tank/d", "pwd")
        self.assertEqual(code, 0)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("interrupted", err)
        self.assertEqual(out, "/tank/d\n")  # the second cd went through

    def test_one_shot_ctrl_c_mid_query_exits_130(self):
        with mock.patch.object(query, "_let_signals_in",
                               mock.Mock(side_effect=KeyboardInterrupt)), \
                mock.patch.object(query, "PROGRESS_OPS", 1):
            code, out, err = _run(["--database", self.db, "du", "/tank/d"])
        self.assertEqual(code, 130)
        self.assertEqual(out, "")
        self.assertNotIn("Traceback", err)

    def test_interactive_with_a_subcommand_is_an_error(self):
        code, out, err = _run(["--database", self.db, "-i", "du", "/tank"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("-i/--interactive takes no subcommand", err)

    def test_neither_interactive_nor_a_subcommand_is_an_error(self):
        code, _, err = _run(["--database", self.db])
        self.assertEqual(code, 2)
        self.assertIn("required: COMMAND (or -i", err)

    def test_bad_database_stops_before_any_prompt(self):
        stdin = io.StringIO("du /tank\n")
        with mock.patch.object(sys, "stdin", stdin):
            code, out, err = _run(["--database", self.db + ".missing", "-i"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("no such database", err)


def _tree_db(path: str) -> None:
    """A database for navigation and completion: one ordinary mount, one
    mount below a directory it shares with nothing else (/Volumes), and a
    macOS firmlink mount whose rows all escape it (landing in /Users)."""
    _make_db(path, {
        "/tank": [("d/a", 1), ("d/b", 2048), ("d/sub/x", 3),
                  ("d/.hidden", 1), ("d/.git/HEAD", 1), ("d.txt", 7),
                  ("docs/readme", 2), ("My Photos/p.jpg", 5),
                  ("..odd/f", 4)],
        "/Volumes/tank2": [("f/g", 1)],
        "/System/Volumes/Data": [("../../../Users/jim/notes.txt", 9)],
    })


class LookupTests(unittest.TestCase):
    """probe() and child_names(), the cheap lookups behind cd and Tab, must
    agree with answer(), which du uses -- checked exhaustively over a
    deliberately awkward random tree."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = os.path.join(self._tmp.name, "db.sqlite")

    def test_agree_with_answer_on_a_random_tree(self):
        import random
        rng = random.Random(20270101)
        # Names chosen to collide in sort order around '/': "a" < "a.b" <
        # "a/..." < "a0", plus "..x" (two dots, not escaping) and spaces.
        parts = ["a", "a.b", "a0", "a b", "..x", ".h", "B", "é", "z"]
        files: set[str] = set()
        for _ in range(400):
            files.add("/".join(rng.choice(parts)
                               for _ in range(rng.randint(1, 4))))
        dirs = {f.rsplit("/", 1)[0] for f in files if "/" in f}
        dirs |= {d.rsplit("/", i)[0] for d in set(dirs)
                 for i in range(1, d.count("/") + 1)}
        files -= dirs  # a path cannot be both, as on a real filesystem
        escaping = ["../../../Users/u/" + f for f in sorted(files)[:40]]
        _make_db(self.db, {
            "/m": [(f, 1) for f in sorted(files)],
            "/System/Volumes/Data": [(e, 1) for e in escaping],
            "/Volumes/v": [("k", 1)]})
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        targets = {"/", "/m", "/Users", "/Users/u", "/Volumes", "/System",
                   "/nope", "/m/nope"}
        targets |= {"/m/" + p for p in files | dirs}
        targets |= {"/Users/u/" + p for p in files | dirs}
        for t in sorted(targets):
            ans = query.answer(conn, t)
            self.assertEqual(
                query.probe(conn, t),
                (ans.file is not None, bool(ans.children)), t)
            self.assertEqual(
                query.child_names(conn, t),
                {n: c.is_dir for n, c in ans.children.items()}, t)
            for start in ("a", "a.", ".", "..", "é", "zz"):
                self.assertEqual(
                    query.child_names(conn, t, start),
                    {n: c.is_dir for n, c in ans.children.items()
                     if n.startswith(start)}, (t, start))

    def test_two_dot_names_are_not_escaping(self):
        # A child named "..odd" once read as leaving the mount (its relpath
        # starts with ".."), so du could not see it.
        _tree_db(self.db)
        code, out, _ = _run(["--database", self.db, "du", "/tank/..odd"])
        self.assertEqual(code, 0)
        self.assertEqual(_cols(out), [("4", 4, "/tank/..odd/f"),
                                      ("4", 4, "/tank/..odd")])


class NavigationTests(unittest.TestCase):
    """cd, pushd, popd, dirs, pwd/cwd: a current directory inside the
    databases, at the prompt only."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = os.path.join(self._tmp.name, "db.sqlite")
        _tree_db(self.db)

    def session(self, *lines: str, start: str = "/elsewhere"):
        stdin = io.StringIO("".join(line + "\n" for line in lines))
        with mock.patch.object(sys, "stdin", stdin), \
                mock.patch.object(os, "getcwd", return_value=start):
            return _run(["--database", self.db, "-i"])

    def test_starts_where_query_was_run_if_a_database_knows_it(self):
        self.assertEqual(self.session("pwd", start="/tank/d")[1],
                         "/tank/d\n")

    def test_otherwise_starts_at_root(self):
        self.assertEqual(self.session("pwd", start="/elsewhere")[1], "/\n")
        self.assertEqual(self.session("pwd", start="/tank/d/a")[1], "/\n")
        with mock.patch.object(os, "getcwd", side_effect=FileNotFoundError):
            conn = sqlite3.connect(self.db)
            self.addCleanup(conn.close)
            self.assertEqual(query.Session([("db", conn)]).cwd, "/")

    def test_prompt_shows_the_directory(self):
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        with mock.patch.object(os, "getcwd", return_value="/tank/d"):
            self.assertEqual(query.Session([("db", conn)]).prompt(),
                             "/tank/d > ")
        with mock.patch.object(os, "getcwd", return_value="/x"):
            self.assertEqual(query.Session([("db", conn)]).prompt(), "/ > ")

    def test_cd_relative_absolute_and_dotdot(self):
        code, out, err = self.session(
            "cd tank", "pwd", "cd d/sub", "pwd", "cd ../..", "pwd",
            "cd /Volumes", "cwd", "cd /Users/jim", "pwd", "cd ../../..",
            "pwd")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.split(), [
            "/tank", "/tank/d/sub", "/tank", "/Volumes", "/Users/jim", "/"])

    def test_cd_refuses_files_and_unknown_paths(self):
        _, out, err = self.session("cd /tank/d", "cd a", "cd nowhere",
                                   "pwd")
        self.assertIn("query: cd: a: not a directory", err)
        self.assertIn("query: cd: nowhere: not in any database", err)
        self.assertEqual(out, "/tank/d\n")  # stayed put

    def test_cd_alone_returns_to_the_start_and_dash_to_the_previous(self):
        _, out, err = self.session("cd -", "cd /tank/docs", "cd /tank/d",
                                   "cd -", "cd -", "cd", "pwd",
                                   start="/tank")
        self.assertIn("query: cd: no previous directory", err)
        self.assertEqual(out.split(), ["/tank/docs", "/tank/d", "/tank"])

    def test_pushd_popd_dirs(self):
        _, out, err = self.session(
            "popd", "pushd", "pushd /tank/d", "pushd ../docs", "dirs",
            "pushd", "popd", "popd", "popd", "pushd /nope", "dirs",
            start="/tank")
        self.assertIn("query: popd: directory stack empty", err)
        self.assertIn("query: pushd: no other directory", err)
        self.assertIn("query: pushd: /nope: not in any database", err)
        self.assertEqual(out.splitlines(), [
            "/tank/d /tank",                    # pushd /tank/d
            "/tank/docs /tank/d /tank",         # pushd ../docs
            "/tank/docs /tank/d /tank",         # dirs
            "/tank/d /tank/docs /tank",         # pushd (swap)
            "/tank/docs /tank",                 # popd
            "/tank",                            # popd
            "/tank",                            # dirs, after the refusals
        ])

    def test_du_defaults_to_and_resolves_against_the_directory(self):
        _, out, err = self.session("cd /tank/d", "du", "du sub ../docs")
        self.assertEqual(err, "")
        self.assertEqual([p for _, _, p in _cols(out)], [
            "/tank/d/a", "/tank/d/b", "/tank/d/sub", "/tank/d",
            "/tank/d/sub/x", "/tank/d/sub",
            "/tank/docs/readme", "/tank/docs"])

    def test_du_usage_at_the_prompt_has_an_optional_path(self):
        _, _, err = self.session("du --bogus")
        self.assertIn("usage: du [-h] [-a] [--sort {name,size}] [PATH ...]", err)

    def test_extra_arguments_are_refused(self):
        _, _, err = self.session("cd /tank /tank/d", "pwd x")
        self.assertIn("usage: cd [-h] [DIR]", err)
        self.assertIn("unrecognized arguments: /tank/d", err)
        self.assertIn("unrecognized arguments: x", err)

    def test_help_lists_navigation(self):
        _, out, _ = self.session("help")
        for name in ("cd", "pushd", "popd", "dirs", "pwd"):
            self.assertIn(f"  {name} ", out)
        self.assertIn("(also: cwd)", out)

    def test_navigation_is_prompt_only(self):
        code, out, err = _run(["--database", self.db, "cd", "/tank"])
        self.assertEqual((code, out), (2, ""))
        self.assertIn("invalid choice: 'cd'", err)


class CompletionTests(unittest.TestCase):
    """Tab completion at the prompt: commands, options, option values, and
    paths from the database. Each result is what replaces readline's
    ``text`` (the line's tail after its last space): the finished word,
    escaped the way it was being typed, then a space or a '/'."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        db = os.path.join(self._tmp.name, "db.sqlite")
        _tree_db(db)
        self.conn = sqlite3.connect(db)
        self.addCleanup(self.conn.close)
        _, self.subs = query._prompt_parser()
        with mock.patch.object(os, "getcwd", return_value="/tank"):
            self.session = query.Session([("db", self.conn)])

    def c(self, line: str) -> list[str]:
        text = line[max(line.rfind(c) for c in " \t\n") + 1:]
        return query.complete(line, text, self.subs, self.session)

    def test_first_word(self):
        self.assertEqual(self.c(""), [
            "cd ", "cwd ", "dirs ", "du ", "exit ", "help ", "ls ", "popd ",
            "pushd ", "pwd ", "quit ", "set "])
        self.assertEqual(self.c("p"), ["popd ", "pushd ", "pwd "])
        self.assertEqual(self.c("du"), ["du "])
        self.assertEqual(self.c("x"), [])

    def test_options_and_values(self):
        self.assertEqual(self.c("du --so"), ["--sort "])
        self.assertEqual(self.c("du /tank -"),
                         ["--all ", "--help ", "--sort ", "-a ", "-h "])
        self.assertEqual(self.c("du --sort "), ["name ", "size "])
        self.assertEqual(self.c("du --sort x"), [])
        self.assertEqual(self.c("cd -"), ["--help ", "-h "])

    def test_set_completes_settings_and_values(self):
        self.assertEqual(self.c("set "),
                         ["classify ", "completion-ignore-case ", "sort "])
        self.assertEqual(self.c("set s"), ["sort "])
        self.assertEqual(self.c("set classify "),
                         ["on ", "off ", "auto ", "default "])
        self.assertEqual(self.c("set sort "), ["name ", "size ", "default "])
        self.assertEqual(self.c("set sort d"), ["default "])
        self.assertEqual(self.c("set sort size "), [])
        self.assertEqual(self.c("set frob "), [])

    def test_help_completes_commands(self):
        self.assertEqual(self.c("help d"), ["dirs ", "du "])
        self.assertEqual(self.c("help du "), [])
        self.assertEqual(self.c("frob "), [])

    def test_absolute_paths(self):
        self.assertEqual(self.c("du /"), ["/tank/", "/Users/", "/Volumes/"])
        self.assertEqual(self.c("du /ta"), ["/tank/"])
        self.assertEqual(self.c("du /tank/d"),
                         ["/tank/d/", "/tank/d.txt ", "/tank/docs/"])
        self.assertEqual(self.c("du /tank/d/"),
                         ["/tank/d/a ", "/tank/d/b ", "/tank/d/sub/"])
        self.assertEqual(self.c("du /Users/jim/"), ["/Users/jim/notes.txt "])
        self.assertEqual(self.c("du /nope/"), [])

    def test_relative_paths_use_the_current_directory(self):
        self.assertEqual(self.c("du "),
                         ["d/", "d.txt ", "docs/", "My\\ Photos/"])
        self.assertEqual(self.c("du d/s"), ["d/sub/"])
        self.assertEqual(self.c("du d/../do"), ["d/../docs/"])
        self.assertEqual(self.c("du ../Vol"), ["../Volumes/"])
        self.assertEqual(self.c("du /tank/d a"), [])  # no "a" in /tank

    def test_hidden_names_need_a_typed_dot(self):
        self.assertNotIn("/tank/d/.git/", self.c("du /tank/d/"))
        self.assertEqual(self.c("du /tank/d/."),
                         ["/tank/d/.git/", "/tank/d/.hidden "])
        self.assertEqual(self.c("du ."), ["..odd/"])

    def test_cd_and_pushd_complete_directories_only(self):
        self.assertEqual(self.c("cd d/"), ["d/sub/"])
        self.assertEqual(self.c("pushd d"), ["d/", "docs/"])
        self.assertEqual(self.c("cd /tank/d/."), ["/tank/d/.git/"])
        self.assertEqual(self.c("cd /tank "), [])  # one DIR only
        self.assertEqual(self.c("popd "), [])

    def test_escaping_follows_how_the_word_is_typed(self):
        self.assertEqual(self.c("du My"), ["My\\ Photos/"])
        self.assertEqual(self.c("du My\\ P"), ["Photos/"])  # text is "P"
        self.assertEqual(self.c('du "My'), ['"My Photos/'])
        self.assertEqual(self.c("du 'My"), ["'My Photos/"])
        # A file closes the open quote before its space.
        self.assertEqual(self.c('du "/tank/d.t'), ['"/tank/d.txt" '])
        self.assertEqual(self.c("du '/tank/d.t"), ["'/tank/d.txt' "])
        # Readline's text starts after the last space, quoted or not.
        self.assertEqual(self.c('du "My Photos/'), ['Photos/p.jpg" '])

    def test_listing_shows_last_components(self):
        self.assertEqual(
            [query.listing_name(m) for m in self.c("du /tank/d/")],
            ["a", "b", "sub/"])
        self.assertEqual(query.listing_name("My\\ Photos/"), "My Photos/")
        self.assertEqual(query.listing_name('"/tank/d.txt" '), "d.txt")
        self.assertEqual(query.listing_name("/"), "/")
        self.assertEqual(query.listing_name("--sort "), "--sort")

    def test_columns_run_down_then_across(self):
        self.assertEqual(query.columns(["a", "b", "c", "d", "e"], 9),
                         ["a  c  e", "b  d"])
        self.assertEqual(query.columns(["long-name"], 4), ["long-name"])

    def ignoring_case(self, map_case=False):
        self.session.settings.set("completion-ignore-case", "on", "test")
        self.session.settings.readline["completion-map-case"] = map_case

    def test_case_is_exact_by_default(self):
        self.assertEqual(self.c("du /tank/my"), [])
        self.assertEqual(self.c("DU"), [])

    def test_ignoring_case_respells_the_match(self):
        self.ignoring_case()
        self.assertEqual(self.c("du /tank/my"), ["/tank/My\\ Photos/"])
        self.assertEqual(self.c("du my"), ["My\\ Photos/"])
        self.assertEqual(self.c("du D"), ["d/", "d.txt ", "docs/"])
        self.assertEqual(self.c("DU"), ["du "])
        self.assertEqual(self.c("du --SO"), ["--sort "])
        self.assertEqual(self.c("du --sort SI"), ["size "])
        self.assertEqual(self.c("set COMP"), ["completion-ignore-case "])
        self.assertEqual(self.c("cd /TA"), ["/tank/"])

    def test_ignoring_case_inside_an_open_quote(self):
        self.ignoring_case()
        self.assertEqual(self.c('du "my'), ['"My Photos/'])
        self.assertEqual(self.c("du 'my"), ["'My Photos/"])

    def test_only_the_text_readline_replaces_can_be_respelled(self):
        self.ignoring_case()
        # "my\ " lies before readline's text ("ph"), so it can't be fixed:
        # the match is dropped rather than offered misspelled.
        self.assertEqual(self.c("du my\\ ph"), [])
        self.assertEqual(self.c("du My\\ ph"), ["Photos/"])

    def test_earlier_directories_must_match_exactly(self):
        self.ignoring_case()
        self.assertEqual(self.c("du /TANK/d"), [])  # as readline's own

    def test_map_case_treats_dash_and_underscore_alike(self):
        def fake(conn, path, start=""):
            return {n: False for n in ("a-b", "a_c", "ab")
                    if n.startswith(start)}

        with mock.patch.object(query, "child_names", fake):
            self.ignoring_case(map_case=True)
            self.assertEqual(self.c("du a_"), ["a-b ", "a_c "])
            self.ignoring_case(map_case=False)
            self.assertEqual(self.c("du a_"), ["a_c "])

    def test_setting_off_overrides_readline(self):
        self.session.settings.readline["completion-ignore-case"] = True
        self.assertEqual(self.c("du /tank/my"), ["/tank/My\\ Photos/"])
        self.session.settings.set("completion-ignore-case", "off", "test")
        self.assertEqual(self.c("du /tank/my"), [])

    def test_folded_lookup_uses_the_first_letters_spellings(self):
        seen = []
        real = query.child_names

        def spy(conn, path, start=""):
            seen.append(start)
            return real(conn, path, start)

        with mock.patch.object(query, "child_names", spy):
            self.session.names("/tank", "my", fold=str.casefold)
        self.assertEqual(sorted(seen), ["M", "m"])

    def test_split_partial_matches_shlex(self):
        import shlex
        for line in ['du a b', 'du "a b" c', "du 'a b'", 'du a\\ b',
                     'du "a\\"b"', 'du "a\\xb"', "du x'y z'w", 'du ""']:
            words, quote = query._split_partial(line)
            self.assertEqual((words, quote), (shlex.split(line), None), line)
        self.assertEqual(query._split_partial('du "a b'), (["du", "a b"], '"'))
        self.assertEqual(query._split_partial("du "), (["du", ""], None))


class SettingsTests(unittest.TestCase):
    """set sort KEY, from ~/.queryrc (both modes) or the prompt."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = os.path.join(self._tmp.name, "db.sqlite")
        _make_db(self.db, {"/tank": [("d/a", 1), ("d/b", 2048),
                                     ("d/c", 30)]})
        self.rc = os.path.join(self._tmp.name, "queryrc")

    def rc_says(self, *lines: str) -> None:
        with open(self.rc, "w") as f:
            f.write("".join(line + "\n" for line in lines))

    def run_with_rc(self, argv, stdin: str | None = None):
        with mock.patch.dict(os.environ, {"QUERYRC": self.rc}):
            if stdin is None:
                return _run(["--database", self.db, *argv])
            with mock.patch.object(sys, "stdin", io.StringIO(stdin)):
                return _run(["--database", self.db, *argv])

    def order(self, out: str) -> list[str]:
        return [p.rsplit("/", 1)[1] for _, _, p in _cols(out)]

    def test_rc_sets_the_one_shot_default(self):
        self.rc_says("# my defaults", "", "set sort size")
        code, out, err = self.run_with_rc(["du", "/tank/d"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.order(out), ["b", "c", "a", "d"])

    def test_the_command_option_wins(self):
        self.rc_says("set sort size")
        _, out, _ = self.run_with_rc(["du", "--sort", "name", "/tank/d"])
        self.assertEqual(self.order(out), ["a", "b", "c", "d"])

    def test_no_rc_means_name_order(self):
        _, out, _ = _run(["--database", self.db, "du", "/tank/d"])
        self.assertEqual(self.order(out), ["a", "b", "c", "d"])

    def test_default_rc_is_home_queryrc_and_may_be_missing(self):
        env = {k: v for k, v in os.environ.items() if k != "QUERYRC"}
        env["HOME"] = self._tmp.name
        with mock.patch.dict(os.environ, env, clear=True):
            code, out, err = _run(["--database", self.db, "du", "/tank/d"])
            self.assertEqual((code, err), (0, ""))  # missing: silent
            with open(os.path.join(self._tmp.name, ".queryrc"), "w") as f:
                f.write("set sort bogus\nset sort size\n")
            _, out, err = _run(["--database", self.db, "du", "/tank/d"])
        self.assertEqual(self.order(out), ["b", "c", "a", "d"])
        self.assertIn("query: ~/.queryrc:1: sort: no command sorts by "
                      "'bogus'", err)

    def test_empty_queryrc_means_none_and_a_named_missing_file_warns(self):
        self.rc_says("set sort size")
        with mock.patch.dict(os.environ, {"QUERYRC": ""}):
            _, out, err = _run(["--database", self.db, "du", "/tank/d"])
        self.assertEqual((self.order(out), err), (["a", "b", "c", "d"], ""))
        os.remove(self.rc)
        code, out, err = self.run_with_rc(["du", "/tank/d"])
        self.assertEqual(code, 0)  # the query still runs
        self.assertIn(f"query: {self.rc}: no such file", err)

    def test_bad_rc_lines_are_reported_and_skipped(self):
        self.rc_says("set sort bogus", "set colour red", "cd /tank",
                     "set sort", 'set sort "size', "set sort size")
        code, out, err = self.run_with_rc(["du", "/tank/d"])
        self.assertEqual(code, 0)
        self.assertEqual(self.order(out), ["b", "c", "a", "d"])  # line 6
        rc = self.rc
        self.assertEqual(err.splitlines(), [
            f"query: {rc}:1: sort: no command sorts by 'bogus' "
            f"(keys: name, size, or default)",
            f"query: {rc}:2: no such setting: colour "
            f"(settings: classify, completion-ignore-case, sort)",
            f"query: {rc}:3: only set lines belong here, not 'cd'",
            f"query: {rc}:4: expected: set SETTING VALUE",
            f"query: {rc}:5: No closing quotation"])

    def test_set_at_the_prompt(self):
        self.rc_says("set sort size")
        code, out, err = self.run_with_rc(["-i"], stdin="\n".join([
            "set sort", "du /tank/d", "set sort name", "set sort",
            "du /tank/d", "set sort default", "set sort", "du /tank/d",
            "du --sort size /tank/d"]) + "\n")
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual(lines[0], f"sort = size  ({self.rc}:1)")
        self.assertEqual(self.order("\n".join(lines[1:5])),
                         ["b", "c", "a", "d"])
        self.assertEqual(lines[5], "sort = name  (set at the prompt)")
        self.assertEqual(self.order("\n".join(lines[6:10])),
                         ["a", "b", "c", "d"])
        self.assertEqual(lines[10], "sort = default  (set at the prompt)")
        self.assertEqual(self.order("\n".join(lines[11:15])),
                         ["a", "b", "c", "d"])
        self.assertEqual(self.order("\n".join(lines[15:19])),
                         ["b", "c", "a", "d"])

    def test_prompt_changes_last_for_the_session_only(self):
        self.rc_says("set sort size")
        self.run_with_rc(["-i"], stdin="set sort name\n")
        with open(self.rc) as f:
            self.assertEqual(f.read(), "set sort size\n")  # never written
        _, out, _ = self.run_with_rc(["-i"], stdin="set sort\n")
        self.assertEqual(out, f"sort = size  ({self.rc}:1)\n")

    def test_set_refusals_at_the_prompt(self):
        _, out, err = self.run_with_rc(["-i"], stdin="\n".join([
            "set sort x", "set frob", "set frob size",
            "set sort name extra", "set"]) + "\n")
        self.assertIn("query: set: sort: no command sorts by 'x'", err)
        self.assertIn("query: set: no such setting: frob "
                      "(settings: classify, completion-ignore-case, sort)",
                      err)
        self.assertEqual(err.count("no such setting: frob"), 2)
        self.assertIn("set: error: unrecognized arguments: extra", err)
        self.assertEqual(out, "classify = default  (built in)\n"
                              "completion-ignore-case = default  "
                              "(built in: off)\n"
                              "sort = default  (built in)\n")

    def test_set_is_prompt_only(self):
        code, out, err = _run(["--database", self.db, "set", "sort", "size"])
        self.assertEqual((code, out), (2, ""))
        self.assertIn("invalid choice: 'set'", err)

    def test_help_shows_the_default_in_force(self):
        _, out, _ = _run(["--database", self.db, "du", "-h"])
        self.assertIn("default: name", " ".join(out.split()))
        self.rc_says("set sort size")
        _, out, _ = self.run_with_rc(["du", "-h"])
        self.assertIn(f"default: size, {self.rc}:1", " ".join(out.split()))
        _, out, _ = self.run_with_rc(["-i"], stdin="set sort name\ndu -h\n")
        self.assertIn("default: name, set at the prompt",
                      " ".join(out.split()))

    def test_a_command_without_the_key_keeps_its_own_order(self):
        # Only du sorts so far; a future command lacking "size" must not
        # inherit it. A stand-in parser plays that command.
        other = argparse.ArgumentParser()
        other.add_argument("--sort", choices=["name", "mtime"])
        du = query._prompt_parser()[1]["du"]
        settings = query.Settings({"other": other, "du": du})
        self.assertEqual(settings.keys, ["mtime", "name", "size"])
        settings.set("sort", "size", "test")
        args = argparse.Namespace(sort=None)
        settings.apply(args, other)
        self.assertIsNone(args.sort)  # built-in order
        args = argparse.Namespace(sort=None)
        settings.apply(args, du)
        self.assertEqual(args.sort, "size")

    def test_classify_setting(self):
        _make_rich_db(self.db, {"/t": [_f("run", mode=_EXEC), _f("d/x"),
                                       _f("plain")]})
        self.rc_says("set classify on")
        _, out, _ = self.run_with_rc(["ls", "/t"])
        self.assertEqual(out.split(), ["d/", "plain", "run*"])
        _, out, _ = self.run_with_rc(["ls", "-l", "/t"])
        self.assertTrue(out.splitlines()[0].endswith(" d/"))
        _, out, _ = self.run_with_rc(["ls", "--no-classify", "/t"])
        self.assertEqual(out.split(), ["d", "plain", "run"])
        _, out, _ = self.run_with_rc(["ls", "--no-classify", "-F", "/t"])
        self.assertEqual(out.split(), ["d/", "plain", "run*"])  # last wins
        self.rc_says("set classify off")
        _, out, _ = self.run_with_rc(["ls", "/t"])
        self.assertEqual(out.split(), ["d", "plain", "run"])
        _, out, _ = self.run_with_rc(["ls", "--classify", "/t"])
        self.assertEqual(out.split(), ["d/", "plain", "run*"])

    def test_classify_auto_follows_the_terminal(self):
        _make_rich_db(self.db, {"/t": [_f("d/x")]})
        self.rc_says("set classify auto")
        _, out, _ = self.run_with_rc(["ls", "/t"])
        self.assertEqual(out, "d\n")  # a pipe: plain names
        with mock.patch.object(query, "_tty", return_value=True):
            _, out, _ = self.run_with_rc(["ls", "/t"])
        self.assertEqual(out, "d/\n")

    def test_classify_at_the_prompt(self):
        _make_rich_db(self.db, {"/t": [_f("d/x")]})
        _, out, err = self.run_with_rc(["-i"], stdin="\n".join([
            "ls /t", "set classify on", "ls /t", "set classify", "ls -h",
            "set classify default", "ls /t", "set classify maybe"]) + "\n")
        lines = out.splitlines()
        self.assertEqual(lines[:3], ["d", "d/",
                                     "classify = on  (set at the prompt)"])
        self.assertIn("default: on, set at the prompt", " ".join(out.split()))
        self.assertEqual(lines[-1], "d")
        self.assertIn("query: set: classify: expected on, off, auto, or "
                      "default, not 'maybe'", err)

    def test_set_lists_every_setting(self):
        self.rc_says("set classify auto")
        _, out, _ = self.run_with_rc(["-i"], stdin="set\n")
        self.assertEqual(out, f"classify = auto  ({self.rc}:1)\n"
                              f"completion-ignore-case = default  "
                              f"(built in: off)\n"
                              f"sort = default  (built in)\n")

    def test_classify_help_default(self):
        _make_db(self.db, {"/t": [("x", 1)]})
        _, out, _ = self.run_with_rc(["ls", "-h"])
        self.assertIn("default: off", " ".join(out.split()))
        self.rc_says("set classify auto")
        _, out, _ = self.run_with_rc(["ls", "-h"])
        self.assertIn(f"default: auto, {self.rc}:1", " ".join(out.split()))

    def test_completion_ignore_case_setting(self):
        _, out, err = self.run_with_rc(["-i"], stdin="\n".join([
            "set completion-ignore-case", "set completion-ignore-case on",
            "set completion-ignore-case", "set completion-ignore-case maybe",
            "set completion-ignore-case default",
            "set completion-ignore-case"]) + "\n")
        self.assertEqual(out.splitlines(), [
            "completion-ignore-case = default  (built in: off)",
            "completion-ignore-case = on  (set at the prompt)",
            "completion-ignore-case = default  (set at the prompt: off)"])
        self.assertIn("query: set: completion-ignore-case: expected on, off, "
                      "or default, not 'maybe'", err)

    def test_default_shows_readlines_value(self):
        settings = query.Settings({})
        settings.readline["completion-ignore-case"] = True
        self.assertEqual(settings.show("completion-ignore-case"),
                         "completion-ignore-case = default  "
                         "(built in, following readline: on)")
        self.assertEqual(settings.ignore_case(), (True, False))
        settings.readline["completion-map-case"] = True
        self.assertEqual(settings.ignore_case(), (True, True))
        settings.set("completion-ignore-case", "off", "x")
        self.assertEqual(settings.ignore_case(), (False, False))

    def test_in_the_rc_file(self):
        self.rc_says("set completion-ignore-case on")
        _, out, _ = self.run_with_rc(["-i"],
                                     stdin="set completion-ignore-case\n")
        self.assertEqual(out, f"completion-ignore-case = on  "
                              f"({self.rc}:1)\n")

    def test_help_lists_set(self):
        _, out, _ = self.run_with_rc(["-i"], stdin="help\n")
        self.assertIn("Settings:\n  set ", out)


def _make_rich_db(path: str, rows: dict[str, list[dict]]) -> None:
    """Like _make_db, but each row is a dict of column values (rel, and any
    of size, mode, nlink, uid, gid, mtime) -- for ls -l."""
    conn = sqlite3.connect(path)
    conn.executescript(_SCHEMA_SQL)
    for mount, files in rows.items():
        conn.execute("INSERT INTO mountpoints(path) VALUES (?)", (mount,))
        mp_id = conn.execute("SELECT id FROM mountpoints WHERE path = ?",
                             (mount,)).fetchone()[0]
        for r in files:
            conn.execute(
                "INSERT INTO files (mountpoint_id, rel_path, inode, algo, "
                "digest, file_mtime, hashed_at, run_started_at, version, "
                "size, mode, nlink, uid, gid) VALUES (?, ?, 1, 'xxh3', 'd', "
                "?, 't', 't', '0.1.0', ?, ?, ?, ?, ?)",
                (mp_id, r["rel"], r.get("mtime", "2020-06-15T12:00:00Z"),
                 r.get("size"), r.get("mode"), r.get("nlink"), r.get("uid"),
                 r.get("gid")))
    conn.commit()
    conn.close()


ME, MY_GROUP = os.getuid(), os.getgid()
_FILE, _EXEC = 0o100644, 0o100755


def _f(rel, size=1, mode=_FILE, mtime="2020-06-15T12:00:00Z", nlink=1,
       uid=ME, gid=MY_GROUP):
    return dict(rel=rel, size=size, mode=mode, mtime=mtime, nlink=nlink,
                uid=uid, gid=gid)


class LsTests(unittest.TestCase):
    """query ls: a simple ls(1) over the database."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = os.path.join(self._tmp.name, "db.sqlite")
        _make_rich_db(self.db, {"/tank": [
            _f("d/b.txt", 20, mtime="2020-06-15T12:00:00Z"),
            _f("d/A.txt", 300, mtime="2020-06-17T12:00:00Z"),
            _f("d/run", 4, _EXEC, mtime="2020-06-16T12:00:00Z"),
            _f("d/sub/x", 5000, mtime="2020-06-19T12:00:00Z"),
            _f("d/sub/y", 7, mtime="2020-06-14T12:00:00Z"),
            _f("d/.hidden", 1, mtime="2020-06-20T12:00:00Z"),
            _f("d/.git/HEAD", 2),
            _f("other/f", 1),
        ]})
        self.me = query._owner(ME)
        self.grp = query._group_name(MY_GROUP)

    def ls(self, *argv: str, dbs=None):
        args = []
        for db in dbs or (self.db,):
            args += ["--database", db]
        return _run(args + ["ls", *argv])

    def test_names_in_walker_order_hidden_omitted(self):
        code, out, err = self.ls("/tank/d")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.splitlines(), ["A.txt", "b.txt", "run", "sub"])

    def test_all_shows_hidden(self):
        _, out, _ = self.ls("-a", "/tank/d")
        self.assertEqual(out.splitlines(),
                         [".git", ".hidden", "A.txt", "b.txt", "run", "sub"])

    def test_classify(self):
        _, out, _ = self.ls("-F", "/tank/d")
        self.assertEqual(out.splitlines(), ["A.txt", "b.txt", "run*", "sub/"])

    def test_classify_without_a_recorded_mode(self):
        _make_db(self.db + "2", {"/t": [("x", 1)]})
        _, out, _ = self.ls("-F", "/t", dbs=[self.db + "2"])
        self.assertEqual(out, "x\n")  # a file, mode unknown: no *

    def test_a_file_is_listed_as_given(self):
        _, out, _ = self.ls("/tank/d/run")
        self.assertEqual(out, "/tank/d/run\n")

    def test_columns_to_a_terminal(self):
        with mock.patch.object(query, "_tty", return_value=True), \
                mock.patch.object(query.shutil, "get_terminal_size",
                                  return_value=os.terminal_size((20, 24))):
            _, out, _ = self.ls("-F", "/tank/d")
        self.assertEqual(out.splitlines(), ["A.txt  run*", "b.txt  sub/"])

    def test_several_paths(self):
        _, out, _ = self.ls("/tank/other", "/tank/d/run", "/tank/d/b.txt",
                            "/tank/d/sub")
        self.assertEqual(out, "/tank/d/b.txt\n/tank/d/run\n\n"
                              "/tank/other:\nf\n\n/tank/d/sub:\nx\ny\n")

    def test_long(self):
        code, out, err = self.ls("-l", "/tank/d")
        self.assertEqual((code, err), (0, ""))
        w = max(len(self.me), 1)
        g = max(len(self.grp), 1)
        self.assertEqual(out.splitlines(), [
            f"-rw-r--r-- 1 {self.me:<{w}} {self.grp:<{g}}  300 Jun 17  2020 A.txt",
            f"-rw-r--r-- 1 {self.me:<{w}} {self.grp:<{g}}   20 Jun 15  2020 b.txt",
            f"-rwxr-xr-x 1 {self.me:<{w}} {self.grp:<{g}}    4 Jun 16  2020 run",
            f"d????????? ? {'?':<{w}} {'?':<{g}} 5007 Jun 19  2020 sub",
        ])

    def test_long_classify(self):
        _, out, _ = self.ls("-lF", "/tank/d")
        self.assertTrue(out.splitlines()[2].endswith(" run*"))
        self.assertTrue(out.splitlines()[3].endswith(" sub/"))

    def test_unknown_ids_show_as_numbers(self):
        _make_rich_db(self.db + "2", {"/t": [_f("x", uid=4242424,
                                                gid=4242424)]})
        with mock.patch.object(query.pwd, "getpwuid", side_effect=KeyError), \
                mock.patch.object(query.grp, "getgrgid", side_effect=KeyError):
            _, out, _ = self.ls("-l", "/t", dbs=[self.db + "2"])
        self.assertEqual(out.split()[2:4], ["4242424", "4242424"])

    def test_missing_stat_data(self):
        _make_rich_db(self.db + "2", {"/t": [
            _f("a", 5), dict(rel="b"), dict(rel="c/d")]})
        code, out, err = self.ls("-l", "/t", dbs=[self.db + "2"])
        self.assertEqual(code, 0)
        self.assertEqual([line.split()[:5] for line in out.splitlines()], [
            ["-rw-r--r--", "1", self.me, self.grp, "5"],
            ["-?????????", "?", "?", "?", "?"],
            ["d?????????", "?", "?", "?", "0"]])
        self.assertIn("query: /t: some files have no stat data", err)
        _, _, err = self.ls("-l", "/t/c", dbs=[self.db + "2"])
        self.assertIn("query: /t/c: No stat data available", err)
        _, _, err = self.ls("/t", dbs=[self.db + "2"])
        self.assertEqual(err, "")  # only -l shows the fields

    def test_time_order_and_reverse(self):
        order = lambda out: out.split()
        self.assertEqual(order(self.ls("-t", "/tank/d")[1]),
                         ["sub", "A.txt", "run", "b.txt"])  # sub: newest, x
        self.assertEqual(order(self.ls("-tr", "/tank/d")[1]),
                         ["b.txt", "run", "A.txt", "sub"])
        self.assertEqual(order(self.ls("-r", "/tank/d")[1]),
                         ["sub", "run", "b.txt", "A.txt"])

    def test_time_ties_break_by_name_reversed_by_r(self):
        _make_rich_db(self.db + "2", {"/t": [_f("b"), _f("a"), _f("c")]})
        self.assertEqual(self.ls("-t", "/t", dbs=[self.db + "2"])[1].split(),
                         ["a", "b", "c"])
        self.assertEqual(self.ls("-tr", "/t", dbs=[self.db + "2"])[1].split(),
                         ["c", "b", "a"])  # GNU ls -tr

    def test_unknown_path_and_two_databases(self):
        code, out, err = self.ls("/tank/nope", "/tank/d/run")
        self.assertEqual((code, out), (1, "/tank/d/run\n"))
        self.assertIn("query: /tank/nope: not in any database", err)
        _make_rich_db(self.db + "2", {"/tank": [_f("d/zz")]})
        code, _, err = self.ls("/tank/d", dbs=[self.db, self.db + "2"])
        self.assertEqual(code, 2)
        self.assertIn("known to more than one database", err)

    def test_path_is_required_on_the_command_line(self):
        code, _, err = self.ls()
        self.assertEqual(code, 2)
        self.assertIn("required: PATH", err)

    def test_at_the_prompt(self):
        stdin = io.StringIO("cd /tank/d\nls\nls -F sub ../other\nls -h\n")
        with mock.patch.object(sys, "stdin", stdin):
            code, out, err = _run(["--database", self.db, "-i"])
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.startswith(
            "A.txt\nb.txt\nrun\nsub\nsub:\nx\ny\n\n../other:\nf\n"))
        self.assertIn("usage: ls [-h] [-l] [-t] [-r] [-F] [--no-classify] [-a]",
                      out)

    def test_completion_offers_files_and_directories(self):
        conn = sqlite3.connect(self.db)
        self.addCleanup(conn.close)
        _, subs = query._prompt_parser()
        with mock.patch.object(os, "getcwd", return_value="/tank/d"):
            session = query.Session([("db", conn)])
        self.assertEqual(query.complete("ls r", "r", subs, session),
                         ["run "])
        self.assertEqual(query.complete("ls -", "-", subs, session),
                         ["--all ", "--classify ", "--help ", "--no-classify ",
                          "-F ", "-a ", "-h ", "-l ", "-r ", "-t "])

    def test_help_lists_ls(self):
        _, out, _ = _run(["--database", self.db, "--help"])
        self.assertIn("ls ", out)


class LsTimeTests(unittest.TestCase):
    """ls -l's time column: ls's recent/old forms, in local time."""

    NOW = query.datetime(2027, 1, 1, 12, 0, tzinfo=query.timezone.utc)

    def setUp(self):
        with_tz = mock.patch.dict(os.environ, {"TZ": "UTC"})
        with_tz.start()
        self.addCleanup(with_tz.stop)
        import time
        time.tzset()
        self.addCleanup(time.tzset)

    def test_recent_shows_the_clock(self):
        self.assertEqual(query.ls_time("2026-12-25T08:05:00.123456Z",
                                       self.NOW), "Dec 25 08:05")

    def test_older_than_six_months_shows_the_year(self):
        self.assertEqual(query.ls_time("2026-06-01T08:05:00Z", self.NOW),
                         "Jun  1  2026")

    def test_the_future_shows_the_year(self):
        self.assertEqual(query.ls_time("2027-03-01T00:00:00Z", self.NOW),
                         "Mar  1  2027")

    def test_unparseable_or_missing(self):
        self.assertEqual(query.ls_time("t", self.NOW), "?" * 12)
        self.assertEqual(query.ls_time(None, self.NOW), "?" * 12)


class LsAgainstGnuLsTests(unittest.TestCase):
    """query ls -l, -lt, -ltr against a live GNU ls on a freshly stamped
    tree of plain files (directories differ by design: no row, so ? fields
    and the newest time beneath). Names are all lowercase because the
    orders differ by design too: query sorts case-insensitively, as sumtag
    walks, while GNU ls in the C locale sorts by byte. Skipped without GNU
    ls or user xattrs."""

    def test_matches_gnu_ls(self):
        import shutil as sh
        gnu = next((c for c in ("gnuls", "ls") if sh.which(c) and b"GNU" in
                    subprocess.run([c, "--version"], capture_output=True
                                   ).stdout), None)
        if gnu is None:
            self.skipTest("no GNU ls")
        from sumtag import cli
        with tempfile.TemporaryDirectory() as tmp:
            tree = os.path.join(tmp, "tree")
            os.mkdir(tree)
            for name, data, mode in [("a.txt", b"hello\n", 0o644),
                                     ("big.bin", b"\0" * 5000, 0o600),
                                     ("run.sh", b"#!/bin/sh\n", 0o755),
                                     ("z", b"", 0o640)]:
                p = os.path.join(tree, name)
                with open(p, "wb") as f:
                    f.write(data)
                os.chmod(p, mode)
            os.utime(os.path.join(tree, "a.txt"), (0, 1577880000))  # 2020
            os.utime(os.path.join(tree, "z"), (0, 1577880000))      # a tie
            os.link(os.path.join(tree, "a.txt"), os.path.join(tree, "c"))
            db = os.path.join(tmp, "db.sqlite")
            with contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                rc = cli.main(["-q", "--sum", "--locate", "--database", db,
                               tree])
            if rc != 0:
                self.skipTest("could not stamp (no user xattrs here?)")
            for flags in ("-l", "-lt", "-ltr", "-lr"):
                _, ours, _ = _run(["--database", db, "ls", flags, tree])
                real = subprocess.run(
                    [gnu, flags, tree], capture_output=True, text=True,
                    env={**os.environ, "LC_ALL": "C"}).stdout
                # Drop GNU's "total" line and ACL/SELinux markers (+ .) on
                # the mode, which the database never records.
                real = [line.split() for line in real.splitlines()[1:]]
                for cols in real:
                    cols[0] = cols[0].rstrip("+.")
                self.assertEqual([line.split() for line in ours.splitlines()],
                                 real, flags)


class InputrcTests(unittest.TestCase):
    """Under GNU readline, query reads ~/.inputrc as program "query" and
    inherits its completion variables. Run in a child process so neither
    readline's state nor the developer's own ~/.inputrc leaks in."""

    def test_if_query_sections_apply(self):
        code = (
            "import readline\n"
            "if 'libedit' in (readline.__doc__ or ''):\n"
            "    print('libedit'); raise SystemExit\n"
            "from sumtag import query\n"
            "s = query.Settings({})\n"
            "query._adopt_inputrc(readline, s)\n"
            "print(s.readline['completion-ignore-case'],"
            " s.readline['completion-map-case'], s.ignore_case())\n")
        with tempfile.TemporaryDirectory() as tmp:
            rc = os.path.join(tmp, "inputrc")
            with open(rc, "w") as f:
                f.write("$if Python\nset completion-map-case on\n$endif\n"
                        "$if query\nset completion-ignore-case on\n$endif\n")
            try:
                out = subprocess.run(
                    [sys.executable, "-c", code], capture_output=True,
                    text=True, timeout=30,
                    env={**os.environ, "INPUTRC": rc, "HOME": tmp}).stdout
            except (OSError, subprocess.TimeoutExpired):
                self.skipTest("could not run a child Python")
        if out.strip() == "libedit" or not out.strip():
            self.skipTest("no GNU readline here")
        # $if Python was read at import (readline names itself "python"
        # then), so its map-case stays on; $if query is read after the
        # rename.
        self.assertEqual(out.strip(), "True True (True, True)")


if __name__ == "__main__":
    unittest.main()
