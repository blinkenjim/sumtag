#!/usr/bin/env python3
"""dedupe -- delete files from a cull tree that duplicate an actual tree.

The most dangerous companion program: it deletes files. Given a sumtag
database and directories known in it -- ACTUAL (the copy being kept, never
touched) and one or more CULL trees (the redundant copies being dismantled)
-- it walks each cull against the same ACTUAL in lockstep and deletes every
cull-side file whose digest matches a file in the *corresponding* actual
directory, regardless of name. Multiple culls are processed one after
another against the same ACTUAL; the counters and summary aggregate across
them, and ACTUAL is never modified by any of them.
A directory left empty by this is removed on the way back up.
--database is repeatable (see "Several databases" below), so ACTUAL and the
culls may live in separately scanned per-volume databases. What survives
in cull is therefore always a signpost: something unique, unknown, or
suspicious is still in there. The cull root itself is never removed, even
when empty -- it stays as a placeholder and a receipt of where the cull
happened.

The synchronized walk (the load-bearing design decision):

    Both trees are walked depth-first AT THE SAME TIME, locked in step by
    relative path: while visiting actual/foo/bar the walk is in
    cull/foo/bar, and it never descends into a subdirectory name that does
    not exist as a real directory on both sides. Comparison and deletion
    are therefore FLAT, one directory pair at a time: a cull file dies iff
    a same-digest file sits in the corresponding actual directory -- same
    name not required, same relative directory required. Reorganized
    duplicates are out of scope by design, in exchange for a comparison a
    human (or an auditor of the deletion log) can verify by looking at one
    directory pair at a time. All copies die: if cull holds three files
    with a witnessed digest, all three are deleted.

    The one exception to strict sync is the empty-directory carve-out: a
    cull-side subdirectory with NO real files anywhere beneath it (only
    ignorables, qualifying symlinks, and empty directories) is swept even
    without an actual-side counterpart -- deleting it destroys nothing,
    and it preserves the signpost invariant.

What is deleted, and what never is:

    Only plain files positively identified as duplicates, plus the exit
    junk described below, and only ever on the cull side. Files the
    database does not know (never stamped/mirrored) are invisible: never
    matched, never deleted, left in place even if that leaves cull
    non-empty -- so be it. The actual tree is never modified. The
    filesystem rows deleted from disk are also deleted from the database
    (dedupe cleans up its own kills; --prune-dirs would not notice files
    missing from directories that survive).

    Ignorable junk (IGNORABLE_NAMES, notably .DS_Store) is not content: it
    never blocks a directory's removal and is swept exactly when it is the
    last thing standing between an otherwise-empty directory and its rmdir
    -- never earlier ("(b)", settled 2026-07-16).

Symbolic links:

    Never followed, never digest-matched. A symlink is sweepable at exit
    (like .DS_Store) iff it is RELATIVE (its target does not begin with /)
    and points into the cull tree -- a link into territory being culled is
    junk once that territory empties, and whether anything is still at the
    target does not matter (the deletion phase has usually just emptied
    it). Any absolute symlink is non-deletable, wherever it points, as is
    any link escaping the cull tree: real content, blocks its directory's
    removal, never deleted. (Confirmed 2026-07-16 after the session crash;
    a post-crash draft briefly dropped the relative-only requirement.)

@sumtag-ignore markers (the fence, re-settled 2026-07-16 post-crash):

    A cull-side directory containing an @sumtag-ignore marker is fenced:
    not descended, nothing inside it deleted, swept, or removed, and the
    directory itself never empties -- exactly sumtag's own traversal rule.
    (Sumtag never scanned inside it either, so the database should hold no
    rows there anyway; the fence makes that a guarantee rather than an
    expectation, and keeps the junk sweep out too.) A fenced directory
    blocks its parent's removal like any other survivor. A marker on the
    CULL root itself is honored with a warning, sumtag's marker-on-root
    rule: the run does nothing. Actual-side markers need no handling --
    an unscanned directory has no rows, so it witnesses nothing.

Trust model (settled 2026-07-16): stored digests are trusted -- at
terabyte scale re-hashing either side is off the table, and deleting a
true duplicate is reversible in the sense that actual still holds the
bytes. That argument only holds if the stored digests describe the
CURRENT bytes, so three zero-content-I/O checks veto any candidate:

    - the database digest must equal the file's own xattr digest (the two
      sinks agree), on BOTH sides, and
    - the file's live mtime must equal the xattr's file_mtime (the file
      has not been modified since it was stamped), on BOTH sides, and
    - the cull file's live size must equal its witness's live size. XXH3-64
      is a 64-bit non-cryptographic hash; the size check is free collision
      insurance, and a digest match with a size mismatch is a loud
      MISMATCH warning (and exit 2), never a deletion.

A file failing a check is kept, with a warning; an actual-side failure
just means that file witnesses nothing.

Safety checks, all before anything is deleted:

    - ACTUAL and every CULL must exist, be directories, and ACTUAL must be
      disjoint from each cull after realpath resolution: not the same
      directory and neither nested inside the other (symlinks cannot
      disguise an overlap). Culls are not checked against each other -- two
      overlapping culls only cost redundant work, never the kept copy.
    - Every database must already exist (never created here), and every
      root must be known to exactly one of them: its live mount point
      recorded, with file rows under the root -- an absent or
      elsewhere-mounted drive is an error, not a mass match failure.
    - A candidate set spanning more than one digest algorithm is refused
      unless --allow-mixed: digests only compare within one algorithm, so
      mixed stamping makes duplicates silently survive (the CLAUDE.md
      mixed-algorithm hazard).
    - Identity check at the moment of deletion: if realpath(cull file) ==
      realpath(actual witness), the two paths are one directory entry
      reached twice (aliasing through links) -- refused loudly, since
      "deleting the copy" would delete the only name. Same digest with
      same inode but DIFFERENT realpaths is a genuine hard link: safe to
      delete (the data keeps its actual-side name) and merely noted.

Several databases (added 2027-01-01): --database may be repeated, so trees
scanned into separate per-volume databases can be deduped without
dbmerge. Each root -- ACTUAL and every CULL -- is served by the one
database holding rows under it: its rows are read from that database, and
a cull's kills are deleted from it, so every per-volume database stays
current with no --prune-all afterwards. The rules:

    - A root known to two databases is refused ("pass only one of them"):
      they may disagree, one staler than the other, and deleting from one
      would leave the other out of date -- dedupe never guesses (dbmerge's
      partition rule). This also catches a merged database given alongside
      the per-volume databases it was built from.
    - The same database file given twice, under any spelling, is refused
      (realpath).
    - A database serving no root is warned about and not used: it puts
      nothing at risk, but usually means a mistyped command.
    - Every database is opened read-only to resolve the roots; under
      --delete only the databases serving a CULL are reopened writable. A
      database serving only ACTUAL is never writable.
    - The mixed-algorithm refusal spans every root, whichever database
      serves it. Commits stay per directory, and only the cull's database
      is written in a directory, so no commit spans two databases.
    - Mountpoint ids are per database, so anything comparing roots across
      databases compares recorded mount PATHS (offline disjointness, the
      offline shared-inode note), never ids.

Arming model: a bare run is a full PREVIEW -- every would-delete,
would-sweep, and would-rmdir printed, nothing touched, database opened
read-only. Deletion requires the explicit --delete flag. This inverts
sumtag's -n convention on purpose; lethality earns opt-in, not opt-out.
Each action line ends its path with an ls -F type indicator (* executable,
@ symlink, / directory, | FIFO, = socket; plain files none) -- see
_ftype_indicator; offline omits it, as reading a type touches the disk.

Offline prediction (-n/--offline, added 2026-07-17): answers "what MIGHT
be deleted" from the database alone -- no filesystem access at all, so
neither root needs to be mounted. Roots are resolved against the STORED
mountpoints (longest lexical prefix first, then the macOS firmlink
rebase, the database's own rows arbitrating -- see Side.offline; spell
them as sumtag recorded them, same path discipline as ever), the flat
same-relative-directory match runs over the rows, and every filesystem
truth is skipped: the three trust vetoes, the realpath/identity checks,
fences, sweeps, and rmdirs (files the database never stamped are
invisible, so it can never know a directory would empty). The verb is
"might delete" because this is a prediction, not a plan -- the live
preview remains the only exact one. Two row-only checks survive: the
collision-insurance size comparison, where --locate populated sizes on
both sides, and a shared-inode note (hard link or alias -- a live run
decides which). Conflicts with --delete: a prediction cannot arm. The
database is opened read-only; nothing anywhere is modified.

Exit status (house 0/1/2): 0 = nothing redundant found; 1 = duplicates
found (deleted, or would-delete under preview); 2 = errors or a safety
refusal prevented a complete, clean run. Ctrl-C prints the same summary
(counters only ever count completed work; database commits are per
directory, so the database matches what actually happened) and exits 130,
sumtag's convention.

Usage:
    dedupe --database DB ACTUAL CULL              # preview (default)
    dedupe --database DB ACTUAL CULL --delete     # actually delete
    dedupe --database DB ACTUAL CULL1 CULL2 ...   # several culls, one ACTUAL
    dedupe --database DB ACTUAL CULL -n           # offline: what MIGHT be
                                                  #   deleted, predicted from
                                                  #   the database alone
                                                  #   (roots need not be
                                                  #   mounted)
    dedupe --database DB ACTUAL CULL --allow-mixed ...
    dedupe --database A.sqlite --database C.sqlite ACTUAL CULL
                                                  # trees scanned into
                                                  #   separate databases
"""

from __future__ import annotations

import argparse
import os
import shlex
import sqlite3
import stat
import sys

from sumtag import schema, xattr
from sumtag.progress import human_size
from sumtag.store import mount_relative

#: Junk that never blocks a directory's removal and is swept at exit.
IGNORABLE_NAMES = {".DS_Store"}

#: Sumtag's ignore-marker filename; its presence fences a directory off.
MARKER = "@sumtag-ignore"

EXIT_NOTHING = 0        # nothing redundant found
EXIT_CULLED = 1         # duplicates found (deleted or would-delete)
EXIT_ERRORS = 2         # errors or safety refusal
EXIT_INTERRUPTED = 130  # Ctrl-C (128 + SIGINT, the shell convention)


# --- Database access ---------------------------------------------------------

class Db:
    """Thin read (and, armed, delete) access to the sumtag files table."""

    def __init__(self, path: str, writable: bool = False) -> None:
        if not os.path.exists(path):
            raise FileNotFoundError(f"no such database: {path}")
        self.path = path
        self._open(writable)

    def _open(self, writable: bool) -> None:
        mode = "rw" if writable else "ro"
        self._conn = sqlite3.connect(f"file:{self.path}?mode={mode}", uri=True)
        self._conn.row_factory = sqlite3.Row

    def make_writable(self) -> None:
        """Reopen read-write. Every database is opened read-only to resolve
        the roots; only one serving a CULL under --delete is reopened, so a
        database that serves only ACTUAL is never writable."""
        self._conn.close()
        self._open(True)

    def mountpoint_id(self, mount: str) -> int | None:
        row = self._conn.execute(
            "SELECT id FROM mountpoints WHERE path = ?", (mount,)).fetchone()
        return None if row is None else row[0]

    def _prefix_where(self, rel_prefix: str) -> tuple[str, list]:
        if not rel_prefix:
            return "", []
        p = rel_prefix.rstrip("/") + "/"
        return " AND substr(rel_path, 1, ?) = ?", [len(p), p]

    def count_under(self, mp_id: int, rel_prefix: str) -> int:
        where, params = self._prefix_where(rel_prefix)
        return self._conn.execute(
            f"SELECT COUNT(*) FROM files WHERE mountpoint_id = ?{where}",
            [mp_id] + params).fetchone()[0]

    def algos_under(self, mp_id: int, rel_prefix: str) -> set[str]:
        where, params = self._prefix_where(rel_prefix)
        return {r[0] for r in self._conn.execute(
            f"SELECT DISTINCT algo FROM files WHERE mountpoint_id = ?{where}",
            [mp_id] + params)}

    def rows_in_dir(self, mp_id: int, dir_rel: str) -> list[sqlite3.Row]:
        """The rows *directly* inside dir_rel (dirname equality, the same
        pattern as sumtag's --prune-dirs)."""
        if dir_rel:
            prefix = dir_rel + "/"
            return self._conn.execute(
                "SELECT rel_path, algo, digest, size, inode FROM files "
                "WHERE mountpoint_id = ? AND substr(rel_path, 1, ?) = ? "
                "AND instr(substr(rel_path, ?), '/') = 0",
                (mp_id, len(prefix), prefix, len(prefix) + 1)).fetchall()
        return self._conn.execute(
            "SELECT rel_path, algo, digest, size, inode FROM files "
            "WHERE mountpoint_id = ? AND instr(rel_path, '/') = 0",
            (mp_id,)).fetchall()

    def rows_under(self, mp_id: int, rel_prefix: str) -> list[sqlite3.Row]:
        """Every row under the prefix, for the offline prediction."""
        where, params = self._prefix_where(rel_prefix)
        return self._conn.execute(
            f"SELECT rel_path, algo, digest, size, inode FROM files "
            f"WHERE mountpoint_id = ?{where}", [mp_id] + params).fetchall()

    def mountpoints(self) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT id, path FROM mountpoints").fetchall()

    def delete_row(self, mp_id: int, rel_path: str) -> None:
        self._conn.execute(
            "DELETE FROM files WHERE mountpoint_id = ? AND rel_path = ?",
            (mp_id, rel_path))

    def commit(self) -> None:
        self._conn.commit()

    def close(self) -> None:
        self._conn.commit()
        self._conn.close()


class Side:
    """One root and where its rows live in the database.

    The walk and the row lookups use abspath, NOT realpath: sumtag records
    rel_paths from the paths it walked (abspath, symlinks unresolved), so
    dedupe must compute them the same way or a path with a symlinked
    component (macOS's /var -> /private/var, say) silently matches zero
    rows. Pass the roots spelled the way sumtag scanned them; a wrong
    spelling fails the no-rows safety check with a clear error rather
    than deleting nothing quietly. realpath is reserved for the safety
    checks: root disjointness and per-file identity.
    """

    def __init__(self, given: str, db: Db) -> None:
        self.db = db
        self.given = given
        self.root = os.path.abspath(given)
        self.real = os.path.realpath(given)   # safety checks only
        self.mount, rel = mount_relative(self.root)
        self.base_rel = "" if rel == "." else rel
        self.mp_id = db.mountpoint_id(self.mount)

    @classmethod
    def offline(cls, given: str, db: Db) -> "Side | None":
        """Resolve a root against the STORED mountpoints -- no statfs, no
        filesystem at all, so the root need not exist. Both rel forms
        store._relativize can emit are generated lexically per mountpoint:
        the plain relpath (which for a firmlinked path escapes upward,
        ``../../../var/...`` -- exactly what stamping recorded) and the
        rooted rebase. Neither can be samefile-verified offline, so the
        database's own rows arbitrate: the first candidate that actually
        holds rows wins, preferring non-escaping forms on the deepest
        mount. A candidate-less root (empty mountpoints table) is None; a
        rowless one resolves to its best guess and fails the no-rows
        safety check with the usual message."""
        side = cls.__new__(cls)
        side.db = db
        side.given = given
        side.root = os.path.abspath(given)
        side.real = side.root  # realpath needs the filesystem; unused here
        candidates = []
        for row in db.mountpoints():
            mp = row["path"]
            lexical = os.path.relpath(side.root, mp)   # may escape upward
            rebased = os.path.relpath(side.root, "/")  # the firmlink rebase
            for rel in dict.fromkeys((lexical, rebased)):
                candidates.append((mp, "" if rel == "." else rel, row["id"]))
        candidates.sort(key=lambda t: (t[1].startswith(".."), -len(t[0])))
        if not candidates:
            return None
        for cand in candidates:
            if db.count_under(cand[2], cand[1]):
                side.mount, side.base_rel, side.mp_id = cand
                return side
        side.mount, side.base_rel, side.mp_id = candidates[0]
        return side

    def dir_rel(self, walk_rel: str) -> str:
        """The database rel_path of a walk-relative directory."""
        parts = [p for p in (self.base_rel, walk_rel) if p]
        return "/".join(parts)


# --- The run -----------------------------------------------------------------

def _ftype_indicator(path: str) -> str:
    """An ls -F style one-character type indicator for a path, from a single
    lstat: '@' symlink, '/' directory, '*' executable file, '|' FIFO,
    '=' socket. A plain non-executable file -- or any stat failure -- gets
    no indicator (the empty string). The symlink test comes first, so a
    link is '@' regardless of what it points at (lstat, never followed)."""
    # One lstat, never followed. Order matters twice: the symlink test runs
    # FIRST so a link is '@' whatever it points at, and the executable test
    # runs LAST, gated on S_ISREG, so directories (whose modes carry x bits
    # too) never read as '*'. A stat failure degrades to no indicator --
    # the path may have vanished under a live run, and a missing label must
    # never cost the announcement.
    try:
        mode = os.lstat(path).st_mode
    except OSError:
        return ""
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


class Run:
    """State for one dedupe pass: counters, the armed/preview switch, output."""

    def __init__(self, args, actual: Side, culls: list[Side]) -> None:
        self.armed = args.delete
        self.offline = args.offline
        self.actual = actual
        self.culls = culls
        self.cull = culls[0]  # the cull currently being walked; the driver
        #                       reassigns it per cull, counters accumulating
        self.deleted = 0
        self.deleted_bytes = 0
        self.unsized = 0      # offline candidates whose row has no size
        self.swept = 0
        self.rmdirs = 0
        self.kept_unique = 0
        self.kept_unknown = 0
        self.kept_stale = 0
        self.fenced = 0
        self.errors = 0

    def say(self, verb: str, path: str) -> None:
        mood = "" if self.armed else ("might " if self.offline else "would ")
        # An ls -F style type indicator on the path. Every live say() runs
        # before the actual removal, so the path still exists to lstat.
        # Offline never touches the filesystem, so it gets no indicator (its
        # rows are always plain files anyway -- symlinks and dirs are never
        # stamped, so never mirrored).
        suffix = "" if self.offline else _ftype_indicator(path)
        print(f"{mood}{verb} {path}{suffix}")

    def warn(self, msg: str) -> None:
        print(f"dedupe: {msg}", file=sys.stderr)


def _read_meta(path: str) -> dict | None:
    raw = xattr.get(path, schema.XATTR_NAME)
    if raw is None:
        return None
    try:
        return schema.loads(raw)
    except (ValueError, KeyError):
        return None


def _fresh_reason(path: str, st: os.stat_result, row) -> str | None:
    """Why a file's stored digest can't be trusted, or None if it can.

    Zero content I/O (the trust model above): the xattr must agree with the
    database row, and the live mtime must equal the stamped file_mtime.
    """
    meta = _read_meta(path)
    if meta is None:
        return "xattr missing or unreadable"
    if meta.get("digests", {}).get(row["algo"]) != row["digest"]:
        return "xattr and database disagree"
    if meta.get("file_mtime") != schema.iso_utc_ns(st.st_mtime_ns):
        return "modified since stamped"
    return None


def _symlink_sweepable(link_path: str, cull: Side) -> bool:
    """A symlink is exit-junk iff RELATIVE and pointing into the cull tree.

    An absolute symlink is never deletable, wherever it points (confirmed
    2026-07-16): it is content that blocks its directory's removal. A
    relative link is junk iff its target lies inside the cull tree --
    where it points is what matters, not whether anything is still there
    (the deletion phase has usually just emptied it). The target is checked
    against both spellings of the cull root (abspath and realpath), itself
    resolved both lexically and via realpath, so neither a symlinked root
    component nor a multi-hop link disguises which tree it points into.
    """
    try:
        target = os.readlink(link_path)
    except OSError:
        return False
    if os.path.isabs(target):
        return False
    target = os.path.join(os.path.dirname(link_path), target)
    for cand in (os.path.normpath(target), os.path.realpath(target)):
        for root in (cull.root, cull.real):
            if cand == root or cand.startswith(root + os.sep):
                return True
    return False


def _fenced(dir_path: str) -> bool:
    """Whether a directory carries the @sumtag-ignore marker (any file type;
    presence is the entire signal, same as sumtag's own rule)."""
    return os.path.lexists(os.path.join(dir_path, MARKER))


def _scan(dir_path: str):
    """Partition a directory: (real subdir names, real file entries, symlink
    names, other names). Ignorable-named files land in files like any other;
    the exit sweep is where their special treatment happens."""
    subdirs, files, symlinks, other = [], [], [], []
    with os.scandir(dir_path) as it:
        for e in sorted(it, key=lambda e: e.name):
            if e.is_symlink():
                symlinks.append(e.name)
            elif e.is_dir(follow_symlinks=False):
                subdirs.append(e.name)
            elif e.is_file(follow_symlinks=False):
                files.append(e)
            else:
                other.append(e.name)  # fifos and friends: opaque, kept
    return subdirs, files, symlinks, other


def _oserr(exc: OSError) -> str:
    """A short, human message for an OSError (the errno text, or its str)."""
    # Errno-carrying errors have a clean strerror ("No such file or
    # directory"); a bare OSError("msg") has none, so fall back to its str.
    return exc.strerror or str(exc)


def _sweep_and_rmdir(run: Run, dir_path: str, sweepables: list[str],
                     dir_rel: str, is_root: bool) -> bool:
    """The exit: sweep the junk, then remove the directory (never the root).
    Only called once the directory holds nothing but ``sweepables``."""
    for name in sweepables:
        path = os.path.join(dir_path, name)
        run.say("sweep ", path)
        if run.armed:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass  # already gone (concurrent deletion): same end state
            except OSError as exc:
                # Cannot remove it, so the directory is not empty: abort the
                # rmdir and let it block its parent, rather than crashing.
                run.warn(f"{path}: {_oserr(exc)}; not swept")
                run.errors += 1
                return False
            # A stamped ignorable (.DS_Store gets stamped like anything
            # else) leaves a row; deleting is a no-op when there is none.
            run.cull.db.delete_row(run.cull.mp_id,
                                   f"{dir_rel}/{name}" if dir_rel else name)
        run.swept += 1
    if is_root:
        return False  # the placeholder rule: the cull root always survives
    run.say("rmdir ", dir_path)
    if run.armed:
        try:
            os.rmdir(dir_path)
        except FileNotFoundError:
            pass  # already gone (concurrent deletion): same end state
        except OSError as exc:
            run.warn(f"{dir_path}: {_oserr(exc)}; not removed")
            run.errors += 1
            return False
    run.rmdirs += 1
    return True


def sweep_only(run: Run, dir_path: str, dir_rel: str) -> bool:
    """The carve-out: a cull-only directory with no real files anywhere
    beneath it is swept despite having no actual-side counterpart. Returns
    True if the directory is (or would be) gone."""
    if _fenced(dir_path):
        run.fenced += 1
        return False
    try:
        subdirs, files, symlinks, other = _scan(dir_path)
    except FileNotFoundError:
        return True  # vanished mid-run (concurrent deletion): already gone
    except OSError as exc:
        run.warn(f"{dir_path}: {_oserr(exc)}; skipped")
        run.errors += 1
        return False
    blockers = len(other)
    for name in subdirs:
        if not sweep_only(run, os.path.join(dir_path, name),
                          f"{dir_rel}/{name}" if dir_rel else name):
            blockers += 1
    sweepables = []
    for e in files:
        if e.name in IGNORABLE_NAMES:
            sweepables.append(e.name)
        else:
            blockers += 1
            run.kept_unique += 1
    for name in symlinks:
        if _symlink_sweepable(os.path.join(dir_path, name), run.cull):
            sweepables.append(name)
        else:
            blockers += 1
    if blockers:
        return False
    return _sweep_and_rmdir(run, dir_path, sweepables, dir_rel, is_root=False)


def process_pair(run: Run, walk_rel: str, is_root: bool = False) -> bool:
    """One synced directory pair, depth-first. Returns True if the cull-side
    directory is (or, in preview, would be) gone afterwards."""
    a_dir = os.path.join(run.actual.root, walk_rel) if walk_rel else run.actual.root
    c_dir = os.path.join(run.cull.root, walk_rel) if walk_rel else run.cull.root
    if _fenced(c_dir):
        if is_root:
            run.warn(f"{c_dir}: cull root contains {MARKER}; nothing to do")
        run.fenced += 1
        return False
    # A live tree can change under the run (e.g. files deleted concurrently).
    # The actual (keep) side going missing just means no witnesses from here,
    # so cull files won't match and are kept -- safe; proceed with no subdirs.
    try:
        a_subdirs, _, _, _ = _scan(a_dir)
    except OSError as exc:
        if not isinstance(exc, FileNotFoundError):
            run.warn(f"{a_dir}: {_oserr(exc)}; no witnesses from it")
            run.errors += 1
        a_subdirs = []
    # The cull side vanishing means there is nothing to cull here and it no
    # longer blocks its parent's removal; any other read error keeps it a
    # blocker so its parent is never removed out from under it.
    try:
        c_subdirs, c_files, c_symlinks, c_other = _scan(c_dir)
    except FileNotFoundError:
        run.warn(f"{c_dir}: vanished mid-run; skipped")
        return True
    except OSError as exc:
        run.warn(f"{c_dir}: {_oserr(exc)}; skipped")
        run.errors += 1
        return False
    a_subdirs = set(a_subdirs)
    c_dir_rel = run.cull.dir_rel(walk_rel)

    blockers = len(c_other)

    # Children first (post-order), sync rule for common names, the
    # empty-directory carve-out for cull-only names.
    for name in c_subdirs:
        child_rel = f"{walk_rel}/{name}" if walk_rel else name
        if name in a_subdirs:
            gone = process_pair(run, child_rel)
        else:
            gone = sweep_only(run, os.path.join(c_dir, name),
                              run.cull.dir_rel(child_rel))
        if not gone:
            blockers += 1

    # The actual side's witnesses: digest -> [(abs path, lstat)], verified
    # fresh; the stat rides along for the size and hard-link checks below.
    witnesses: dict[tuple[str, str], list[tuple[str, os.stat_result]]] = {}
    for row in run.actual.db.rows_in_dir(run.actual.mp_id,
                                         run.actual.dir_rel(walk_rel)):
        path = os.path.join(run.actual.mount, row["rel_path"])
        try:
            st = os.lstat(path)
        except OSError:
            continue  # row for a vanished file: witnesses nothing
        if not os.path.isfile(path) or os.path.islink(path):
            continue
        reason = _fresh_reason(path, st, row)
        if reason is not None:
            run.warn(f"{path}: {reason}; not used as a witness")
            continue
        witnesses.setdefault((row["algo"], row["digest"]), []).append((path, st))

    # The flat comparison: cull-side real files against this directory's
    # witnesses. Ignorable names are exit business, not content.
    cull_rows = {os.path.basename(r["rel_path"]): r
                 for r in run.cull.db.rows_in_dir(run.cull.mp_id, c_dir_rel)}
    sweepables = []
    for e in c_files:
        if e.name in IGNORABLE_NAMES:
            sweepables.append(e.name)
            continue
        path = os.path.join(c_dir, e.name)
        row = cull_rows.get(e.name)
        if row is None:
            run.kept_unknown += 1
            blockers += 1
            continue
        try:
            st = e.stat(follow_symlinks=False)
        except OSError:
            continue  # vanished between scandir and stat (concurrent deletion)
        reason = _fresh_reason(path, st, row)
        if reason is not None:
            run.warn(f"{path}: {reason}; kept")
            run.kept_stale += 1
            blockers += 1
            continue
        matches = witnesses.get((row["algo"], row["digest"]))
        if not matches:
            run.kept_unique += 1
            blockers += 1
            continue
        sized = [(w, wst) for w, wst in matches if wst.st_size == st.st_size]
        if not sized:
            run.warn(f"{path}: MISMATCH: digest matches "
                     f"{matches[0][0]} but live sizes differ "
                     f"({st.st_size} vs {matches[0][1].st_size}); kept")
            run.errors += 1
            blockers += 1
            continue
        rp = os.path.realpath(path)
        alias = next((w for w, _ in sized
                      if os.path.realpath(w) == rp), None)
        if alias is not None:
            run.warn(f"{path}: same file as {alias} (one directory entry "
                     f"reached through links); kept")
            run.errors += 1
            blockers += 1
            continue
        hardlink = next((w for w, wst in sized
                         if wst.st_ino == st.st_ino
                         and wst.st_dev == st.st_dev), None)
        if hardlink is not None:
            run.warn(f"{path}: hard link of {hardlink}; deleting the name "
                     f"is safe (the data keeps its actual-side name)")
        run.say("delete", path)  # announced (and type-indicated) before removal
        if run.armed:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass  # already gone (concurrent deletion): same end state
            except OSError as exc:
                run.warn(f"{path}: {_oserr(exc)}; not deleted")
                run.errors += 1
                blockers += 1
                continue
            run.cull.db.delete_row(run.cull.mp_id, row["rel_path"])
        run.deleted += 1
        run.deleted_bytes += st.st_size

    for name in c_symlinks:
        if _symlink_sweepable(os.path.join(c_dir, name), run.cull):
            sweepables.append(name)
        else:
            blockers += 1

    if run.armed:
        # Per directory, so an interrupted run keeps its kills. Only the
        # cull's database is ever written, so no commit spans two databases.
        run.cull.db.commit()

    if blockers:
        return False
    return _sweep_and_rmdir(run, c_dir, sweepables, c_dir_rel, is_root)


def _rooted(side: Side, rel_path: str) -> str:
    """A row's path spelled under the root as the user gave it -- the same
    spelling the live walk prints -- rather than recomposed from the
    stored mountpoint (which for a firmlinked path reads
    /System/Volumes/Data/...)."""
    tail = rel_path[len(side.base_rel) + 1:] if side.base_rel else rel_path
    return os.path.join(side.root, tail)


def offline_pass(run: Run) -> None:
    """The -n prediction: the flat same-relative-directory match, run
    entirely over database rows. No filesystem access -- the trust vetoes,
    identity checks, fences, sweeps, and rmdirs are all skipped (files the
    database never stamped are invisible, so it can never know a directory
    would empty). Two row-only checks survive: the collision-insurance
    size comparison where --locate populated sizes on both sides, and a
    shared-inode note."""
    by_dir: dict[str, list[sqlite3.Row]] = {}
    for row in run.cull.db.rows_under(run.cull.mp_id, run.cull.base_rel):
        by_dir.setdefault(os.path.dirname(row["rel_path"]), []).append(row)
    base = run.cull.base_rel
    for d in sorted(by_dir):
        walk_rel = d[len(base):].lstrip("/") if base else d
        witnesses: dict[tuple[str, str], list[sqlite3.Row]] = {}
        for arow in run.actual.db.rows_in_dir(run.actual.mp_id,
                                              run.actual.dir_rel(walk_rel)):
            witnesses.setdefault((arow["algo"], arow["digest"]),
                                 []).append(arow)
        for row in sorted(by_dir[d], key=lambda r: r["rel_path"]):
            path = _rooted(run.cull, row["rel_path"])
            matches = witnesses.get((row["algo"], row["digest"]))
            if not matches:
                run.kept_unique += 1
                continue
            sizes = [m["size"] for m in matches]
            if row["size"] is not None and all(s is not None for s in sizes) \
                    and row["size"] not in sizes:
                witness = _rooted(run.actual, matches[0]["rel_path"])
                run.warn(f"{path}: MISMATCH: digest matches {witness} but "
                         f"recorded sizes differ ({row['size']} vs "
                         f"{sizes[0]}); kept")
                run.errors += 1
                continue
            # Inode numbers only compare within one filesystem. Compare the
            # recorded mount PATHS, not ids: mountpoint ids are per database,
            # and two databases can both number their first mount 1.
            if run.actual.mount == run.cull.mount and \
                    any(m["inode"] == row["inode"] for m in matches):
                run.warn(f"{path}: same recorded inode as its witness; a "
                         f"live run decides hard link (delete) vs alias "
                         f"(keep)")
            run.say("delete", path)
            run.deleted += 1
            if row["size"] is not None:
                run.deleted_bytes += row["size"]
            else:
                run.unsized += 1


# --- Safety checks and CLI ---------------------------------------------------

def _open_dbs(args) -> list[Db] | str:
    """Open every --database read-only (writability comes later, once it is
    known which databases serve a CULL). The same file given twice, under
    any spelling, is refused -- checked under realpath, dbmerge's idiom."""
    seen: dict[str, str] = {}
    for path in args.databases:
        rp = os.path.realpath(path)
        if rp in seen:
            return f"{path}: same database as {seen[rp]}; give it only once"
        seen[rp] = path
    dbs: list[Db] = []
    try:
        for path in args.databases:
            dbs.append(Db(path))
    except (FileNotFoundError, sqlite3.OperationalError) as e:
        for db in dbs:
            db.close()
        return str(e)
    return dbs


def _resolve(given: str, label: str, dbs: list[Db],
             offline: bool) -> Side | str:
    """Find the one database that serves a root: the one holding rows under
    it. A root no database knows is refused (scan it first); a root two
    databases know is refused too -- they may disagree (one staler), and
    deleting from one would leave the other out of date, so dedupe never
    guesses (added 2027-01-01, dbmerge's partition rule)."""
    serving: list[Side] = []
    best: Side | None = None
    for db in dbs:
        side = Side.offline(given, db) if offline else Side(given, db)
        if side is None:
            continue
        if best is None:
            best = side
        if side.mp_id is not None and db.count_under(side.mp_id,
                                                     side.base_rel):
            serving.append(side)
    if len(serving) > 1:
        names = ", ".join(s.db.path for s in serving)
        return (f"{given}: this {label} root is known to more than one "
                f"database ({names}); pass only one of them")
    if serving:
        return serving[0]
    if best is None:  # offline, and no database has a stored mountpoint
        return (f"{given}: no stored mountpoint contains this {label} root; "
                f"spell it as sumtag recorded it")
    where = "" if len(dbs) == 1 else f" in any of the {len(dbs)} databases"
    return (f"{given}: no database rows under this {label} root (mounted at "
            f"{best.mount}){where}; scan it with sumtag first")


def _bind(args, dbs: list[Db],
          offline: bool) -> tuple[Side, list[Side]] | str:
    """Resolve ACTUAL and every CULL to their serving databases, then the
    mixed-algorithm refusal across all of them. Databases that serve no
    root are warned about, closed, and dropped from ``dbs`` (they put
    nothing at risk, but usually mean a mistyped command)."""
    actual = _resolve(args.actual, "ACTUAL", dbs, offline)
    if isinstance(actual, str):
        return actual
    culls: list[Side] = []
    for given in args.cull:
        cull = _resolve(given, "CULL", dbs, offline)
        if isinstance(cull, str):
            return cull
        culls.append(cull)

    algos: set[str] = set()
    for side in [actual, *culls]:
        algos |= side.db.algos_under(side.mp_id, side.base_rel)
    if len(algos) > 1 and not args.allow_mixed:
        return (f"mixed digest algorithms under these roots "
                f"({', '.join(sorted(algos))}): cross-algorithm duplicates "
                f"cannot match and would silently survive; pass "
                f"--allow-mixed to proceed anyway")

    used = {id(side.db) for side in [actual, *culls]}
    for db in [d for d in dbs if id(d) not in used]:
        print(f"dedupe: {db.path}: holds no rows under any given root; "
              f"not used", file=sys.stderr)
        db.close()
        dbs.remove(db)
    return actual, culls


def _safety_checks(args) -> tuple[list[Db], Side, list[Side]] | str:
    """Everything that must hold before a single byte is at risk.
    Returns (dbs, actual, culls) or an error message.

    ACTUAL is checked disjoint from *every* cull -- the one guarantee that
    matters, since a cull that is (or contains, or is contained by) ACTUAL
    would delete the copy being kept. Culls are deliberately not checked
    against each other: two overlapping culls only cost redundant work,
    never the kept copy (settled 2026-07-21)."""
    ra = os.path.realpath(args.actual)
    rcs = [os.path.realpath(c) for c in args.cull]
    for given, rp in [(args.actual, ra)] + list(zip(args.cull, rcs)):
        if not os.path.isdir(rp):
            return f"{given}: no such directory (is the drive mounted?)"
    for given, rc in zip(args.cull, rcs):
        if ra == rc:
            return f"ACTUAL and CULL {given} are the same directory"
        if os.path.commonpath([ra, rc]) in (ra, rc):
            return f"ACTUAL and CULL {given} overlap (one contains the other)"

    dbs = _open_dbs(args)
    if isinstance(dbs, str):
        return dbs
    bound = _bind(args, dbs, offline=False)
    if isinstance(bound, str):
        for db in dbs:
            db.close()
        return bound
    actual, culls = bound
    if args.delete:
        # Only a database serving a CULL is ever written; one that serves
        # only ACTUAL stays read-only even armed.
        for db in {id(c.db): c.db for c in culls}.values():
            db.make_writable()
    return dbs, actual, culls


def _offline_checks(args) -> tuple[list[Db], Side, list[Side]] | str:
    """The -n counterpart of _safety_checks: nothing may touch the
    filesystem, so existence and realpath are out. Roots resolve lexically
    against the stored mountpoints, disjointness is checked on the resolved
    (mount path, rel-prefix) identities -- mount PATHS, since mountpoint ids
    are per database -- and the no-rows, one-database-per-root, and
    mixed-algorithm refusals hold unchanged. ACTUAL is checked disjoint
    from every cull, as in the live path; culls are not checked against
    each other."""
    dbs = _open_dbs(args)
    if isinstance(dbs, str):
        return dbs
    bound = _bind(args, dbs, offline=True)
    if isinstance(bound, str):
        for db in dbs:
            db.close()
        return bound
    actual, culls = bound
    for given, cull in zip(args.cull, culls):
        if actual.mount == cull.mount:
            a, c = actual.base_rel, cull.base_rel
            err = None
            if a == c:
                err = f"ACTUAL and CULL {given} are the same directory"
            elif not a or not c or c.startswith(a + "/") or a.startswith(c + "/"):
                err = f"ACTUAL and CULL {given} overlap (one contains the other)"
            if err is not None:
                for db in dbs:
                    db.close()
                return err
    return dbs, actual, culls


def _db_lines(dbs: list[Db], actual: Side, culls: list[Side]) -> list[str]:
    """The summary's database line(s). One database reads as it always
    has; with several, each names the roots it served, so it is plain
    which database was read and which was written."""
    if len(dbs) == 1:
        return [dbs[0].path]
    lines = []
    for db in dbs:
        parts = []
        if actual.db is db:
            parts.append("actual")
        served = [c.given for c in culls if c.db is db]
        if served:
            parts.append("cull" if len(culls) == 1
                         else "cull " + ", ".join(served))
        lines.append(f"{db.path} ({'; '.join(parts)})")
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="dedupe",
        description="Delete files in one or more CULL trees whose digests "
                    "duplicate files in the corresponding directory of ACTUAL "
                    "(each cull walked in sync against the same ACTUAL). "
                    "A bare run only previews; --delete arms it.")
    parser.add_argument("--database", required=True, metavar="DB",
                        action="append", dest="databases",
                        help="a sumtag SQLite database; repeat it when the "
                             "trees were scanned into separate databases "
                             "(each root is served by the one database "
                             "holding rows under it)")
    parser.add_argument("actual", metavar="ACTUAL",
                        help="the directory being kept; never modified")
    parser.add_argument("cull", metavar="CULL", nargs="+",
                        help="the redundant director(y/ies) to dismantle; give "
                             "one or more, each deduped against ACTUAL in turn")
    parser.add_argument("--delete", action="store_true",
                        help="actually delete (default: preview only, "
                             "database opened read-only)")
    parser.add_argument("--allow-mixed", dest="allow_mixed",
                        action="store_true",
                        help="proceed even when the roots carry more than "
                             "one digest algorithm (cross-algorithm "
                             "duplicates silently survive)")
    parser.add_argument("-n", "--offline", action="store_true",
                        help="predict what MIGHT be deleted from the "
                             "database alone: no filesystem access, so "
                             "neither root needs to be mounted; the trust "
                             "vetoes and every filesystem check are skipped "
                             "(the bare live preview stays the exact one)")
    args = parser.parse_args(argv)
    if args.offline and args.delete:
        parser.error("--delete conflicts with -n/--offline "
                     "(a prediction cannot arm)")

    checked = _offline_checks(args) if args.offline else _safety_checks(args)
    if isinstance(checked, str):
        print(f"dedupe: {checked}", file=sys.stderr)
        return EXIT_ERRORS
    dbs, actual, culls = checked

    if args.offline:
        # Approximation by consent, announced -- the sumtag idiom.
        print("offline: predicting from database contents alone "
              "(trust vetoes and filesystem checks skipped)")

    run = Run(args, actual, culls)
    interrupted = False
    try:
        for cull in culls:
            run.cull = cull
            if args.offline:
                offline_pass(run)
            else:
                process_pair(run, "", is_root=True)
    except KeyboardInterrupt:
        interrupted = True  # commits are per directory; counters are honest
    finally:
        for db in dbs:
            db.close()

    if interrupted:
        print("interrupted")
    verb = "deleted" if run.armed else (
        "might delete" if run.offline else "would delete")
    kept = run.kept_unique + run.kept_unknown + run.kept_stale
    size_note = human_size(run.deleted_bytes, False)
    if run.unsized:
        size_note += f" (+{run.unsized} of unknown size)"
    pairs = [(verb, f"{run.deleted} file{'s' if run.deleted != 1 else ''}, "
                    f"{size_note}")]
    if run.swept:
        pairs.append(("swept" if run.armed else "would sweep",
                      f"{run.swept} item{'s' if run.swept != 1 else ''}"))
    if run.rmdirs:
        pairs.append(("removed" if run.armed else "would remove",
                      f"{run.rmdirs} director"
                      f"{'y' if run.rmdirs == 1 else 'ies'}"))
    if kept:
        detail = ", ".join(f"{n} {label}" for n, label in
                           ((run.kept_unique, "unique"),
                            (run.kept_unknown, "unknown"),
                            (run.kept_stale, "stale")) if n)
        pairs.append(("kept", f"{kept} file{'s' if kept != 1 else ''} "
                              f"({detail})"))
    if run.fenced:
        pairs.append(("fenced", f"{run.fenced} director"
                                f"{'y' if run.fenced == 1 else 'ies'} "
                                f"({MARKER})"))
    if run.errors:
        pairs.append(("errors", str(run.errors)))
    for line in _db_lines(dbs, actual, culls):
        pairs.append(("database", line))
    pairs.append(("actual", args.actual))
    pairs.append(("cull", ", ".join(args.cull)))

    # Echo the exact command line just run, shell-quoted, so it can be copied
    # and re-run as-is; a path containing whitespace stays a single argument.
    raw = sys.argv[1:] if argv is None else list(argv)
    print("command line:")
    print("    " + " ".join(shlex.quote(tok) for tok in [parser.prog, *raw]))

    width = max(len(label) for label, _ in pairs) + 1
    for label, value in pairs:
        print(f"{label + ':':<{width}} {value}")

    if interrupted:
        return EXIT_INTERRUPTED
    if run.errors:
        return EXIT_ERRORS
    return EXIT_CULLED if run.deleted else EXIT_NOTHING


if __name__ == "__main__":
    raise SystemExit(main())
