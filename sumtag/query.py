#!/usr/bin/env python3
"""query -- ask a sumtag database questions, one subcommand per question.

query is a companion to sumtag in the style of zpool(8) or apt-get(8): a
subcommand word picks the question, and each subcommand takes its own
options. It reads sumtag databases and nothing else: it never hashes, never
reads an xattr, never touches the filesystem being described (so the drive
need not be mounted), and never writes.

    query --database DB [--database DB ...] SUBCOMMAND [OPTIONS] ...
    query --database DB [--database DB ...] -i

--database belongs to query itself, before the subcommand (moved there
2027-01-01): every subcommand needs a database -- that is what query is
for -- so the databases are opened and checked once, here, and handed to
whichever subcommand runs. Subcommands do not take --database themselves;
that was considered and deferred until some subcommand truly needs it.
With -i (interactive mode, added 2027-01-01; see the "Interactive mode"
comment below), the databases are opened once and subcommands are read at
a "CWD > " prompt instead, with a current directory of its own (cd,
pushd, popd, dirs, pwd); -i with a subcommand is an error. Subcommands so far:

    du    sizes of a path and its immediate children, like du(1)
    ls    a directory's contents, like a simple ls(1): -l -t -r -F -a

query du (added 2027-01-01, design settled in discussion that day):

    query --database DB [--database DB ...] du [-a] [--sort size] PATH...

For each PATH, prints the size of every immediate child (files and
directories, one level deep) and then of PATH itself -- du's order, the
path last as the total. A PATH that is a file prints one line. Each line is

    <du -h size>  <bytes>  <path>

The first column is exactly what GNU `du -h --apparent-size` prints (powers
of 1024; K, M, G, T, ... suffixes; one decimal below 10; always rounded up;
bare bytes below 1K), the second the plain byte count. Sizes are a simple
sum of the files' recorded sizes (files.size) -- no block rounding, no
directory overhead, and every row counts, so a hard-linked file counts once
per name.

What the database knows: a file is a files row; a directory is derived --
it exists iff at least one stamped file lies beneath it (the --prune-dirs
and refind rule), so empty directories and unstamped files are invisible.
Absolute paths are normpath(mount point + rel_path), as in refind, so the
macOS firmlink form (rel_path escaping /System/Volumes/Data) lands where
the user knows it. A path above a recorded mount point is a directory too
(/Volumes holds the mount /Volumes/tank1 as its child tank1).

Missing sizes: sumtag records sizes only on --locate runs, so a row may have
none. Such a file counts as 0 bytes. If any file under PATH lacks a size,
"some files have no size data" is reported on stderr; if none has one,
"No size data available." is reported instead. Neither changes the exit
status.

Hidden children (added 2027-01-01): like ls, a child whose name begins with
'.' gets no line of its own unless -a/--all is given -- but its size still
counts in PATH's total, so the total is always the path's true size and the
visible lines may add up to less. A PATH named explicitly is always shown,
dot-named or not.

Order: children in sumtag's walker order (case-insensitive, raw name as
the tie-break), then PATH. --sort size orders the children largest first
(name breaks ties); PATH still comes last.

Several databases: each PATH is answered by the one database that
knows it. A PATH two databases know is refused ("pass only one of them") --
they may disagree, and summing both would double-count (dedupe's and
dbmerge's partition rule). Every database is opened read-only and checked
before any PATH is answered; the same file given twice is refused.

Exit status (house 0/1/2): 0 = every PATH answered; 1 = some PATH is in no
database (the others are still answered); 2 = an error (a missing or
non-sumtag database, a PATH known to two databases). Ctrl-C exits 130; a
broken pipe (`query du ... | head`) exits quietly.

Usage:
    query --database archive.sqlite du /Volumes/tank1/photos
    query --database archive.sqlite du --sort size /Volumes/tank1
    query --database tank1.sqlite --database tank2.sqlite du /Volumes/tank2
    query --database archive.sqlite -i
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import grp
import os
import pwd
import shlex
import shutil
import sqlite3
import stat
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

EXIT_OK = 0
EXIT_UNKNOWN = 1        # some PATH is in no database
EXIT_ERRORS = 2
EXIT_INTERRUPTED = 130  # Ctrl-C (128 + SIGINT, the shell convention)

_UNITS = "KMGTPEZYRQ"

# Rows whose rel_path escapes its mount (the macOS firmlink form,
# ../../../Users/...) live outside the mount's own tree; they sort between
# these two bounds ('0' is the character after '/').
_ESC_LO, _ESC_HI = "../", "..0"


def du_human(n: int) -> str:
    """A byte count as GNU `du -h --apparent-size` prints it.

    The value is always rounded UP, one decimal is shown below 10, and
    anything under 1K is bare bytes. A value that rounds up to 1024 of a
    unit carries into the next one (1048575 is 1.0M, as GNU prints it --
    uutils du, Ubuntu's default since 25.10, prints 1024K). Integer
    arithmetic throughout, so no float error at a unit boundary.
    """
    if n < 1024:
        return str(n)
    k, scale = 0, 1024
    while n >= scale * 1024 and k < len(_UNITS) - 1:
        k += 1
        scale *= 1024
    while True:
        tenths = -(-n * 10 // scale)  # ceiling
        if tenths < 100:
            return f"{tenths // 10}.{tenths % 10}{_UNITS[k]}"
        whole = -(-n // scale)
        if whole < 1024 or k == len(_UNITS) - 1:
            return f"{whole}{_UNITS[k]}"
        k += 1  # rounded up to a full 1024: carry into the next unit
        scale *= 1024


# The columns one file row contributes, in this order (Tally.take).
_ROW = "size, mode, nlink, uid, gid, file_mtime"


@dataclass
class Tally:
    """One listed entry: the accumulated size of the rows at or beneath
    it, their newest mtime, and -- for a file -- its recorded stat
    fields (ls -l). mode/nlink/uid/gid are None for a directory (it has
    no row) or a file whose row --locate never filled in."""
    is_dir: bool
    files: int = 0      # rows counted
    size: int = 0       # sum of the known sizes
    unsized: int = 0    # rows with no recorded size (counted as 0)
    mtime: str | None = None  # newest file_mtime (ISO 8601; sorts as text)
    unstat: int = 0     # rows with no recorded stat fields (no --locate)
    mode: int | None = None
    nlink: int | None = None
    uid: int | None = None
    gid: int | None = None

    def add(self, files: int, size: int, unsized: int,
            mtime: str | None = None, unstat: int = 0) -> None:
        self.files += files
        self.size += size
        self.unsized += unsized
        self.unstat += unstat
        if mtime is not None and (self.mtime is None or mtime > self.mtime):
            self.mtime = mtime

    def take(self, size, mode, nlink, uid, gid, mtime) -> None:
        """Add one file row (the _ROW columns)."""
        self.add(1, size or 0, int(size is None), mtime, int(mode is None))
        if not self.is_dir:
            self.mode, self.nlink, self.uid, self.gid = mode, nlink, uid, gid


@dataclass
class Answer:
    """What one database knows about one PATH: either it is a file
    (``file`` set) or a directory with ``children``."""
    file: Tally | None
    children: dict[str, Tally]

    @property
    def known(self) -> bool:
        return self.file is not None or bool(self.children)


def _under(path: str, top: str) -> str | None:
    """The part of ``path`` below ``top`` ('' when equal), or None."""
    if path == top:
        return ""
    prefix = "/" if top == "/" else top + "/"
    return path[len(prefix):] if path.startswith(prefix) else None


def _escapes(rel: str) -> bool:
    """Whether a relpath leaves its base (".." or "../..."), as opposed to
    merely starting with two dots (a child named "..foo")."""
    return rel == ".." or rel.startswith("../")


def _is_sumtag_db(conn: sqlite3.Connection) -> bool:
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    return {"mountpoints", "files"} <= names


def _group(conn, mp_id: int, where: str, params: list, cut: int,
           children: dict[str, Tally], detail: bool = False) -> None:
    """Aggregate rows into ``children`` by the first component of
    rel_path[cut:], in SQL -- archive-scale trees are tens of millions of
    rows, and grouping in C beats a Python loop by a wide margin."""
    # With ``detail`` (ls -l/-t), also the newest mtime and stat fields. A
    # file child's group is its one row, so MAX() of a stat column is
    # simply that file's value; for a directory child they are unused.
    # du skips them: ~10% of a whole-mount scan, for columns it never uses.
    extra = ("MAX(file_mtime), COUNT(*) - COUNT(mode), MAX(mode), "
             "MAX(nlink), MAX(uid), MAX(gid)" if detail else
             "NULL, 0, NULL, NULL, NULL, NULL")
    sql = f"""
        SELECT substr(t, 1, instr(t || '/', '/') - 1) AS child,
               MAX(instr(t, '/') > 0), COUNT(*),
               COALESCE(SUM(size), 0), COUNT(*) - COUNT(size), {extra}
          FROM (SELECT substr(rel_path, ?) AS t, size, file_mtime, mode,
                       nlink, uid, gid FROM files
                 WHERE mountpoint_id = ? AND {where})
         GROUP BY child"""
    for (child, is_dir, files, size, unsized, mtime, unstat,
         mode, nlink, uid, gid) in conn.execute(
            sql, [cut + 1, mp_id, *params]):
        tally = children.setdefault(child, Tally(bool(is_dir)))
        tally.add(files, size, unsized, mtime, unstat)
        if not tally.is_dir:
            tally.mode, tally.nlink, tally.uid, tally.gid = \
                mode, nlink, uid, gid


def answer(conn: sqlite3.Connection, target: str,
           detail: bool = False) -> Answer:
    """Everything one database knows at and immediately below ``target``
    (a normalized absolute path). Sizes always; with ``detail``, also each
    child's newest mtime and a file child's stat fields (ls -l, ls -t)."""
    ans = Answer(None, {})
    for mp_id, mount in conn.execute("SELECT id, path FROM mountpoints"):
        mount = "/" + os.path.normpath(mount).lstrip("/")
        rel_t = os.path.relpath(target, mount)
        not_escaping = "NOT (rel_path >= ? AND rel_path < ?)"

        # The mount's own (non-escaping) rows.
        if rel_t == ".":
            _group(conn, mp_id, not_escaping, [_ESC_LO, _ESC_HI], 0,
                   ans.children, detail)
        elif not _escapes(rel_t):
            row = conn.execute(
                f"SELECT {_ROW} FROM files WHERE mountpoint_id = ? "
                f"AND rel_path = ?", (mp_id, rel_t)).fetchone()
            if row is not None:
                if ans.file is None:
                    ans.file = Tally(False)
                ans.file.take(*row)
            _group(conn, mp_id, "rel_path >= ? AND rel_path < ?",
                   [rel_t + "/", rel_t + "0"], len(rel_t) + 1, ans.children,
                   detail)
        else:
            below = _under(mount, target)
            if below:  # the mount sits beneath target: one child holds it
                files, size, unsized, mtime, unstat = conn.execute(
                    f"SELECT COUNT(*), COALESCE(SUM(size), 0), "
                    f"COUNT(*) - COUNT(size), MAX(file_mtime), "
                    f"COUNT(*) - COUNT(mode) FROM files "
                    f"WHERE mountpoint_id = ? AND {not_escaping}",
                    (mp_id, _ESC_LO, _ESC_HI)).fetchone()
                if files:
                    name = below.split("/", 1)[0]
                    ans.children.setdefault(name, Tally(True)).add(
                        files, size, unsized, mtime, unstat)

        # Escaping rows (the firmlink form): few, so placed one by one.
        for path, *row in _escaping_rows(conn, mp_id, mount):
            tail = _under(path, target)
            if tail is None:
                continue
            if tail == "":
                if ans.file is None:
                    ans.file = Tally(False)
                ans.file.take(*row)
            else:
                name, sep, _ = tail.partition("/")
                ans.children.setdefault(name, Tally(bool(sep))).take(*row)
    return ans


# Cheap lookups, for the prompt's cd and Tab completion (added 2027-01-01).
# answer() sums every row beneath a path -- right for du, far too slow to run
# on each cd or Tab press over a whole volume. These follow answer()'s rules
# exactly (file rows, derived directories, directories above a mount, the
# escaping firmlink rows) but touch only what they must.

def _has_own_rows(conn, mp_id: int) -> bool:
    """Whether a mount has any non-escaping rows: two index probes, either
    side of the escaping range."""
    return conn.execute(
        "SELECT EXISTS (SELECT 1 FROM files WHERE mountpoint_id = ? AND "
        "rel_path < ?) OR EXISTS (SELECT 1 FROM files WHERE mountpoint_id "
        "= ? AND rel_path >= ?)", (mp_id, _ESC_LO, mp_id, _ESC_HI)
    ).fetchone()[0] == 1


def _escaping_rows(conn, mp_id: int, mount: str):
    """The mount's escaping rows, each as (absolute path, *_ROW columns):
    placed one by one, in Python."""
    for rel, *row in conn.execute(
            f"SELECT rel_path, {_ROW} FROM files WHERE mountpoint_id = ? "
            f"AND rel_path >= ? AND rel_path < ?",
            (mp_id, _ESC_LO, _ESC_HI)):
        yield (os.path.normpath(mount + "/" + rel), *row)


def _mounts(conn):
    for mp_id, mount in conn.execute("SELECT id, path FROM mountpoints"):
        yield mp_id, "/" + os.path.normpath(mount).lstrip("/")


def probe(conn: sqlite3.Connection, target: str) -> tuple[bool, bool]:
    """(is a file, is a directory) for ``target`` in one database -- a few
    index probes per mount, never a scan of what lies beneath."""
    is_file = is_dir = False
    for mp_id, mount in _mounts(conn):
        rel_t = os.path.relpath(target, mount)
        if rel_t == ".":
            is_dir = is_dir or _has_own_rows(conn, mp_id)
        elif not _escapes(rel_t):
            is_file = is_file or conn.execute(
                "SELECT EXISTS (SELECT 1 FROM files WHERE mountpoint_id = ? "
                "AND rel_path = ?)", (mp_id, rel_t)).fetchone()[0] == 1
            is_dir = is_dir or conn.execute(
                "SELECT EXISTS (SELECT 1 FROM files WHERE mountpoint_id = ? "
                "AND rel_path >= ? AND rel_path < ?)",
                (mp_id, rel_t + "/", rel_t + "0")).fetchone()[0] == 1
        elif _under(mount, target):  # target lies above the mount
            is_dir = is_dir or _has_own_rows(conn, mp_id)
        for path, *_ in _escaping_rows(conn, mp_id, mount):
            tail = _under(path, target)
            if tail == "":
                is_file = True
            elif tail is not None:
                is_dir = True
    return is_file, is_dir


def children(conn: sqlite3.Connection, target: str, start: str = ""
             ) -> dict[str, Tally]:
    """``target``'s immediate children whose names begin with ``start``:
    each a Tally giving only is_dir and, for a file, its recorded mode --
    what completion and a plain ls (or ls -F) need. No sizes or times:
    those need answer()'s summing pass.

    One index seek per child: from the first row at or after the prefix,
    take its first component, then jump past that child's whole subtree
    (to name + '0', '0' being the character after '/'), so a child holding
    a million files costs what a child holding one does."""
    found: dict[str, Tally] = {}

    def add(name: str, is_dir: bool, mode: int | None = None) -> None:
        tally = found.get(name)
        if tally is None:
            found[name] = tally = Tally(is_dir)
        elif is_dir:
            tally.is_dir, tally.mode = True, None
        if not tally.is_dir and mode is not None:
            tally.mode = mode

    for mp_id, mount in _mounts(conn):
        rel_t = os.path.relpath(target, mount)
        if rel_t == ".":
            prefix = ""
        elif not _escapes(rel_t):
            prefix = rel_t + "/"
        else:
            prefix = None
            below = _under(mount, target)
            if below and below.startswith(start) and \
                    _has_own_rows(conn, mp_id):
                add(below.split("/", 1)[0], True)
        if prefix is not None:
            want = prefix + start
            at, op = want, ">="
            while True:
                row = conn.execute(
                    f"SELECT rel_path, mode FROM files WHERE mountpoint_id "
                    f"= ? AND rel_path {op} ? ORDER BY rel_path LIMIT 1",
                    (mp_id, at)).fetchone()
                if row is None or not row[0].startswith(want):
                    break
                rel, mode = row
                name, sep, _ = rel[len(prefix):].partition("/")
                if prefix == "" and name == "..":  # escaping: placed below
                    at, op = _ESC_HI, ">="
                    continue
                if name:
                    add(name, bool(sep), None if sep else mode)
                if sep:
                    at, op = prefix + name + "0", ">="
                else:
                    at, op = rel, ">"
        for path, _size, mode, *_ in _escaping_rows(conn, mp_id, mount):
            tail = _under(path, target)
            if tail:
                name, sep, _ = tail.partition("/")
                if name.startswith(start):
                    add(name, bool(sep), None if sep else mode)
    return found


def child_names(conn: sqlite3.Connection, target: str, start: str = ""
                ) -> dict[str, bool]:
    """``children()`` reduced to name -> is a directory."""
    return {n: t.is_dir for n, t in children(conn, target, start).items()}


# How often (in SQLite virtual-machine operations) a long query hands control
# back to Python. A big GROUP BY is one long C call, and Python only notices
# Ctrl-C between its own instructions -- without this hook, Ctrl-C during
# `du` on a whole volume waited for the query to finish. The hook does
# nothing itself; running it lets the pending KeyboardInterrupt fire, which
# aborts the query with SQLITE_INTERRUPT (see _du). Measured: no cost at
# 1000, well within noise at this interval; the abort lands in milliseconds.
PROGRESS_OPS = 10_000


def _let_signals_in() -> int:
    return 0  # 0 = carry on; a pending Ctrl-C raises here and aborts the query


@contextlib.contextmanager
def _interruptible():
    """Turn SQLite's SQLITE_INTERRUPT -- how a Ctrl-C noticed by the
    progress hook surfaces -- back into KeyboardInterrupt."""
    try:
        yield
    except sqlite3.DatabaseError as e:
        if getattr(e, "sqlite_errorname", None) == "SQLITE_INTERRUPT":
            raise KeyboardInterrupt from None
        raise


def _open_dbs(paths: list[str]) -> list[tuple[str, sqlite3.Connection]] | str:
    """Open and check every database before anything is answered; an error
    message instead if any is missing, unusable, or given twice."""
    seen: dict[str, str] = {}
    for path in paths:
        rp = os.path.realpath(path)
        if rp in seen:
            return f"{path}: same database as {seen[rp]}; give it only once"
        seen[rp] = path
    conns: list[tuple[str, sqlite3.Connection]] = []
    for path in paths:
        if not os.path.exists(path):
            err = f"{path}: no such database"
        else:
            try:
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                conns.append((path, conn))
                err = None if _is_sumtag_db(conn) else (
                    f"{path}: not a sumtag database (no mountpoints/files "
                    f"tables)")
                # Only after the check: an interrupt there must not read as
                # a broken database (main handles Ctrl-C while opening).
                conn.set_progress_handler(_let_signals_in, PROGRESS_OPS)
            except sqlite3.DatabaseError as e:
                err = f"{path}: {e}"
        if err is not None:
            for _, c in conns:
                c.close()
            return err
    return conns


def absolute(given: str, cwd: str | None = None) -> str:
    """``given`` as a normalized absolute path: relative to ``cwd`` (the
    prompt's current directory) if given, else to the real working
    directory. Always exactly one leading slash (normpath keeps two)."""
    path = os.path.join(cwd, given) if cwd else os.path.abspath(given)
    return "/" + os.path.normpath(path).lstrip("/")


def _du(args, conns: list[tuple[str, sqlite3.Connection]]) -> int:
    code = EXIT_OK
    try:
        for given in args.paths:
            target = absolute(given, getattr(args, "cwd", None))
            try:
                found = [(db, a) for db, conn in conns
                         if (a := answer(conn, target)).known]
            except sqlite3.DatabaseError as e:
                if getattr(e, "sqlite_errorname", None) == "SQLITE_INTERRUPT":
                    raise KeyboardInterrupt from None  # Ctrl-C mid-query
                print(f"query: {e}", file=sys.stderr)
                return EXIT_ERRORS
            if not found:
                print(f"query: {given}: not in any database", file=sys.stderr)
                code = max(code, EXIT_UNKNOWN)
                continue
            if len(found) > 1:
                names = ", ".join(db for db, _ in found)
                print(f"query: {given}: known to more than one database "
                      f"({names}); pass only one of them", file=sys.stderr)
                code = EXIT_ERRORS
                continue
            _print_answer(target, found[0][1], args.sort, args.all)
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    except BrokenPipeError:
        # `query du ... | head`: the reader left. Point stdout at devnull so
        # the interpreter's exit-time flush doesn't complain again.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return code


def _print_answer(target: str, ans: Answer, sort: str | None,
                  show_all: bool = False) -> None:
    """One PATH's block: children (walker order, or largest first under
    --sort size), then the path itself; then any missing-size note. Hidden
    (dot-named) children are listed only with ``show_all``, but always
    count in the total."""
    if ans.file is not None:
        lines = [(ans.file, target)]
        total = ans.file
    else:
        names = sorted((n for n in ans.children
                        if show_all or not n.startswith(".")),
                       key=lambda n: (n.casefold(), n))
        if sort == "size":
            names.sort(key=lambda n: -ans.children[n].size)  # stable: ties by name
        base = "" if target == "/" else target
        lines = [(ans.children[n], f"{base}/{n}") for n in names]
        total = Tally(True)
        for t in ans.children.values():
            total.add(t.files, t.size, t.unsized)
        lines.append((total, target))

    human = [du_human(t.size) for t, _ in lines]
    hw = max(len(h) for h in human)
    bw = max(len(str(t.size)) for t, _ in lines)
    out = [f"{h:>{hw}}  {t.size:>{bw}}  {p}" for h, (t, p) in zip(human, lines)]
    print("\n".join(out), flush=True)

    if total.unsized == total.files:
        print(f"query: {target}: No size data available.", file=sys.stderr)
    elif total.unsized:
        print(f"query: {target}: some files have no size data",
              file=sys.stderr)


# --- query ls -----------------------------------------------------------------
#
# query ls (added 2027-01-01, design settled in discussion that day): a
# simplified ls(1) over what the databases know, with -l, -t, -r, -F, -a.
#
#   A directory PATH lists its immediate children by name; a file PATH lists
#   itself, as given. With several PATHs, files come first (sorted like any
#   listing), then each directory in the order given, under a "PATH:"
#   heading, blank lines between (ls's layout).
#   Columns to a terminal, one name per line otherwise; -l is always one
#   entry per line. Dot-names only with -a.
#
#   -l: mode, links, owner, group, size, mtime, name. Files show their
#   recorded stat fields (--locate runs record them; missing ones show as
#   ?, with one note on stderr); owner and group are names when this
#   machine knows the ids, else numbers. A directory has no row, so its
#   mode, links, owner, and group show as ?; its size is the total of the
#   files beneath it (as du) and its time the newest file mtime beneath it
#   -- a stand-in for the directory's own, documented as such.
#   -t: newest first, by that same time; -r reverses whatever order.
#   -F: / for a directory, * for a file whose recorded mode is executable;
#   from the database alone (query never touches the filesystem), so no @.
#   The classify setting (on|off|auto) makes it the default; --no-classify
#   turns it off for one command.
#
#   Cost: plain ls and ls -F make one index seek per child (children());
#   -l and -t need sizes and times beneath each child directory, which is
#   du's summing pass (answer(detail=True)).
#
#   Several databases and exit codes follow du: a PATH two databases know
#   is refused; 0 / 1 (some PATH in no database) / 2 (error).

_SIX_MONTHS = timedelta(days=365.2425 / 2)


def _tty() -> bool:
    return sys.stdout.isatty()


def _indicator(t: Tally) -> str:
    if t.is_dir:
        return "/"
    if t.mode is not None and stat.S_ISREG(t.mode) and t.mode & 0o111:
        return "*"
    return ""


def _owner(uid: int | None) -> str:
    if uid is None:
        return "?"
    try:
        return pwd.getpwuid(uid).pw_name
    except (KeyError, OverflowError):
        return str(uid)


def _group_name(gid: int | None) -> str:
    if gid is None:
        return "?"
    try:
        return grp.getgrgid(gid).gr_name
    except (KeyError, OverflowError):
        return str(gid)


def ls_time(mtime: str | None, now: datetime | None = None) -> str:
    """An ISO 8601 UTC timestamp as ls -l shows it, in local time: "Jan  1
    12:34" within the last six months, else "Jan  1  2025"."""
    if mtime is None:
        return "?" * 12
    try:
        when = datetime.fromisoformat(mtime.replace("Z", "+00:00"))
    except ValueError:
        return "?" * 12
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    local = when.astimezone()
    recent = now - _SIX_MONTHS < when <= now
    tail = f"{local:%H:%M}" if recent else f" {local.year}"
    return f"{local:%b} {local.day:>2} {tail}"


def _ordered(entries: list[tuple[str, Tally]], args) -> list[tuple[str, Tally]]:
    entries = sorted(entries, key=lambda e: _walker_key(e[0]))
    if args.time:  # newest first; stable, so names break ties
        entries.sort(key=lambda e: e[1].mtime or "", reverse=True)
    if args.reverse:
        entries.reverse()
    return entries


def _long_lines(entries: list[tuple[str, Tally]], args) -> list[str]:
    rows = []
    for name, t in entries:
        if t.is_dir:
            cols = ["d?????????", "?", "?", "?", str(t.size)]
        else:
            cols = [stat.filemode(t.mode) if t.mode is not None
                    else "-?????????",
                    "?" if t.nlink is None else str(t.nlink),
                    _owner(t.uid), _group_name(t.gid),
                    "?" if t.unsized else str(t.size)]
        rows.append((cols, ls_time(t.mtime),
                     name + (_indicator(t) if args.classify else "")))
    width = [max(len(r[0][i]) for r in rows) for i in range(5)]
    return [f"{c[0]} {c[1]:>{width[1]}} {c[2]:<{width[2]}} "
            f"{c[3]:<{width[3]}} {c[4]:>{width[4]}} {when} {name}"
            for c, when, name in rows]


def _print_block(entries: list[tuple[str, Tally]], args) -> None:
    entries = _ordered(entries, args)
    if not entries:
        return
    if args.long:
        lines = _long_lines(entries, args)
    else:
        names = [n + (_indicator(t) if args.classify else "")
                 for n, t in entries]
        lines = (columns(names, shutil.get_terminal_size().columns)
                 if _tty() else names)
    print("\n".join(lines), flush=True)


def _stat_note(given: str, entries: list[tuple[str, Tally]]) -> None:
    """ls -l's counterpart of du's missing-size note: rows beneath what was
    listed that --locate never filled in."""
    rows = sum(t.files for _, t in entries)
    missing = sum(max(t.unstat, t.unsized) for _, t in entries)
    if not rows or not missing:
        return
    if missing >= rows:
        print(f"query: {given}: No stat data available (sumtag --locate "
              f"records it); those fields show as ?", file=sys.stderr)
    else:
        print(f"query: {given}: some files have no stat data (sumtag "
              f"--locate records it); those fields show as ?",
              file=sys.stderr)


def _ls(args, conns: list[tuple[str, sqlite3.Connection]]) -> int:
    detail = args.long or args.time
    cwd = getattr(args, "cwd", None)
    code = EXIT_OK
    files: list[tuple[str, Tally]] = []  # (name as given, tally)
    dirs: list[tuple[str, list[tuple[str, Tally]]]] = []
    try:
        with _interruptible():
            for given in args.paths:
                target = absolute(given, cwd)
                known = [(db, conn, kind) for db, conn in conns
                         if any(kind := probe(conn, target))]
                if not known:
                    print(f"query: {given}: not in any database",
                          file=sys.stderr)
                    code = max(code, EXIT_UNKNOWN)
                    continue
                if len(known) > 1:
                    names = ", ".join(db for db, _, _ in known)
                    print(f"query: {given}: known to more than one database "
                          f"({names}); pass only one of them",
                          file=sys.stderr)
                    code = EXIT_ERRORS
                    continue
                _, conn, (_is_file, is_dir) = known[0]
                if not is_dir:
                    found = answer(conn, target, detail=True).file
                    files.append((given, found))
                    continue
                kids = (answer(conn, target, detail=True).children if detail
                        else children(conn, target))
                dirs.append((given, [(n, t) for n, t in kids.items()
                                     if args.all or not n.startswith(".")]))

        headings = len(args.paths) > 1
        first = True
        if files:
            _print_block(files, args)
            if args.long:
                _stat_note(", ".join(g for g, _ in files), files)
            first = False
        for given, entries in dirs:  # directories in the order given
            if not first:
                print()
            if headings:
                print(f"{given}:", flush=True)
            _print_block(entries, args)
            if args.long:
                _stat_note(given, entries)
            first = False
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except sqlite3.DatabaseError as e:
        print(f"query: {e}", file=sys.stderr)
        return EXIT_ERRORS
    return code


def _add_subcommands(sub, prefix: str, interactive: bool = False) -> None:
    """Define every subcommand on ``sub``. Shared by the command line and
    the interactive prompt, so a subcommand parses exactly the same in
    both; ``prefix`` is what its usage lines start with ("query " on the
    command line, nothing at the prompt, where the user types "du ...").
    At the prompt (``interactive``) du's PATH is optional and defaults to
    the current directory, as du(1)'s does."""
    du = sub.add_parser(
        "du", prog=f"{prefix}du",
        help="sizes of a path and its immediate children, like du(1)",
        description="Print the size of each immediate child of each PATH, "
                    "then of PATH itself, from the sizes the database "
                    "recorded: a du -h style size, then plain bytes. "
                    "Files without a recorded size count as 0."
                    + (" With no PATH, the current directory."
                       if interactive else ""))
    du.add_argument("-a", "--all", action="store_true",
                    help="also list children whose names begin with '.' "
                         "(they always count in the total)")
    du.add_argument("--sort", choices=["name", "size"],
                    help=_SORT_HELP["du"])
    du.add_argument("paths", metavar="PATH", nargs="*" if interactive else "+",
                    default=["."],
                    help="a file or directory, spelled as sumtag recorded it")
    du.set_defaults(func=_du)

    ls = sub.add_parser(
        "ls", prog=f"{prefix}ls",
        help="list a directory's contents, like a simple ls(1)",
        description="List each PATH: a directory's immediate children, or "
                    "a file itself, from what the database recorded. A "
                    "directory's size (-l) is the total beneath it and its "
                    "time the newest file time beneath it."
                    + (" With no PATH, the current directory."
                       if interactive else ""))
    ls.add_argument("-l", dest="long", action="store_true",
                    help="long listing: mode, links, owner, group, size, "
                         "time, name (? where the database has no value)")
    ls.add_argument("-t", dest="time", action="store_true",
                    help="sort by time, newest first")
    ls.add_argument("-r", dest="reverse", action="store_true",
                    help="reverse the order")
    ls.add_argument("-F", "--classify", dest="classify",
                    action="store_const", const=True, default=None,
                    help=_CLASSIFY_HELP)
    ls.add_argument("--no-classify", dest="classify",
                    action="store_const", const=False,
                    help="no indicators, whatever the classify setting says")
    ls.add_argument("-a", "--all", action="store_true",
                    help="also list entries whose names begin with '.'")
    ls.add_argument("paths", metavar="PATH", nargs="*" if interactive else "+",
                    default=["."],
                    help="a file or directory, spelled as sumtag recorded it")
    ls.set_defaults(func=_ls)


# --- Settings -----------------------------------------------------------------
#
# Settings (added 2027-01-01, design settled in discussion that day): standing
# defaults -- `sort` and `classify` for the commands' options, and
# `completion-ignore-case` for Tab completion at the prompt (which otherwise
# follows ~/.inputrc where GNU readline's settings can be read; see
# _adopt_inputrc). They come from
# ~/.queryrc (both modes) and from `set` at the prompt, never from the one-shot
# command line -- there, an option on the command itself says it better.
#
#   Precedence: a command's own option, then `set` at the prompt, then
#   ~/.queryrc, then the command's built-in default.
#   sort KEY: the default for --sort (du). Checked against every command's
#   sort keys, so a typo fails; a command lacking KEY keeps its built-in
#   order (name).
#   classify on|off|auto (added 2027-01-01, same day): the default for -F
#   (ls). auto is GNU's --classify=auto: indicators only when standard
#   output is a terminal, so a pipe gets plain names. --no-classify turns
#   it off for one command, the way --sort name overrides sort size.
#   VALUE default restores a setting's built-in (sort: name; classify: off).
#   A setting applies to every command that has its option and is ignored
#   by the rest. Prompt changes last for the session only: query never
#   writes ~/.queryrc.
#   ~/.queryrc holds set lines, blank lines, and # comments. A bad line is
#   reported (query: ~/.queryrc:3: ...) and skipped; the run goes on.
#   QUERYRC names another file instead; empty means none (scripts, tests).

RC_FILE = "~/.queryrc"
_SORT_DEFAULT = "name"  # every command's built-in order, so far
_SORT_HELP = {  # each command's --sort help, before the effective default
    "du": "order the children: name, or size (largest first)",
}
_CLASSIFY_VALUES = ("on", "off", "auto")
_CLASSIFY_HELP = "append / to directories and * to executables"


def _sort_keys(sub: argparse.ArgumentParser) -> list[str]:
    for action in sub._actions:
        if "--sort" in action.option_strings:
            return list(action.choices or [])
    return []


def _has_classify(sub: argparse.ArgumentParser) -> bool:
    return any("--classify" in a.option_strings for a in sub._actions)


class Settings:
    """The session's settings, each with where its value came from."""

    NAMES = ("classify", "completion-ignore-case", "sort")

    def __init__(self, commands: dict[str, argparse.ArgumentParser]):
        # The sort keys any command knows: what `set sort` accepts.
        self.keys = sorted({k for sub in commands.values()
                            for k in _sort_keys(sub)})
        # A value of None means the built-in default.
        self.values: dict[str, str | None] = dict.fromkeys(self.NAMES)
        self.sources = dict.fromkeys(self.NAMES, "built in")
        self._parsers: list[dict[str, argparse.ArgumentParser]] = []
        # What GNU readline's own completion-ignore-case / completion-map-case
        # say (from ~/.inputrc), when they can be read: the built-in default
        # for completion-ignore-case follows them. None: not readable (no
        # terminal, or libedit, as on macOS) -- then off.
        self.readline: dict[str, bool | None] = {
            "completion-ignore-case": None, "completion-map-case": None}

    def choices(self, name: str) -> list[str]:
        """What ``set name`` accepts (for completion)."""
        values = {"sort": self.keys, "classify": list(_CLASSIFY_VALUES),
                  "completion-ignore-case": ["on", "off"]}[name]
        return [*values, "default"]

    def check(self, name: str, value: str) -> str | None:
        """Why ``set name value`` is refused, or None."""
        if name not in self.NAMES:
            return (f"no such setting: {name} "
                    f"(settings: {', '.join(self.NAMES)})")
        if value == "default":
            return None
        if name == "sort" and value not in self.keys:
            return (f"{name}: no command sorts by {value!r} "
                    f"(keys: {', '.join(self.keys)}, or default)")
        if name == "classify" and value not in _CLASSIFY_VALUES:
            return (f"{name}: expected on, off, auto, or default, not "
                    f"{value!r}")
        if name == "completion-ignore-case" and value not in ("on", "off"):
            return f"{name}: expected on, off, or default, not {value!r}"
        return None

    def set(self, name: str, value: str, source: str) -> None:
        self.values[name] = None if value == "default" else value
        self.sources[name] = source
        self.describe()

    def show(self, name: str) -> str:
        source = self.sources[name]
        if name == "completion-ignore-case" and self.values[name] is None:
            inherited = self.readline[name]
            source += (": off" if inherited is None else
                       f", following readline: {'on' if inherited else 'off'}")
        return f"{name} = {self.values[name] or 'default'}  ({source})"

    def ignore_case(self) -> tuple[bool, bool]:
        """(ignore case, and treat - and _ alike) for Tab completion: the
        setting if given, else readline's (~/.inputrc), else off.
        completion-map-case comes from readline only, and only matters
        while case is ignored -- as in readline itself."""
        value = self.values["completion-ignore-case"]
        on = (value == "on" if value is not None
              else bool(self.readline["completion-ignore-case"]))
        return on, on and bool(self.readline["completion-map-case"])

    def sort_for(self, sub: argparse.ArgumentParser) -> str | None:
        """The setting's sort key, if this command has it."""
        value = self.values["sort"]
        return value if value in _sort_keys(sub) else None

    def classify(self) -> bool:
        """Whether the classify setting asks for indicators, now."""
        value = self.values["classify"]
        return value == "on" or (value == "auto" and _tty())

    def apply(self, args, sub: argparse.ArgumentParser) -> None:
        """Fill in what the command line left unset."""
        if getattr(args, "sort", "") is None:
            args.sort = self.sort_for(sub)
        if getattr(args, "classify", "") is None:
            args.classify = self.classify()

    def attach(self, parsers: dict[str, argparse.ArgumentParser]) -> None:
        """Keep these commands' help showing the effective defaults."""
        self._parsers.append(parsers)
        self.describe()

    def describe(self) -> None:
        for parsers in self._parsers:
            for name, sub in parsers.items():
                for action in sub._actions:
                    if "--sort" in action.option_strings:
                        key = self.sort_for(sub)
                        where = f", {self.sources['sort']}" if key else ""
                        help_ = (f"{_SORT_HELP[name]}; default: "
                                 f"{key or _SORT_DEFAULT}{where}")
                    elif "--classify" in action.option_strings:
                        value = self.values["classify"]
                        where = f", {self.sources['classify']}" if value \
                            else ""
                        help_ = (f"{_CLASSIFY_HELP}; default: "
                                 f"{value or 'off'}{where}")
                    else:
                        continue
                    action.help = help_.replace("%", "%%")


def load_rc(settings: Settings) -> None:
    """Apply ~/.queryrc (or $QUERYRC; empty: none). Problems are reported
    on stderr and skipped; a missing default file is not a problem."""
    env = os.environ.get("QUERYRC")
    if env == "":
        return
    path = env if env is not None else os.path.expanduser(RC_FILE)
    shown = env if env is not None else RC_FILE
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        if env is not None:
            print(f"query: {shown}: no such file", file=sys.stderr)
        return
    except (OSError, UnicodeDecodeError) as e:
        print(f"query: {shown}: {getattr(e, 'strerror', None) or e}",
              file=sys.stderr)
        return
    for n, line in enumerate(text.splitlines(), 1):
        where = f"{shown}:{n}"
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            words = shlex.split(stripped)
        except ValueError as e:
            print(f"query: {where}: {e}", file=sys.stderr)
            continue
        if words[0] != "set":
            print(f"query: {where}: only set lines belong here, not "
                  f"{words[0]!r}", file=sys.stderr)
            continue
        if len(words) != 3:
            print(f"query: {where}: expected: set SETTING VALUE",
                  file=sys.stderr)
            continue
        err = settings.check(words[1], words[2])
        if err:
            print(f"query: {where}: {err}", file=sys.stderr)
            continue
        settings.set(words[1], words[2], where)


# --- Interactive mode ---------------------------------------------------------
#
# query -i (added 2027-01-01, design settled in discussion that day): open
# the databases once, then read subcommands at a "CWD > " prompt.
#
#   - exit, quit, or Ctrl-D leaves; Ctrl-C at the prompt discards the line,
#     and during a command stops just that command, back to the prompt.
#   - readline editing, with history kept across sessions in
#     ~/.query_history (terminal sessions only).
#   - Tab completes subcommand names, their options, option values, and
#     paths from the databases (directories only, for cd and pushd).
#   - Lines are split the way the shell splits them (shlex: quotes work),
#     with no wildcards, pipes, or redirection. A line starting with # is a
#     comment.
#   - A mistake prints its usual message and returns to the prompt; help
#     lists the commands, help du (or du -h) shows du's options.
#   - Input that is not a terminal (query -i ... < commands.txt) runs its
#     lines in order with no prompts.
#   - The session exits 0 however its commands fared; 2 only if the
#     databases cannot be opened, before any prompt.
#
# Navigation (added 2027-01-01, same day): the session keeps a current
# directory *inside the databases* -- the process's own working directory
# never changes. It starts as the directory query was run from if some
# database knows it, else /. cd, pushd, popd, dirs, and pwd (alias cwd)
# work as in bash, minus bash's +N/-N stack forms; cd with no argument
# returns to the starting directory, cd - to the previous one. Only
# directories a database knows can be entered. Relative paths -- in du,
# in cd, in completion -- resolve against it. Navigation exists only at
# the prompt: on the command line the directory would die with the process.

HISTORY_FILE = os.path.expanduser("~/.query_history")
HISTORY_LENGTH = 1000
_LEAVE = {"exit", "quit"}
_NAVIGATION = ("cd", "pushd", "popd", "dirs", "pwd")
_SESSION = (*_NAVIGATION, "cwd", "set")  # commands that act on the session


class _PromptParser(argparse.ArgumentParser):
    """An ArgumentParser that reports instead of exiting, so a mistake at
    the prompt (or -h) returns to the prompt rather than ending the
    session. Subparsers inherit the class."""

    class Exit(Exception):
        pass

    def exit(self, status: int = 0, message: str | None = None):
        if message:
            sys.stderr.write(message)
        raise self.Exit(status)


class Session:
    """One interactive session's state: the databases and the current
    directory (with cd -'s previous one and pushd's stack)."""

    def __init__(self, conns, settings: Settings | None = None):
        self.conns = conns
        if settings is None:
            settings = Settings(_query_commands(_prompt_parser()[1]))
        self.settings = settings
        try:
            here = absolute(os.getcwd())
        except OSError:  # the working directory was deleted
            here = "/"
        self.home = here if self.kind(here)[1] else "/"
        self.cwd = self.home
        self.previous: str | None = None
        self.stack: list[str] = []  # saved directories, most recent first

    def prompt(self) -> str:
        return f"{self.cwd} > "

    def kind(self, path: str) -> tuple[bool, bool]:
        """(is a file, is a directory) in any of the databases."""
        is_file = is_dir = False
        for _, conn in self.conns:
            f, d = probe(conn, path)
            is_file, is_dir = is_file or f, is_dir or d
        return is_file, is_dir

    def names(self, path: str, start: str = "", fold=None) -> dict[str, bool]:
        """``path``'s children beginning with ``start`` -- exactly, or under
        ``fold`` (completion's case folding) when given. A folded match
        can't use one index range, so it looks up each spelling of the
        first character (f, F) and filters the rest in Python."""
        if fold is None:
            prefixes = [start]
        elif start:
            c = start[0]
            variants = {c, c.lower(), c.upper(), c.title()}
            if c in "-_":
                variants |= {"-", "_"}
            prefixes = sorted(variants)
        else:
            prefixes = [""]
        names: dict[str, bool] = {}
        for _, conn in self.conns:
            for prefix in prefixes:
                for name, is_dir in child_names(conn, path, prefix).items():
                    if fold is None or fold(name).startswith(fold(start)):
                        names[name] = names.get(name, False) or is_dir
        return names

    def _enter(self, command: str, given: str) -> str | None:
        """The directory ``given`` names, or None after saying why not."""
        target = absolute(given, self.cwd)
        is_file, is_dir = self.kind(target)
        if is_dir:
            return target
        why = "not a directory" if is_file else "not in any database"
        print(f"query: {command}: {given}: {why}", file=sys.stderr)
        return None

    def _go(self, target: str) -> None:
        if target != self.cwd:
            self.previous = self.cwd
        self.cwd = target

    def _dirs(self) -> None:
        print(" ".join([self.cwd, *self.stack]), flush=True)

    # The commands. Each takes its parsed arguments.

    def cd(self, args) -> None:
        if args.dir == "-":
            if self.previous is None:
                print("query: cd: no previous directory", file=sys.stderr)
                return
            self._go(self.previous)
            print(self.cwd, flush=True)  # bash prints where cd - went
            return
        target = self.home if args.dir is None else \
            self._enter("cd", args.dir)
        if target is not None:
            self._go(target)

    def pushd(self, args) -> None:
        if args.dir is None:  # swap the top two
            if not self.stack:
                print("query: pushd: no other directory", file=sys.stderr)
                return
            top = self.stack[0]
            self.stack[0] = self.cwd
            self._go(top)
        else:
            target = self._enter("pushd", args.dir)
            if target is None:
                return
            self.stack.insert(0, self.cwd)
            self._go(target)
        self._dirs()

    def popd(self, args) -> None:
        if not self.stack:
            print("query: popd: directory stack empty", file=sys.stderr)
            return
        self._go(self.stack.pop(0))
        self._dirs()

    def dirs(self, args) -> None:
        self._dirs()

    def pwd(self, args) -> None:
        print(self.cwd, flush=True)

    def set(self, args) -> None:
        settings = self.settings
        if args.setting is None:
            for name in settings.NAMES:
                print(settings.show(name), flush=True)
            return
        if args.value is None:
            err = settings.check(args.setting, "default")
            if err:
                print(f"query: set: {err}", file=sys.stderr)
            else:
                print(settings.show(args.setting), flush=True)
            return
        err = settings.check(args.setting, args.value)
        if err:
            print(f"query: set: {err}", file=sys.stderr)
            return
        settings.set(args.setting, args.value, "set at the prompt")


def _prompt_parser() -> tuple[_PromptParser, dict[str, argparse.ArgumentParser]]:
    """The parser for one prompt line, plus each command's own parser (for
    help and completion; cwd appears too, as pwd's alias)."""
    parser = _PromptParser(prog="", add_help=False)
    sub = parser.add_subparsers(dest="command", metavar="COMMAND",
                                required=True)
    _add_subcommands(sub, prefix="", interactive=True)
    for name, help_, arg in [
            ("cd", "change the current directory (no DIR: where the "
                   "session started; -: the previous one)", "DIR"),
            ("pushd", "save the current directory on the stack and change "
                      "to DIR (no DIR: swap the top two)", "DIR"),
            ("popd", "change to the most recently saved directory", None),
            ("dirs", "show the current directory, then the saved ones",
             None),
            ("pwd", "show the current directory (also: cwd)", None)]:
        nav = sub.add_parser(name, prog=name, help=help_, description=help_,
                             aliases=["cwd"] if name == "pwd" else [])
        if arg:
            nav.add_argument("dir", metavar=arg, nargs="?")
        nav.set_defaults(session_command=name)
    set_help = ("show or change a setting: set lists them all, set NAME "
                "shows one, set NAME VALUE changes it for this session "
                "(VALUE default restores the built-in)")
    set_ = sub.add_parser("set", prog="set", description=set_help,
                          help="show or change a setting "
                               "(set sort size; set sort default)")
    set_.add_argument("setting", metavar="NAME", nargs="?",
                      help="a setting: " + ", ".join(Settings.NAMES))
    set_.add_argument("value", metavar="VALUE", nargs="?",
                      help="for sort: a sort key; for classify: on, off, "
                           "or auto; for completion-ignore-case: on or off; "
                           "for any: default")
    set_.set_defaults(session_command="set")
    return parser, dict(sub.choices)


def _query_commands(subs: dict[str, argparse.ArgumentParser]
                    ) -> dict[str, argparse.ArgumentParser]:
    """The subcommands proper, without the prompt's session commands."""
    return {n: p for n, p in subs.items() if n not in _SESSION}


def _options(sub: argparse.ArgumentParser) -> dict[str, list[str]]:
    """A command's option strings, each mapped to the values it accepts
    (empty for a flag or a free-form value)."""
    opts = {}
    for action in sub._actions:
        for opt in action.option_strings:
            opts[opt] = list(action.choices or [])
    return opts


def _split_partial(line: str) -> tuple[list[str], str | None]:
    """``line`` (everything typed so far) split into words the way
    shlex.split would split it, except that it may end mid-word or
    mid-quote. The last word is the one being typed ('' after a space);
    also returns the quote still open at the end, if any."""
    words: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    escaped = in_word = False
    for ch in line:
        if escaped:
            if quote == '"' and ch not in '\\"':
                cur.append("\\")  # inside "", \ escapes only \ and "
            cur.append(ch)
            escaped = False
        elif quote == "'":
            if ch == "'":
                quote = None
            else:
                cur.append(ch)
        elif ch == "\\":
            escaped = in_word = True
        elif quote == '"':
            if ch == '"':
                quote = None
            else:
                cur.append(ch)
        elif ch in "'\"":
            quote, in_word = ch, True
        elif ch.isspace():
            if in_word:
                words.append("".join(cur))
                cur, in_word = [], False
        else:
            cur.append(ch)
            in_word = True
    words.append("".join(cur))
    return words, quote


def _quote(s: str, quote: str | None) -> str:
    """``s`` escaped for insertion where the quote state is ``quote``, so
    that shlex reads it back as ``s``."""
    if quote == "'":
        return s.replace("'", "'\\''")
    special = '\\"' if quote == '"' else "\\'\" \t\n"
    return "".join("\\" + c if c in special or (quote is None and c.isspace())
                   else c for c in s)


def listing_name(match: str) -> str:
    """How a completion candidate is shown when several are listed: just
    its last component, unescaped, with a '/' for a directory -- bash's
    display, not the whole path being typed."""
    word = _split_partial(match.rstrip(" "))[0][-1]
    is_dir = word.endswith("/")
    name = word.rstrip("/").rpartition("/")[2] or word
    return name + "/" if is_dir and not name.endswith("/") else name


def columns(names: list[str], width: int) -> list[str]:
    """``names`` laid out in columns down, then across, as readline lists
    completions."""
    cell = max(len(n) for n in names) + 2
    across = max(1, width // cell)
    down = -(-len(names) // across)
    return ["".join(names[c * down + r].ljust(cell)
                    for c in range(across) if c * down + r < len(names)
                    ).rstrip() for r in range(down)]


def _walker_key(name: str):
    return name.casefold(), name


def complete(line: str, text: str, subs: dict[str, argparse.ArgumentParser],
             session: Session | None = None) -> list[str]:
    """Tab-completion replacements for ``text``, the tail of ``line``
    (everything typed so far) after its last space. Each replacement is
    ``text`` plus what completes the word, escaped to match however the
    word was typed (backslashes, or inside open quotes), plus a space -- or
    a '/' for a directory, so the next Tab continues into it.

    The first word completes to a command; later words to the command's
    options, the values of the option just before them, or paths from the
    databases (du, ls: files and directories; cd, pushd: directories
    only). As in a shell, names beginning with '.' are offered only once a
    '.' has been typed.

    With completion-ignore-case (the setting, or readline's), matching
    ignores case -- and, with readline's completion-map-case, treats '-'
    and '_' alike -- and the replacement takes the match's own spelling:
    `du /tank/my` completes to `/tank/My\\ Photos/`. Only the part of the
    word after its last unquoted space can be respelled (readline replaces
    no more), so a match whose earlier part differs in case is dropped
    rather than offered misspelled."""
    words, quote = _split_partial(line)
    word, before = words[-1], words[:-1]
    ignore, map_case = (session.settings.ignore_case() if session
                        else (False, False))

    def fold(s: str) -> str:
        s = s.casefold()
        return s.replace("_", "-") if map_case else s

    def match(c: str) -> bool:
        return fold(c).startswith(fold(word)) if ignore else c.startswith(word)

    # The typed part readline will replace (text) as a tail of the word's
    # value: text minus an opening quote, when text holds no escapes.
    tail = text[1:] if quote and text.startswith(quote) else text
    respell = ignore and "\\" not in tail and word.endswith(tail)
    kept = len(word) - len(tail)  # value chars before text: stay as typed

    def finish(cands: list[tuple[str, str]]) -> list[str]:
        """(completed word, what follows it) -> replacements for text."""
        closing = quote or ""
        out = []
        for c, after in cands:
            end = after if after == "/" else closing + after
            if c.startswith(word):  # typed exactly: just add the rest
                out.append(text + _quote(c[len(word):], quote) + end)
            elif respell and c[:kept] == word[:kept] and \
                    len(fold(c[:len(word)])) == len(fold(word)):
                out.append(text[:len(text) - len(tail)]
                           + _quote(c[kept:], quote) + end)
        return out

    if not before:
        names = sorted(set(subs) | {"exit", "help", "quit"})
        return finish([(n, " ") for n in names if match(n)])
    first = before[0]
    if first == "help":
        return finish([(n, " ") for n in sorted(subs) if match(n)]
                      if len(before) == 1 else [])
    sub = subs.get(first)
    if sub is None:
        return []
    opts = _options(sub)
    if opts.get(before[-1]):
        return finish([(v, " ") for v in opts[before[-1]] if match(v)])
    if word.startswith("-"):
        return finish([(o, " ") for o in sorted(opts) if match(o)])
    if first == "set":
        settings = session.settings if session else None
        if settings is None or len(before) > 2:
            return []
        if len(before) == 1:
            return finish([(n, " ") for n in settings.NAMES if match(n)])
        if before[1] in settings.NAMES:
            return finish([(v, " ") for v in settings.choices(before[1])
                           if match(v)])
        return []
    dirs_only = first in ("cd", "pushd")
    if session is None or first not in ("du", "ls", "cd", "pushd") or \
            (dirs_only and len(before) > 1):
        return []
    head, sep, start = word.rpartition("/")
    base = absolute(head + sep or ".", session.cwd) if sep else session.cwd
    found = session.names(base, start, fold if ignore else None)
    return finish([(head + sep + n, "/" if d else " ")
                   for n, d in sorted(found.items(),
                                      key=lambda kv: _walker_key(kv[0]))
                   if (d or not dirs_only)
                   and (start.startswith(".") or not n.startswith("."))])


def _help(words: list[str], parser: _PromptParser,
          subs: dict[str, argparse.ArgumentParser]) -> None:
    if len(words) > 1 and words[1] in subs:
        subs[words[1]].print_help()
        return
    if len(words) > 1:
        print(f"query: no such command: {words[1]}", file=sys.stderr)
    helps = _one_lines(parser)
    queries = sorted(n for n in helps if n not in _SESSION)
    print("Subcommands:")
    for name in queries:
        print(f"  {name:<6} {helps[name]}")
    print("Navigation:")
    for name in _NAVIGATION:
        print(f"  {name:<6} {helps[name]}")
    print("Settings:")
    print(f"  {'set':<6} {helps['set']}")
    print("Also: help [COMMAND], exit, quit (or Ctrl-D).")


def _one_lines(parser: _PromptParser) -> dict[str, str]:
    """Each command's one-line help, as a usage listing shows it."""
    for action in parser._actions:
        if hasattr(action, "_choices_actions"):
            return {c.dest: c.help or "" for c in action._choices_actions}
    return {}


def run_line(line: str, session: Session, parser: _PromptParser,
             subs: dict[str, argparse.ArgumentParser]) -> bool:
    """Run one prompt line. Returns False when the session should end."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return True
    try:
        words = shlex.split(stripped)
    except ValueError as e:  # an unclosed quote
        print(f"query: {e}", file=sys.stderr)
        return True
    if not words:
        return True
    if words[0] in _LEAVE:
        return False
    if words[0] == "help":
        _help(words, parser, subs)
        return True
    if words[0] not in subs:
        print(f"query: no such command: {words[0]} (try help)",
              file=sys.stderr)
        return True
    try:
        args, extra = parser.parse_known_args(words)
        if extra:  # said by the command's own parser: "usage: cd ..."
            subs[words[0]].error(f"unrecognized arguments: {' '.join(extra)}")
    except _PromptParser.Exit:
        return True  # the parser has already said why (or printed -h)
    command = getattr(args, "session_command", None)
    if command is not None:
        try:
            with _interruptible():
                getattr(session, command)(args)
        except sqlite3.DatabaseError as e:
            print(f"query: {words[0]}: {e}", file=sys.stderr)
        return True
    session.settings.apply(args, subs[words[0]])
    args.cwd = session.cwd
    if args.func(args, session.conns) == EXIT_INTERRUPTED:
        print(file=sys.stderr)  # end the ^C line before the next prompt
    return True


# Kept alive for as long as readline may point at it (the process).
_READLINE_NAME = ctypes.create_string_buffer(b"query")


def _adopt_inputrc(readline, settings: Settings) -> None:
    """Under GNU readline (which reads ~/.inputrc, or $INPUTRC, by itself):
    rename the program from Python's "python" to "query" and read the file
    again, so `$if query` sections apply; then note the completion
    variables query's own matching must honor (readline's apply only to
    matching readline does itself). libedit (macOS's usual Python) reads
    ~/.editrc instead and has no way to ask -- there this does nothing, and
    the completion-ignore-case setting is the way in."""
    if "libedit" in (readline.__doc__ or ""):
        return
    try:
        lib = ctypes.CDLL(readline.__file__)
        value = lib.rl_variable_value
        value.restype, value.argtypes = ctypes.c_char_p, [ctypes.c_char_p]
        ctypes.c_void_p.in_dll(lib, "rl_readline_name").value = \
            ctypes.addressof(_READLINE_NAME)
    except (OSError, AttributeError, ValueError):
        return  # not a readline we can talk to: stay as we are
    try:
        readline.read_init_file()  # $INPUTRC or ~/.inputrc, now as "query"
    except OSError:
        pass  # no init file
    for name in settings.readline:
        setting = value(name.encode())
        settings.readline[name] = (None if setting is None
                                   else setting.decode() == "on")


def interactive(conns, settings: Settings | None = None, stdin=None) -> int:
    """The prompt loop. Reads from ``stdin`` (default sys.stdin); prompts,
    line editing, history, and completion only when it is a terminal."""
    stdin = stdin or sys.stdin
    parser, subs = _prompt_parser()
    if settings is None:
        settings = Settings(_query_commands(subs))
    settings.attach(subs)
    try:
        with _interruptible():
            session = Session(conns, settings)
    except KeyboardInterrupt:  # Ctrl-C while finding the starting directory
        return EXIT_INTERRUPTED
    tty = stdin.isatty()
    readline = None
    if tty:
        try:
            import readline
        except ImportError:  # no readline on this platform: plain input()
            readline = None
    if readline is not None:
        _adopt_inputrc(readline, settings)
        try:
            readline.read_history_file(HISTORY_FILE)
        except OSError:
            pass  # no history yet
        readline.set_history_length(HISTORY_LENGTH)
        # Split words only at whitespace (options contain '-', paths '/');
        # complete() does its own shell-style parsing of the whole line.
        readline.set_completer_delims(" \t\n")
        found: list[str] = []

        def completer(text: str, state: int):
            if state == 0:  # readline asks once per candidate: look up once
                try:
                    found[:] = complete(
                        readline.get_line_buffer()[:readline.get_endidx()],
                        text, subs, session)
                except (Exception, KeyboardInterrupt):
                    found[:] = []  # never let a lookup kill the prompt
            return found[state] if state < len(found) else None

        readline.set_completer(completer)

        def show(substitution: str, matches: list[str], longest: int):
            names = [listing_name(m) for m in matches]
            width = shutil.get_terminal_size().columns
            print("\n" + "\n".join(columns(names, width)))
            print(session.prompt() + readline.get_line_buffer(), end="",
                  flush=True)

        readline.set_completion_display_matches_hook(show)
        # macOS's Python links libedit, which spells the binding differently.
        if "libedit" in (readline.__doc__ or ""):
            readline.parse_and_bind("bind ^I rl_complete")
        else:
            readline.parse_and_bind("tab: complete")
    try:
        while True:
            try:
                if tty:
                    line = input(session.prompt())
                else:
                    line = stdin.readline()
                    if not line:
                        break
            except EOFError:  # Ctrl-D
                print()
                break
            except KeyboardInterrupt:  # Ctrl-C at the prompt: a fresh line
                print()
                continue
            try:
                if not run_line(line, session, parser, subs):
                    break
            except KeyboardInterrupt:  # between a subcommand's own checks
                print(file=sys.stderr)
    finally:
        if readline is not None:
            try:
                readline.write_history_file(HISTORY_FILE)
            except OSError:
                pass  # an unwritable home must not spoil the exit
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="query",
        description="Ask a sumtag database questions. The databases come "
                    "first, then a subcommand with its own options -- or "
                    "-i, and the subcommands are typed at a prompt. Reads "
                    "only the databases: the drive need not be mounted.")
    parser.add_argument("--database", required=True, metavar="DB",
                        action="append", dest="databases",
                        help="a sumtag database (opened read-only); repeat it "
                             "when the paths were scanned into separate "
                             "databases. Goes before the subcommand.")
    parser.add_argument("-i", "--interactive", action="store_true",
                        help="open the databases, then read commands at a "
                             "prompt, with cd and friends (exit, quit, or "
                             "Ctrl-D leaves)")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    _add_subcommands(sub, prefix="query ")

    # ~/.queryrc first, so that even `query ... du -h` shows the defaults
    # in force.
    settings = Settings(dict(sub.choices))
    load_rc(settings)
    settings.attach(dict(sub.choices))

    args = parser.parse_args(argv)
    if args.interactive and args.command is not None:
        parser.error("-i/--interactive takes no subcommand; type "
                     "subcommands at its prompt")
    if not args.interactive and args.command is None:
        parser.error("the following arguments are required: COMMAND "
                     "(or -i for interactive mode)")

    # Every subcommand reads the databases, so they are opened and checked
    # once, here, before any subcommand (or the prompt) runs: one missing or
    # unusable database is an error with no output at all.
    try:
        conns = _open_dbs(args.databases)
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    if isinstance(conns, str):
        print(f"query: {conns}", file=sys.stderr)
        return EXIT_ERRORS
    try:
        if args.interactive:
            return interactive(conns, settings)
        settings.apply(args, sub.choices[args.command])
        return args.func(args, conns)
    finally:
        for _, conn in conns:
            conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
