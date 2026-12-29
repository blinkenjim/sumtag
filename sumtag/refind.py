#!/usr/bin/env python3
"""refind -- regular-expression find over a sumtag database.

refind --database DB [--database DB ...] [-i] [-p] REGEX prints the full path of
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
-p/--plain (added 2026-12-28) drops the indicator: bare paths, and no lstat
per result at all.

The search is parallel (added 2026-12-27): every row must be read -- no
index can answer a regex over basenames -- and at archive scale the cost is
Python's per-row floor (~1us a row; 44.7M rows took 42s serially), not
SQLite's scan. So each database's rowid range is cut into chunks of
CHUNK_ROWS, scanned by --jobs worker processes (default: all CPUs), each
opening the database read-only itself; only the matches cross back. The
parent folds the chunks in submission order with find's own precedence
(a file row overwrites, a derived directory never does), so the output is
identical at any --jobs value. Workers keep a seen-directories set per
chunk only, so memory falls too: the serial path's set of every directory
in the corpus (~2.7GB for 44.7M rows) is never built. Below
PARALLEL_MIN_ROWS in total, or with --jobs 1, the search runs serially in
process -- startup would cost more than it saves. Workers ignore SIGINT;
Ctrl-C is the parent's, which cancels pending chunks and exits 130 once the
running ones (each a fraction of a second) finish.

Exit status is grep's, deliberately not the house 0/1/2 (chosen
2026-12-27, so scripts can write `if refind ...; then`): 0 = at least one
match, 1 = no matches, 2 = an error (bad regex, missing or non-sumtag
database). Ctrl-C exits 130, sumtag's convention.

Usage:
    refind --database archive.sqlite '[Ll]inus'
    refind --database archive.sqlite -i '\\.dng$'
    refind --database tank1.sqlite --database tank2.sqlite linus
    refind --database archive.sqlite --jobs 4 linus
    refind --database archive.sqlite -p linus
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import sqlite3
import stat
import sys
from concurrent.futures import ProcessPoolExecutor

EXIT_MATCH = 0          # at least one match
EXIT_NONE = 1           # no matches
EXIT_ERRORS = 2         # errors (bad regex, unusable database)
EXIT_INTERRUPTED = 130  # Ctrl-C (128 + SIGINT, the shell convention)

#: Rowids per parallel chunk: about a third of a second of work, so chunks
#: balance across workers and Ctrl-C is answered promptly, while dispatch
#: and result pickling stay negligible.
CHUNK_ROWS = 500_000

#: Below this many rowids across all databases the serial search wins:
#: worker startup would cost more than it saves.
PARALLEL_MIN_ROWS = 1_000_000

Matches = dict[str, tuple[bool, "int | None"]]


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


def find(conn: sqlite3.Connection, pattern: re.Pattern, matches: Matches,
         seen_dirs: set[str], lo: int | None = None,
         hi: int | None = None) -> None:
    """Add every matching path in one database -- or, given lo and hi, in
    that inclusive rowid range of it -- to matches, as path -> (is_dir,
    stored_mode). The serial search shares matches and seen_dirs across
    all the databases searched, so files and derived directories from
    every one share one namespace and a path is reported once; if a path is
    somehow both a file and a derived directory (the databases disagree
    about what is there), the file row wins -- it is what a database
    stamped. The parallel search gets the same result through merge().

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
    sql = "SELECT mountpoint_id, rel_path, mode FROM files"
    rows = (conn.execute(sql) if lo is None else
            conn.execute(sql + " WHERE rowid BETWEEN ? AND ?", (lo, hi)))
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


def merge(matches: Matches, found: Matches) -> None:
    """Fold one chunk's matches in with find's own precedence: a file row
    overwrites, a derived directory never does. Folded in submission order
    (databases as given, rowids ascending), this reproduces the serial
    search's result exactly."""
    for path, entry in found.items():
        if entry[0]:
            matches.setdefault(path, entry)
        else:
            matches[path] = entry


# Per-worker-process connection cache: a worker opens each database once,
# however many of its chunks it is handed.
_worker_conns: dict[str, sqlite3.Connection] = {}


def _worker_init() -> None:
    # Ctrl-C reaches the whole process group; it is the parent's to handle.
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def _scan_chunk(db: str, pattern: re.Pattern, lo: int, hi: int) -> Matches:
    conn = _worker_conns.get(db)
    if conn is None:
        conn = _worker_conns[db] = sqlite3.connect(f"file:{db}?mode=ro",
                                                   uri=True)
    found: Matches = {}
    find(conn, pattern, found, set(), lo, hi)
    return found


def _chunks(conns: list[tuple[str, sqlite3.Connection]]
            ) -> list[tuple[str, int, int]]:
    """(db, lo, hi) inclusive rowid ranges covering every files row, in
    database order. Rowid bounds are instant (the table's own b-tree); a
    range left sparse by deleted rows is just a cheaper chunk."""
    chunks = []
    for db, conn in conns:
        lo, hi = conn.execute(
            "SELECT min(rowid), max(rowid) FROM files").fetchone()
        if lo is None:
            continue
        for start in range(lo, hi + 1, CHUNK_ROWS):
            chunks.append((db, start, min(start + CHUNK_ROWS - 1, hi)))
    return chunks


def _search_parallel(chunks: list[tuple[str, int, int]],
                     pattern: re.Pattern, jobs: int,
                     matches: Matches) -> str | None:
    """Scan every chunk across worker processes, merging in submission
    order. Returns an error message, or None."""
    with ProcessPoolExecutor(max_workers=min(jobs, len(chunks)),
                             initializer=_worker_init) as ex:
        futs = [ex.submit(_scan_chunk, db, pattern, lo, hi)
                for db, lo, hi in chunks]
        try:
            for fut, (db, _, _) in zip(futs, chunks):
                try:
                    merge(matches, fut.result())
                except sqlite3.DatabaseError as e:
                    ex.shutdown(wait=False, cancel_futures=True)
                    return f"{db}: {e}"
        except KeyboardInterrupt:
            ex.shutdown(wait=False, cancel_futures=True)
            raise
    return None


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
    parser.add_argument("-p", "--plain", action="store_true",
                        help="print bare paths, without the ls -F style "
                             "type indicator")
    parser.add_argument("--jobs", type=int, metavar="N",
                        default=os.cpu_count() or 1,
                        help="worker processes for the search (default: all "
                             "CPUs); 1 disables multiprocessing")
    parser.add_argument("regex", metavar="REGEX",
                        help="Python regular expression, searched for "
                             "anywhere in each basename")
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")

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

        matches: Matches = {}
        chunks = _chunks(conns) if args.jobs > 1 else []
        span = sum(hi - lo + 1 for _, lo, hi in chunks)
        if span >= PARALLEL_MIN_ROWS:
            err = _search_parallel(chunks, pattern, args.jobs, matches)
            if err is not None:
                print(f"refind: {err}", file=sys.stderr)
                return EXIT_ERRORS
        else:
            seen_dirs: set[str] = set()
            for db, conn in conns:
                try:
                    find(conn, pattern, matches, seen_dirs)
                except sqlite3.DatabaseError as e:
                    print(f"refind: {db}: {e}", file=sys.stderr)
                    return EXIT_ERRORS
        for path in sorted(matches, key=lambda p: (p.casefold(), p)):
            is_dir, mode = matches[path]
            print(path if args.plain else path + _indicator(path, is_dir, mode))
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
