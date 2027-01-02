sumtag -- how to run the programs
=================================

Six commands ship here: sumtag, which stamps each file with an XXH3 checksum
in the user.sumtag extended attribute, plus five experimental companions that
read the database sumtag writes -- grouper (find near-identical directories),
dedupe (delete redundant copies), dbmerge (combine per-volume databases),
refind (find files and directories by name), and query (ask the database
questions, one subcommand each).

INSTALL

From a checkout, pick one:

    scripts/setup-venv.sh   once per machine: builds .venv in the checkout
                            with an editable install; then run
                            .venv/bin/sumtag (or source .venv/bin/activate)
    pipx install -e .       puts all five commands on PATH, isolated in a
                            pipx-managed venv (first: apt install pipx;
                            pipx ensurepath)

Don't run pip against the system Python, with or without sudo: recent
Debian/Ubuntu (and other PEP 668 distros) refuse it with "error:
externally-managed-environment", and --break-system-packages risks the OS's
own Python.  Plain pip install -e . is fine inside a venv you've activated.
sumtag is not published on PyPI, so install from the checkout as above.

From a checkout without installing, run python3 -m sumtag, -m sumtag.grouper,
-m sumtag.dedupe, -m sumtag.dbmerge, -m sumtag.refind, -m sumtag.query --
same code, same behavior (xxhash must be importable).

SUMTAG -- stamp, verify, prune

    sumtag [OPTIONS] DIRECTORY [DIRECTORY...]

Every run must name one action, and at least one directory (there is no
current-directory default -- pass . explicitly):

    sumtag --sum .                            stamp; current files are skipped
    sumtag --sum --database db.sqlite /data   stamp and mirror into a database
    sumtag --verify /backup                   recompute, compare, write nothing
    sumtag --import --database db.sqlite /data  copy existing xattrs into the db
    sumtag --locate --database db.sqlite /data  also capture stat() columns
    sumtag --prune-dirs --database db.sqlite /data  drop rows of vanished dirs
    sumtag --prune-all  --database db.sqlite /data  also check each file row
    sumtag --remove /tmp/scratch              strip stamps (testing/reset only)

Modifiers: -n preview (writes nothing), -v explain each decision (the default
is one bare path per file), -q silence, --progress live bar for slow files,
--prescan count first for nnn/mmm counters, --db-prescan take those totals from
the database instead of re-walking, -f re-hash unconditionally, --exclude
PATTERN, --no-ignore, --si.  A directory holding a file named @sumtag-ignore is
skipped along with its whole subtree.

GROUPER -- find directories with the same contents

    grouper --database DB [ACTION] [OPTIONS]

Three persisted stages, so later stages are cheap to re-run:

    grouper --database db.sqlite --prep           --index then --pairs
    grouper --database db.sqlite --threshold 0.9  group and report
    grouper --database db.sqlite                  print the stored grouping
    grouper --database db.sqlite --compare A B    also --ls/--dupes/--top

Also: --fn NAME comparison function, --name (only same-named dirs may pair),
--jobs N workers (a memory knob too), --min-sim X storage floor, --max-df N
candidate cap, --sort bond|files|size|tree-size, --progress, --clean-db (drop
grouper's derived tables and VACUUM).

DEDUPE -- delete redundant copies (it really deletes files)

    dedupe --database DB [--delete] ACTUAL CULL...

ACTUAL is the copy kept, never modified; each CULL loses every file whose
digest duplicates one in the corresponding ACTUAL directory.  A bare run is a
full preview -- deleting requires --delete:

    dedupe --database db.sqlite /keep/proj /old/proj           preview
    dedupe --database db.sqlite --delete /keep/proj /old/proj  do it
    dedupe --database db.sqlite -n /keep/proj /old/proj        offline guess

Spell the roots as sumtag scanned them.  -n/--offline predicts from database
rows alone (nothing need be mounted) and cannot be combined with --delete.

DBMERGE -- one database from many

    dbmerge --database TARGET SOURCE...
    dbmerge --database all.sqlite vol1.sqlite vol2.sqlite
    dbmerge --database all.sqlite -n vol1.sqlite     preview

Sources are read-only; each is authoritative for its own mountpoints, and no
two may record the same one.  --progress shows one bar across all sources.

REFIND -- find files and directories by name

    refind --database DB [--database DB...] [-i] [-p] [--jobs N] REGEX
    refind --database db.sqlite '[Ll]inus'
    refind --database vol1.sqlite --database vol2.sqlite -i '\.dng$'

Prints the full path of everything whose basename matches the Python regex
(searched anywhere in the name; -i ignores case), sorted, with an ls -F mark:
/ directory, * executable, @ symlink; -p prints bare paths instead.
Directories are known only through the stamped files beneath them.
Read-only; works with the drive unmounted.  Searches in parallel (--jobs N
workers, default all CPUs; --jobs 1 serial).

QUERY -- ask the database questions (subcommands, like zpool)

    query --database DB [--database DB...] du [-a] [--sort name|size] PATH...
    query --database DB [--database DB...] ls [-ltrFa] PATH...
    query --database DB [--database DB...] -i
    query --database db.sqlite du /Volumes/tank1/photos
    query --database db.sqlite du --sort size /Volumes/tank1

--database goes before the subcommand: every subcommand reads the databases.
-i opens them once and reads commands at a prompt instead
("/ > du /saturn -a --sort size"); exit, quit, or Ctrl-D leaves, Ctrl-C
stops just the running command, Tab completes commands, options, and paths
from the databases, and the history is kept in ~/.query_history.  The
prompt has a current directory inside the databases, moved with cd, pushd,
popd, dirs, and pwd (or cwd); relative paths follow it, and a bare du
reports on it.  Piped input runs without prompts.

Settings are standing option defaults: "set sort size" in ~/.queryrc (read on
every run) or at the prompt (this session only) makes size order the default
for du, and "set classify on" (or auto: only to a terminal) makes -F the
default for ls; an explicit option (--sort, -F, --no-classify) always wins,
and "set" alone lists the settings.  QUERYRC names another file; empty means
none.  Tab completion follows ~/.inputrc's completion-ignore-case (GNU
readline reads the file as program "query"); "set completion-ignore-case on"
does the same where it can't, as under macOS's libedit.

du prints each PATH's immediate children and then PATH itself, each as a
du -h size, the plain byte count, and the path.  Sizes are simple sums of
the sizes sumtag recorded (--locate runs record them; a file without one
counts as 0, with a note on stderr).  Like ls, names beginning with '.' are
not listed without -a, but still count in the total.  --sort size lists the
largest children first.  Read-only; works with the drive unmounted.

ls lists a directory's children (columns to a terminal), with -l, -t, -r,
-F, and -a as in ls.  -l shows what sumtag --locate recorded (? where it
recorded nothing); a directory, which has no record of its own, shows the
total size beneath it and the newest file time beneath it.

EXIT STATUS
    0 nothing to report; 1 found something (corruption, stale rows,
    duplicates, or a completed merge); 2 errors or refusal; 130 interrupted
    -- Ctrl-C still prints the run summary.  refind alone follows grep:
    0 matches found, 1 none, 2 error.  query: 0 answered, 1 some PATH is in
    no database, 2 error (query -i: 0 when the session ends).

MORE -- man ./man/sumtag.1, and grouper.1, dedupe.1, dbmerge.1, refind.1,
query.1 (.txt and .pdf renderings sit beside them); CLAUDE.md holds the
design rationale.  Tests: .venv/bin/python -m tests.harness and -m unittest
discover -s tests
