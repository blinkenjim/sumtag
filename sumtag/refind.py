#!/usr/bin/env python3
"""refind -- regular-expression find over a sumtag database.

refind --database DB [--database DB ...] REGEX prints the full path of
every file and directory the database(s) know whose BASENAME matches REGEX (Python re.search, so the
pattern may match anywhere in the name, grep-style; -i ignores case). It is
the first query companion to sumtag: it consumes the database and never
computes a hash, never reads an xattr, and never writes anything.

--database is repeatable (added 2026-12-27): the per-volume databases
dbmerge exists to combine can be searched together without merging them.
Results from every database form one sorted, de-duplicated list -- a path
recorded in two databases prints once. Every database is opened and checked
before anything is searched, so a missing or non-sumtag one is exit 2 with
no output at all, never a partial listing that looks complete.

What "the database knows" (settled 2026-12-27):

    Files are the files table's rows. Directories are derived: the schema
    stores no directory table, so a directory exists here exactly when it is
    an ancestor of at least one stamped file (the same derivation
    --prune-dirs uses). A directory holding no stamped files anywhere
    beneath it is invisible. Each row's absolute path is reconstructed as
    normpath(mount_point + rel_path) -- normpath so the macOS firmlink form
    (rel_path escaping its mount, ../../../Users/...) recomposes to the
    path the user knows -- and every ancestor of that path except / itself
    is a directory, each reported once however many files sit beneath it.

Output: one absolute path per line, sorted the way sumtag's walker orders
names (case-insensitive, raw name as the tie-break), no summary block -- so
the output pipes cleanly into xargs and friends. Each path ends with an
ls -F style type indicator (requested 2026-12-27): '/' directory, '*'
executable file, '@' symlink, '|' FIFO, '=' socket, nothing for a plain
file. The indicator comes from one lstat of the live path, so it tells the
truth about what is there now; when the path cannot be stat'd (drive
unmounted, file since deleted) it falls back to what the database knows --
'/' for a derived directory, '*' for a file whose --locate-populated mode
carries an execute bit -- because a missing drive must not cost the answer.

Exit status is grep's, deliberately not the house 0/1/2 (chosen
2026-12-27, so scripts can write `if refind ...; then`): 0 = at least one
match, 1 = no matches, 2 = an error (bad regex, missing or non-sumtag
database). Ctrl-C exits 130, sumtag's convention.

Usage:
    refind --database archive.sqlite '[Ll]inus'
    refind --database archive.sqlite -i '\\.dng$'
    refind --database tank1.sqlite --database tank2.sqlite linus
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import stat
import sys

EXIT_MATCH = 0          # at least one match
EXIT_NONE = 1           # no matches
EXIT_ERRORS = 2         # errors (bad regex, unusable database)
EXIT_INTERRUPTED = 130  # Ctrl-C (128 + SIGINT, the shell convention)


def _mode_indicator(mode: int) -> str:
    """The ls -F character for a st_mode: the same table as dedupe's
    _ftype_indicator, applied to a mode that may come from the live
    filesystem or from the database's stored --locate column."""
    if stat.S_ISLNK(mode):
        return "@"
    if stat.S_ISDIR(mode):
        return "/"
    if stat.S_ISFIFO(mode):
        return "|"
    if stat.S_ISSOCK(mode):
        return "="
    if stat.S_ISREG(mode) and (mode & 0o111):
        return "*"
    return ""


def _indicator(path: str, is_dir: bool, stored_mode: int | None) -> str:
    """Live lstat first (never followed, so a link reads '@'); on failure,
    the database's knowledge: '/' for a derived directory, else whatever
    the stored mode says (nothing when --locate never ran)."""
    try:
        return _mode_indicator(os.lstat(path).st_mode)
    except OSError:
        pass
    if is_dir:
        return "/"
    if stored_mode is not None:
        return _mode_indicator(stored_mode)
    return ""


def _is_sumtag_db(conn: sqlite3.Connection) -> bool:
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    return {"mountpoints", "files"} <= names


def find(conn: sqlite3.Connection, pattern: re.Pattern,
         matches: dict[str, tuple[bool, int | None]],
         seen_dirs: set[str]) -> None:
    """Add every matching path in one database to matches, as path ->
    (is_dir, stored_mode). matches and seen_dirs are shared across all the
    databases searched, so files and derived directories from every one
    share one namespace and a path is reported once; if a path is somehow
    both a file and a derived directory (the databases disagree about what
    is there), the file row wins -- it is what a database stamped.

    This loop runs once per row -- tens of millions on a real archive -- so
    it avoids os.path (profiled 2026-12-27: dirname/join/normpath were ~85%
    of the run, the regex ~4%). Paths are built by concatenation and split
    with rpartition; normpath runs only on the rare path that could need it
    (any '/.' -- the firmlink '../' form, './' -- or '//', or a trailing
    '/'), which also catches harmless hidden names, a cheap false positive.
    The mount prefixes are normalized once, up front."""
    search = pattern.search
    # Mountpoint id -> concatenation prefix: '' for /, so '/' + rel stays
    # rooted rather than becoming '//'.
    prefixes: dict[int, str] = {}
    for mp_id, mount in conn.execute("SELECT id, path FROM mountpoints"):
        mount = "/" + os.path.normpath(mount).lstrip("/")
        prefixes[mp_id] = "" if mount == "/" else mount
    rows = conn.execute("SELECT mountpoint_id, rel_path, mode FROM files")
    for mp_id, rel, mode in rows:
        path = prefixes[mp_id] + "/" + rel
        if "/." in path or "//" in path or path.endswith("/"):
            # normpath keeps a leading '//' (POSIX leaves it
            # implementation-defined); collapse it so / is never a parent.
            path = "/" + os.path.normpath(path).lstrip("/")
        d, _, name = path.rpartition("/")
        if search(name):
            matches[path] = (False, mode)
        # Walk up until an ancestor already seen: everything above it was
        # handled by whichever row first reached it. d == '' is the root,
        # which is never reported.
        while d and d not in seen_dirs:
            seen_dirs.add(d)
            up, _, name = d.rpartition("/")
            if search(name):
                matches.setdefault(d, (True, None))
            d = up


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="refind",
        description="Print the full path of every file and directory in a "
                    "sumtag database whose basename matches a regular "
                    "expression.")
    parser.add_argument("--database", required=True, metavar="DB",
                        action="append", dest="databases",
                        help="a sumtag database to search (opened read-only; "
                             "never created); repeat to search several as one")
    parser.add_argument("-i", "--ignore-case", dest="ignore_case",
                        action="store_true",
                        help="match without regard to case")
    parser.add_argument("regex", metavar="REGEX",
                        help="Python regular expression, searched for "
                             "anywhere in each basename")
    args = parser.parse_args(argv)

    try:
        pattern = re.compile(args.regex,
                             re.IGNORECASE if args.ignore_case else 0)
    except re.error as e:
        print(f"refind: bad regex {args.regex!r}: {e}", file=sys.stderr)
        return EXIT_ERRORS

    # Open and check every database before searching any: a bad one is an
    # error with no output, never a partial listing that looks complete.
    conns: list[tuple[str, sqlite3.Connection]] = []
    try:
        for db in args.databases:
            if not os.path.exists(db):
                print(f"refind: {db}: no such database", file=sys.stderr)
                return EXIT_ERRORS
            try:
                conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                conns.append((db, conn))
                if not _is_sumtag_db(conn):
                    print(f"refind: {db}: not a sumtag database (no "
                          f"mountpoints/files tables)", file=sys.stderr)
                    return EXIT_ERRORS
            except sqlite3.DatabaseError as e:
                print(f"refind: {db}: {e}", file=sys.stderr)
                return EXIT_ERRORS

        matches: dict[str, tuple[bool, int | None]] = {}
        seen_dirs: set[str] = set()
        for db, conn in conns:
            try:
                find(conn, pattern, matches, seen_dirs)
            except sqlite3.DatabaseError as e:
                print(f"refind: {db}: {e}", file=sys.stderr)
                return EXIT_ERRORS
        for path in sorted(matches, key=lambda p: (p.casefold(), p)):
            is_dir, mode = matches[path]
            print(path + _indicator(path, is_dir, mode))
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    except BrokenPipeError:
        # `refind ... | head`: the reader left. Point stdout at devnull so
        # the interpreter's exit-time flush doesn't complain again.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    finally:
        for _, conn in conns:
            conn.close()

    return EXIT_MATCH if matches else EXIT_NONE


if __name__ == "__main__":
    raise SystemExit(main())
