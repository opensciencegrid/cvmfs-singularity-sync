"""
Status recording and reporting for cvmfs-singularity-sync.

The sync records what it is doing into a local SQLite database through
StatusRecorder.  Readers (the cvmfs-sync-status CLI and exporter) open the
database read-only and turn it into a status.json snapshot with
build_snapshot().  See docs/status-interface-design.md.

Only the Python standard library is used here, so importing this module never
adds a dependency to the sync itself.  Recording is best effort: no
StatusRecorder method ever raises.
"""

import calendar
import contextlib
import fcntl
import fnmatch
import functools
import hashlib
import json
import codecs
import os
import re
import select
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from urllib.parse import quote

SCHEMA_VERSION = 3
SNAPSHOT_SCHEMA = 1
ENTRIES_SCHEMA = 1

DEFAULT_DB = os.environ.get('CVMFS_SYNC_STATUS_DB',
                            '/var/lib/cvmfs-singularity-sync/status.sqlite')

PHASES = ('manifest', 'build', 'move', 'publish')
CHANGE_OUTCOMES = ('built', 'relinked')
FAIL_OUTCOMES = ('failed', 'expand_failed')
# Outcomes that mean "the image is available on CVMFS".
AVAILABLE_OUTCOMES = ('unchanged', 'relinked', 'built')
# Outcomes that end a failure streak.  'expanded' marks a wildcard whose tags were listed.
SUCCESS_OUTCOMES = ('unchanged', 'verified', 'built', 'relinked', 'expanded')
# Rows that are not image checks and never appear in the recent lists.
HIDDEN_OUTCOMES = ('aborted', 'expanded')

DEFAULT_REGISTRY = 'registry.hub.docker.com'

# A phase running longer than this (or 3x the previous build) is flagged.
STUCK_MIN_SECONDS = 2 * 3600
# While the publish is in automatic garbage collection, the whole collection is compared with the
# last one that completed instead: flagged past GC_STUCK_FACTOR times its duration, but never
# before STUCK_MIN_SECONDS.  A collection walks every catalog of every kept revision, so on a big
# repository it takes hours, and its length depends on the repository, not on the image being
# published.  With no completed collection on record the limit is GC_STUCK_NO_HISTORY_SECONDS:
# on singularity.opensciencegrid.org one ran for more than 5 hours (and was then killed), so 12
# hours leaves room for a normal one, while a collection that really hangs (and holds up every
# image after it) is still flagged within a working day.
GC_STUCK_FACTOR = 2
GC_STUCK_NO_HISTORY_SECONDS = 12 * 3600
# Completed collections listed in status.json (gc.recent).
GC_HISTORY_KEEP = 5
# CVMFS_DEFAULT_AUTO_GC_LAPSE in cvmfs_server_coda.sh (the same from CVMFS 2.9 to 2.13).
DEFAULT_AUTO_GC_LAPSE = '1 day ago'
# Reading .cvmfs_status.json over HTTP gives up after this long.
GC_STATUS_TIMEOUT = 3.0
# After this many internal errors the recorder turns itself off for the run.
MAX_RECORDER_ERRORS = 20
# Publish progress (items processed, time of the last output) is written at most this often.
PUBLISH_PROGRESS_SECONDS = 5.0
# While a publish runs, (time, items processed, bytes of I/O) is sampled at most this often, and
# only when something moved, so a rate over the last hour needs at most 60 rows.
PUBLISH_SAMPLE_SECONDS = 60.0
# Samples are kept this long while the publish runs (the rate looks back one hour), and are
# deleted when it ends.
KEEP_PUBLISH_SAMPLES_SECONDS = 2 * 3600
# The rate of items processed is taken over this long (or since the stage began, if shorter), and
# the I/O over this long: long enough to smooth the bursts of a publish, short enough to follow it.
PUBLISH_RATE_WINDOW_SECONDS = 3600
PUBLISH_IO_WINDOW_SECONDS = 600
# The I/O of cvmfs_server and everything it started (rchar + wchar from /proc/<pid>/io) is read at
# most this often.  rchar, not read_bytes: GC marking reads catalogs that are mostly in the page
# cache (41 GB rchar against 11 MB read_bytes on the production node).
PUBLISH_IO_SAMPLE_SECONDS = 60.0
# A phase past its "possibly stuck" threshold is only flagged when nothing has moved (no new
# items, no output, no I/O) for this long; while something moves it is "slow" instead.  15
# minutes: the dots come every 100 items, and with the I/O signal even GC marking moves every
# minute, but some stages (committing catalogs, removing tags) can be silent for several minutes
# while they work.  Without any movement signal (the build phase, older data) the time rule alone
# still applies.
STUCK_QUIET_SECONDS = 15 * 60
# Finished publish stages are kept this long: enough for the statistics.
KEEP_PUBLISH_STAGES_DAYS = 30

DAY = 86400

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT
);

CREATE TABLE IF NOT EXISTS runs (
  run_id             INTEGER PRIMARY KEY,
  started_at         REAL NOT NULL,
  finished_at        REAL,
  state              TEXT NOT NULL,      -- running | completed | error | aborted
  exit_code          INTEGER,
  phase              TEXT,               -- images | cleanup
  cleanup_started_at REAL,
  host               TEXT,
  pid                INTEGER,
  boot_id            TEXT,
  source             TEXT,
  source_sha256      TEXT,
  dry_run            INTEGER NOT NULL DEFAULT 0,
  entries_total      INTEGER,
  -- Per-run counters, stored when the run ends so they survive pruning.
  n_checked          INTEGER,
  n_unchanged        INTEGER,
  n_built            INTEGER,
  n_relinked         INTEGER,
  n_failed           INTEGER
);

CREATE TABLE IF NOT EXISTS run_entries (
  run_id      INTEGER NOT NULL,
  idx         INTEGER NOT NULL,
  entry       TEXT NOT NULL,
  n_tags      INTEGER,
  tags        TEXT,                      -- JSON list, only kept while the run is active
  started_at  REAL,
  finished_at REAL,
  PRIMARY KEY (run_id, idx)
);

CREATE TABLE IF NOT EXISTS image_runs (
  id               INTEGER PRIMARY KEY,
  run_id           INTEGER NOT NULL,
  entry_idx        INTEGER,
  image            TEXT NOT NULL,
  started_at       REAL NOT NULL,
  finished_at      REAL,
  phase            TEXT,
  phase_started_at REAL,
  attempts         INTEGER,
  outcome          TEXT,
  manifest_s       REAL,
  build_s          REAL,
  move_s           REAL,
  publish_s        REAL,
  compressed_bytes INTEGER,
  image_hash       TEXT,
  error            TEXT
);
CREATE INDEX IF NOT EXISTS image_runs_run     ON image_runs(run_id, finished_at);
CREATE INDEX IF NOT EXISTS image_runs_image   ON image_runs(image, finished_at);
CREATE INDEX IF NOT EXISTS image_runs_outcome ON image_runs(outcome, finished_at);

-- One row per finished stage of a `cvmfs_server publish` (schema 2): where publish time goes.
-- image_run_id is NULL for the publish at the end of the cleanup.
CREATE TABLE IF NOT EXISTS publish_stages (
  id           INTEGER PRIMARY KEY,
  run_id       INTEGER NOT NULL,
  image_run_id INTEGER,
  stage        TEXT NOT NULL,
  started_at   REAL NOT NULL,
  seconds      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS publish_stages_image ON publish_stages(image_run_id);
CREATE INDEX IF NOT EXISTS publish_stages_run   ON publish_stages(run_id, started_at);

-- Progress of the publish in progress, sampled (schema 3): for the recent rate and "still moving".
-- image_run_id is NULL for the publish at the end of the cleanup.  Deleted when the publish ends.
CREATE TABLE IF NOT EXISTS publish_samples (
  id           INTEGER PRIMARY KEY,
  run_id       INTEGER NOT NULL,
  image_run_id INTEGER,
  t            REAL NOT NULL,
  stage        TEXT,
  items_done   INTEGER,
  io_bytes     INTEGER                   -- rchar + wchar of cvmfs_server and its descendants
);
CREATE INDEX IF NOT EXISTS publish_samples_pub ON publish_samples(run_id, image_run_id, t);

CREATE TABLE IF NOT EXISTS entry_first_seen (
  entry              TEXT PRIMARY KEY,
  first_seen_at      REAL,
  first_run_id       INTEGER,
  baseline           INTEGER NOT NULL DEFAULT 0,  -- present when tracking began
  first_published_at REAL
);
"""

# Columns added after schema 1.  A database written by older code lacks them: writers add them
# when they connect (migrate()), and readers must treat every one of them as optional, because
# the exporter can run new code against a database that an older sync is still writing.
ADDED_COLUMNS = (
    # What the current attempt turned out to be (unchanged/relinked/built), as soon as known.
    ('image_runs', 'outcome_hint', 'TEXT'),
    # The phases the current attempt actually ran, comma separated, in order.
    ('image_runs', 'phases_ran', 'TEXT'),
    # Entries in the built sandbox: the size of the publish, for "N of M items processed".
    ('image_runs', 'items_total', 'INTEGER'),
    # The publish in progress, for the image (image_runs) or the end-of-run cleanup (runs).
    ('image_runs', 'pub_stage', 'TEXT'),
    ('image_runs', 'pub_stage_started_at', 'REAL'),
    ('image_runs', 'pub_last_output_at', 'REAL'),
    ('image_runs', 'pub_items_done', 'INTEGER'),
    ('runs', 'pub_stage', 'TEXT'),
    ('runs', 'pub_stage_started_at', 'REAL'),
    ('runs', 'pub_last_output_at', 'REAL'),
    ('runs', 'pub_items_done', 'INTEGER'),
    # When the publish last made progress (schema 3): the item count went up, and the I/O (bytes
    # read and written by cvmfs_server and its descendants, when /proc allows) and when it went up.
    ('image_runs', 'pub_items_changed_at', 'REAL'),
    ('image_runs', 'pub_io_bytes', 'INTEGER'),
    ('image_runs', 'pub_io_changed_at', 'REAL'),
    ('runs', 'pub_items_changed_at', 'REAL'),
    ('runs', 'pub_io_bytes', 'INTEGER'),
    ('runs', 'pub_io_changed_at', 'REAL'),
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _table_columns(conn, table):
    return set(row[1] for row in conn.execute('PRAGMA table_info(%s)' % table))


def _has_table(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                        (table,)).fetchone() is not None


def migrate(conn):
    """Add the columns that newer code uses to a database created by older code.

    Idempotent; every added column is nullable, so older code keeps working on the result.
    Returns the list of "table.column" names added.
    """
    added = []
    existing = {}
    for table, column, kind in ADDED_COLUMNS:
        if table not in existing:
            existing[table] = _table_columns(conn, table)
        if column not in existing[table]:
            conn.execute('ALTER TABLE %s ADD COLUMN %s %s' % (table, column, kind))
            existing[table].add(column)
            added.append('%s.%s' % (table, column))
    conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                 (str(SCHEMA_VERSION),))
    conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version' AND CAST(value AS INTEGER) < ?",
                 (str(SCHEMA_VERSION), SCHEMA_VERSION))
    conn.commit()
    return added


def schema_complete(conn):
    """True if the database has every column and table this code writes."""
    if not _has_table(conn, 'publish_stages') or not _has_table(conn, 'publish_samples'):
        return False
    tables = {}
    for table, column, _ in ADDED_COLUMNS:
        if table not in tables:
            tables[table] = _table_columns(conn, table)
        if column not in tables[table]:
            return False
    return True


def connect(path, readonly=False, timeout=2.0):
    """Open the status database.

    Read-only connections use SQLite's ``mode=ro`` so readers cannot modify
    anything.  Read-write connections create the schema if needed and add
    columns that a database from older code lacks; if that fails (the
    database is busy), the connection is still returned and the caller can
    check schema_complete().
    """
    if readonly:
        uri = 'file:%s?mode=ro' % quote(os.path.abspath(path))
        conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    else:
        conn = sqlite3.connect(path, timeout=timeout)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA synchronous=NORMAL')
        conn.executescript(SCHEMA)
        conn.commit()
        try:
            migrate(conn)
        except sqlite3.Error as exc:
            conn.rollback()
            print("Status database migration failed (continuing without the new fields): %s" % exc,
                  file=sys.stderr)
    conn.row_factory = sqlite3.Row
    return conn


def _col(row, name):
    """row[name], or None when the column does not exist (a database from older code)."""
    try:
        return row[name]
    except (IndexError, KeyError):
        return None


_SECRET_RE = re.compile(
    r'(?i)\b(token|access_token|password|passwd|secret|authorization|api[_-]?key|'
    r'access[_-]?key|signature|credential)s?(["\']?\s*[=:]\s*)(\S+)')
_BEARER_RE = re.compile(r'(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}')
_USERINFO_RE = re.compile(r'(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@')
_QUERY_RE = re.compile(r'(https?://[^\s?#]+)\?\S*')


def sanitize_error(error, limit=200):
    """Reduce an exception or message to one short, publishable line."""
    if error is None:
        return None
    if isinstance(error, BaseException):
        message = str(error)
        text = '%s: %s' % (type(error).__name__, message) if message else type(error).__name__
    else:
        text = str(error)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    text = lines[0] if lines else ''
    text = _USERINFO_RE.sub(r'\1', text)
    text = _QUERY_RE.sub(r'\1?...', text)
    text = _BEARER_RE.sub(r'\1 <redacted>', text)
    text = _SECRET_RE.sub(r'\1\2<redacted>', text)
    if len(text) > limit:
        text = text[:limit - 3] + '...'
    return text


def manifest_size(manifest):
    """Total compressed layer size from a schema 2 / OCI manifest, or None."""
    try:
        layers = manifest.get('layers') if isinstance(manifest, dict) else None
        if not layers:
            return None
        total = sum(int(layer.get('size') or 0) for layer in layers)
        return total or None
    except Exception:
        return None


def platform_digest(manifest, os_name='linux', architecture='amd64'):
    """The digest of one platform's manifest in a manifest list or OCI index, or None.

    Used only for the size shown on the status page; the sync identifies the image by the
    list's own digest, which this does not change.
    """
    try:
        entries = manifest.get('manifests') if isinstance(manifest, dict) else None
        if not entries:
            return None
        for item in entries:
            platform = item.get('platform') or {}
            if platform.get('os') == os_name and platform.get('architecture') == architecture \
                    and item.get('digest'):
                return item['digest']
        return None
    except Exception:
        return None


def count_tree(path, time_limit=20.0, clock=time.monotonic):
    """Number of entries (files, directories, symlinks) under path, path itself included.

    Symlinks are counted, not followed.  Returns None on error or when counting takes longer
    than time_limit seconds, so a huge or slow tree never holds up the sync for long.
    """
    try:
        if not os.path.isdir(path) or os.path.islink(path):
            return None
        deadline = clock() + time_limit
        errors = []
        total = 1
        for _, dirnames, filenames in os.walk(path, onerror=errors.append):
            total += len(dirnames) + len(filenames)
            if clock() > deadline:
                return None
        return None if errors else total
    except Exception:
        return None


def normalize_image(name):
    """Expand a short image name the same way the sync does.

    'ubuntu' -> 'registry.hub.docker.com/library/ubuntu:latest'
    """
    parts = name.split('/')
    if len(parts) == 1:
        registry, rest = DEFAULT_REGISTRY, 'library/' + parts[0]
    elif len(parts) == 2:
        registry, rest = DEFAULT_REGISTRY, name
    else:
        registry, rest = parts[0], '/'.join(parts[1:])
    if ':' not in rest.split('/')[-1]:
        rest += ':latest'
    return '%s/%s' % (registry, rest)


def short_image(image):
    """Drop the default registry and 'library/' namespace for display."""
    if image and image.startswith(DEFAULT_REGISTRY + '/'):
        image = image[len(DEFAULT_REGISTRY) + 1:]
        if image.startswith('library/'):
            image = image[len('library/'):]
    return image


def _read_boot_id():
    try:
        with open('/proc/sys/kernel/random/boot_id') as fp:
            return fp.read().strip()
    except OSError:
        return None


def _parse_iso(text):
    """Epoch seconds from an _iso() string, else None."""
    if not text:
        return None
    try:
        return calendar.timegm(time.strptime(text, '%Y-%m-%dT%H:%M:%SZ'))
    except (ValueError, TypeError):
        return None


def _iso(ts):
    if ts is None:
        return None
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ts))


def _round(value, digits=1):
    return None if value is None else round(value, digits)


def _percentile(values, pct):
    """Nearest-rank percentile; values need not be sorted."""
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    rank = max(1, int(-(-pct * len(values) // 100)))  # ceil without math
    return values[min(rank, len(values)) - 1]


def _run_counts(conn, run_id):
    counts = {'checked': 0, 'unchanged': 0, 'built': 0, 'relinked': 0,
              'failed': 0, 'verified': 0, 'expand_failed': 0}
    rows = conn.execute(
        "SELECT outcome, COUNT(*) FROM image_runs "
        "WHERE run_id = ? AND finished_at IS NOT NULL GROUP BY outcome", (run_id,))
    for outcome, count in rows:
        if outcome in ('unchanged', 'built', 'relinked', 'verified'):
            counts[outcome] += count
            counts['checked'] += count
        elif outcome == 'failed':
            counts['failed'] += count
            counts['checked'] += count
        elif outcome == 'expand_failed':
            counts['failed'] += count
            counts['expand_failed'] += count
    return counts


# ---------------------------------------------------------------------------
# Following `cvmfs_server publish` (used by the sync)
# ---------------------------------------------------------------------------

# The stages of a publish, in the order cvmfs_server prints them, with the label the page shows.
# Keep in step with PUBLISH_STAGE_LABEL in status/index.html.
PUBLISH_STAGES = (
    ('starting', 'Starting'),
    ('processing', 'Processing changes'),
    ('uploading', 'Uploading files'),
    ('hardlinks', 'Processing hardlinks'),
    ('bundles', 'Processing file bundles'),
    ('committing', 'Committing catalogs'),
    ('finishing_uploads', 'Finishing uploads'),
    ('exporting_manifest', 'Exporting manifest'),
    ('removing_tags', 'Removing old auto tags'),
    ('tagging', 'Tagging'),
    ('flushing', 'Flushing buffers'),
    ('signing', 'Signing manifest'),
    ('gc', 'Garbage collection'),
    ('gc_marking', 'GC: marking unreferenced objects'),
    ('gc_pruning', 'GC: pruning excluded subtrees'),
    ('gc_sweeping', 'GC: sweeping unreferenced objects'),
    ('gc_finishing', 'GC: finishing'),
    ('remounting', 'Remounting'),
)
PUBLISH_STAGE_ORDER = dict((name, i) for i, (name, _) in enumerate(PUBLISH_STAGES))

# The start of the stdout line that begins each stage (cvmfs_server_publish.sh, swissknife_sync.cc,
# sync_mediator.cc).  Other lines are passed through and otherwise ignored.
#
# Automatic garbage collection (GC) runs inside the publish, between signing and remounting.  It
# starts with "Running automatic garbage collection" (stage gc), then `cvmfs_swissknife gc` prints
# one "  --> ..." line per phase (garbage_collector_impl.h, the same from CVMFS 2.9 to 2.13; the
# pruning phase is newer and only for partial replicas): marking walks every catalog of every kept
# revision and is the long part, sweeping deletes, and after "done garbage collecting" the shell
# records last_gc in .cvmfs_status.json (gc_finishing).  A sync that runs older code, and databases
# written by it, only have gc for the whole collection.
#
# Matching is deliberately loose, so that older and newer CVMFS releases work: lines are compared
# in lower case, after leading dots and whitespace, bracketed tags such as "[INFO]" and a
# "Swissknife Sync:" style prefix are removed (CVMFS 2.12 added that prefix; 2.11 and older print
# "Processing changes..." without it), and only the start of the message has to match.  The shell
# script's messages ("Tagging", "Signing new manifest", ...) are unchanged from 2.9 to 2.13.
PUBLISH_MARKERS = (
    ('using auto tag', 'starting'),
    ('processing changes', 'processing'),
    ('waiting for upload of files', 'uploading'),
    ('processing hardlinks', 'hardlinks'),
    ('processing file bundles', 'bundles'),
    ('committing file catalog', 'committing'),
    ('serialized committing of file catalog', 'committing'),
    ('wait for all uploads', 'finishing_uploads'),
    ('waiting for all uploads', 'finishing_uploads'),
    ('exporting repository manifest', 'exporting_manifest'),
    ('removing outdated automatically generated tags', 'removing_tags'),
    ('removing outdated auto', 'removing_tags'),
    ('tagging ', 'tagging'),
    ('flushing file system buffers', 'flushing'),
    ('signing new manifest', 'signing'),
    ('running automatic garbage collection', 'gc'),
    ('running garbage collection', 'gc'),
    ('--> marking unreferenced', 'gc_marking'),
    ('--> pruning excluded', 'gc_pruning'),
    ('--> sweeping unreferenced', 'gc_sweeping'),
    ('--> done garbage collecting', 'gc_finishing'),
    ('remounting newly created repository revision', 'remounting'),
    ('forcing remount', 'remounting'),
)
# The GC stages, in order.  gc alone (older code) stands for the whole collection.
GC_STAGES = ('gc', 'gc_marking', 'gc_pruning', 'gc_sweeping', 'gc_finishing')


def is_gc_stage(name):
    """True for a stage of the automatic garbage collection (including future gc_* stages)."""
    return bool(name) and (name == 'gc' or name.startswith('gc_'))


_MARKER_PREFIX_RE = re.compile(r'^(?:\[[^\]]*\]\s*)*(?:(?:cvmfs_)?swissknife(?:\s+sync)?\s*:\s*)?')


_ARROW_RE = re.compile(r'^-+>\s*')


def publish_stage_of(line):
    """The stage a line of `cvmfs_server publish` output starts, or None.  Takes bytes or str."""
    if isinstance(line, bytes):
        line = line.decode('utf-8', 'replace')
    text = _MARKER_PREFIX_RE.sub('', line.strip().lstrip('.').strip().lower(), count=1)
    text = _ARROW_RE.sub('--> ', text, count=1)
    for prefix, stage in PUBLISH_MARKERS:
        if text.startswith(prefix):
            return stage
    return None


# While processing changes, cvmfs_server prints one dot, with no newline, per this many items.
PUBLISH_ITEMS_PER_DOT = 100
# A line longer than this is only kept in part: enough to recognise a stage marker.
_MAX_LINE = 4096


class PublishOutputParser(object):
    """Follows the stdout of `cvmfs_server publish` as it arrives, in chunks of any size.

    feed() takes raw bytes (lines may be split across chunks, dots arrive with no newline) and
    returns the stages entered, in order.  Pure: it never writes anything; `clock` only stamps
    last_output_at.
    """

    def __init__(self, clock=time.time):
        self._clock = clock
        self.stage = 'starting'
        self.dots = 0
        self.last_output_at = None
        self._line = bytearray()
        self._dots_only = True      # the current line so far is nothing but dots

    @property
    def items_done(self):
        """Changed items processed so far, from the dots (a lower bound, in steps of 100)."""
        return self.dots * PUBLISH_ITEMS_PER_DOT

    def feed(self, data):
        if not data:
            return []
        self.last_output_at = self._clock()
        entered = []
        for line_part, newline in self._split(data):
            if self._dots_only:
                stripped = line_part.lstrip(b'.')
                dots = len(line_part) - len(stripped)
                if dots and self.stage == 'starting':
                    # Progress dots with no "Processing changes" line seen (a release that words
                    # it differently): the dots only ever come while changes are processed.
                    self.stage = 'processing'
                    entered.append('processing')
                if self.stage == 'processing':
                    self.dots += dots
                if stripped:
                    self._dots_only = False
                line_part = stripped
            if len(self._line) < _MAX_LINE:
                self._line += line_part[:_MAX_LINE - len(self._line)]
            if newline:
                self._end_line(entered)
        return entered

    def close(self):
        """The output ended: a last line without a newline still counts."""
        entered = []
        if self._line:
            self._end_line(entered)
        return entered

    @staticmethod
    def _split(data):
        start = 0
        while True:
            end = data.find(b'\n', start)
            if end < 0:
                if start < len(data):
                    yield data[start:], False
                return
            yield data[start:end], True
            start = end + 1

    def _end_line(self, entered):
        line = bytes(self._line).strip()
        self._line = bytearray()
        self._dots_only = True
        stage = publish_stage_of(line) if line else None
        if stage is not None and stage != self.stage:
            self.stage = stage
            entered.append(stage)


def _wait_status(returncode):
    """A Popen return code as os.system() reports it: exit code << 8, or the signal number."""
    if returncode < 0:
        return -returncode
    return returncode << 8


class _DeferSignals(object):
    """While a publish runs, keep this process alive until the child has exited.

    Like system(3), SIGINT and SIGQUIT are ignored here (the child still gets them from the
    terminal).  SIGTERM and SIGHUP are held and delivered again once the child has exited, so the
    sync never dies while cvmfs_server is writing to a pipe that only it reads.  Only possible in
    the main thread; elsewhere this does nothing.
    """
    IGNORED = ('SIGINT', 'SIGQUIT')
    DEFERRED = ('SIGTERM', 'SIGHUP')

    def __init__(self):
        self.pending = []
        self._saved = {}

    def __enter__(self):
        if threading.current_thread() is not threading.main_thread():
            return self
        for name in self.IGNORED + self.DEFERRED:
            signum = getattr(signal, name, None)
            if signum is None:
                continue
            try:
                self._saved[signum] = signal.signal(signum, self._handler)
            except (ValueError, OSError):
                pass
        return self

    def _handler(self, signum, frame):
        if signal.Signals(signum).name in self.DEFERRED and signum not in self.pending:
            self.pending.append(signum)

    def __exit__(self, *exc):
        for signum, previous in self._saved.items():
            try:
                signal.signal(signum, previous if previous is not None else signal.SIG_DFL)
            except (ValueError, OSError):
                pass
        for signum in self.pending:
            os.kill(os.getpid(), signum)
        return False


class _PassThrough(object):
    """Writes the child's raw stdout bytes to our stdout, exactly as they came."""

    def __init__(self, out=None):
        if out is None:
            sys.stdout.flush()      # what we printed before goes first
            out = sys.stdout
        self._binary = getattr(out, 'buffer', None)
        self._text = out
        self._decoder = codecs.getincrementaldecoder('utf-8')('replace')
        self.broken = False

    def write(self, data):
        if self.broken:
            return
        try:
            if self._binary is not None:
                self._binary.write(data)
                self._binary.flush()
            else:   # a text stream with no bytes layer (tests redirecting stdout)
                self._text.write(self._decoder.decode(data))
                self._text.flush()
        except Exception:
            # Our stdout is gone; keep draining the pipe so the child can finish its publish.
            self.broken = True


class ProcIOSampler(object):
    """Bytes read and written so far (rchar + wchar in /proc/<pid>/io) by a process and every
    process it started, for publish stages that print nothing for a long time (GC marking).

    Each process's counters are kept as last seen, so the total never drops when one exits (what
    a process moves between the last reading and its exit is not counted).  Processes are told
    apart by pid and start time, so a reused pid is a new process.  Best effort: the first error
    that is not a process exiting under us (no /proc, no permission to read a process's io) turns
    the sampler off for good, and sample() returns None from then on.  `root` is the /proc mount
    (tests use a fake one).
    """

    def __init__(self, pid, root='/proc', interval=PUBLISH_IO_SAMPLE_SECONDS, clock=time.monotonic):
        self.pid = pid
        self.root = root
        self.interval = interval
        self._clock = clock
        self._seen = {}         # (pid, start time) -> rchar + wchar as last read
        self._last_at = None
        self.total = None
        self.enabled = True

    def maybe_sample(self):
        """The total, read again when the last reading is at least `interval` old."""
        if not self.enabled:
            return None
        now = self._clock()
        if self._last_at is None or now - self._last_at >= self.interval:
            self._last_at = now
            self.sample()
        return self.total

    def sample(self):
        if not self.enabled:
            return None
        try:
            stats = self._stats()
            if self.pid not in stats:
                return self.total       # already exited: keep what was counted
            children = {}
            for pid, (ppid, _) in stats.items():
                children.setdefault(ppid, []).append(pid)
            todo, tree = [self.pid], []
            while todo:
                pid = todo.pop()
                tree.append(pid)
                todo.extend(children.get(pid, ()))
            for pid in tree:
                moved = self._io(pid)
                if moved is not None:
                    self._seen[(pid, stats[pid][1])] = moved
            self.total = sum(self._seen.values())
            return self.total
        except Exception:
            self.enabled = False
            self.total = None
            return None

    def _stats(self):
        """{pid: (parent pid, start time)} of every process in root."""
        stats = {}
        for name in os.listdir(self.root):
            if not name.isdigit():
                continue
            try:
                with open(os.path.join(self.root, name, 'stat'), 'rb') as fp:
                    text = fp.read().decode('ascii', 'replace')
            except (FileNotFoundError, ProcessLookupError):
                continue
            # "pid (comm) state ppid ...": comm may hold spaces and parentheses, so split after the
            # last ")".  Field 22 (the 20th after comm) is the start time.
            fields = text[text.rindex(')') + 2:].split()
            stats[int(name)] = (int(fields[1]), fields[19] if len(fields) > 19 else '')
        return stats

    def _io(self, pid):
        try:
            with open(os.path.join(self.root, str(pid), 'io'), 'rb') as fp:
                text = fp.read().decode('ascii', 'replace')
        except (FileNotFoundError, ProcessLookupError):
            return None     # exited since the listing
        values = {}
        for line in text.splitlines():
            key, _, value = line.partition(':')
            values[key.strip()] = value.strip()
        return int(values['rchar']) + int(values['wchar'])


def _drain_after_exit(proc, fd, sink, parse, pause=0.05):
    """Read the rest of the child's output: while it runs, keep reading (it may be blocked on a
    full pipe); once it has exited, take only what is already in the pipe and stop.

    cvmfs_server can exit while a process it started still holds stdout open.  Waiting for EOF
    then would hang the sync, where os.system() used to return as soon as cvmfs_server exited.
    The pipe is read without blocking, so this never waits on anyone but the child.
    """
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    after_exit = 0
    while after_exit < 4096:    # bounded, in case something keeps writing after the child exited
        exited = proc.poll() is not None
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            if exited:
                return          # EAGAIN and the child is gone: nothing more to wait for
            time.sleep(pause)
            continue
        if not data:
            return              # EOF
        sink.write(data)
        parse(data)
        if exited:
            after_exit += 1


def run_publish(argv, recorder=None, out=None, clock=time.time, poll_seconds=5.0, io_root='/proc'):
    """Run `cvmfs_server publish` (argv), passing its stdout through unchanged, and report its
    stages to recorder (publish_stage, publish_progress, publish_done).

    stderr is inherited.  Returns the status os.system() would have returned (0 on success).
    The child is always waited for, also on an exception or a signal.  Following the output is
    best effort: if the parser or the recorder fails, the output is still passed through.

    For a recorder that takes it (follows_io), the I/O of cvmfs_server and its descendants is read
    from io_root at most every PUBLISH_IO_SAMPLE_SECONDS (see ProcIOSampler) and reported with the
    progress, so a publish that prints nothing can still be seen moving.
    """
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, bufsize=0)
    except OSError as exc:
        print("%s: %s" % (argv[0], exc), file=sys.stderr)
        return 127 << 8     # what the shell of os.system() returns for a missing command

    sink = _PassThrough(out)
    parser = PublishOutputParser(clock=clock)
    follow = [recorder is not None]
    io = None
    if recorder is not None and getattr(recorder, 'enabled', False) is True \
            and getattr(recorder, 'follows_io', False) is True:
        io = ProcIOSampler(proc.pid, root=io_root)

    def report(entered=(), done=False):
        if not follow[0]:
            return
        try:
            for stage in entered:
                recorder.publish_stage(stage)
            moved = io.maybe_sample() if io is not None else None
            if moved is None:
                recorder.publish_progress(parser.items_done, parser.last_output_at)
            else:
                recorder.publish_progress(parser.items_done, parser.last_output_at, io_bytes=moved)
            if done:
                recorder.publish_done()
        except Exception:
            follow[0] = False

    def parse(data):
        try:
            return parser.feed(data)
        except Exception:
            follow[0] = False
            return []

    fd = proc.stdout.fileno()
    with _DeferSignals():
        try:
            report(['starting'])
            while True:
                ready, _, _ = select.select([fd], [], [], poll_seconds)
                if not ready:
                    if proc.poll() is not None:
                        break       # exited, but something it started still holds stdout open
                    report()        # keeps "last output" honest during a quiet stage
                    continue
                data = os.read(fd, 65536)
                if not data:
                    break
                sink.write(data)
                report(parse(data))
                if proc.poll() is not None:
                    break           # see _drain_after_exit: never wait for a grandchild's EOF
        finally:
            # Drain whatever is left so the child never blocks on a full pipe, then reap it.
            try:
                # The stages in what is left count too: a publish that ends quickly often leaves its
                # last lines (tagging, signing, remounting) for here.
                _drain_after_exit(proc, fd, sink, lambda data: report(parse(data)))
            except OSError:
                pass
            proc.stdout.close()
            returncode = proc.wait()
            try:
                entered = parser.close()
            except Exception:
                entered = []
            report(entered, done=True)
    return _wait_status(returncode)


# ---------------------------------------------------------------------------
# Recording (used by the sync)
# ---------------------------------------------------------------------------

def _best_effort(method):
    """Never let a status problem escape into the sync."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        if self._disabled:
            return None
        try:
            return method(self, *args, **kwargs)
        except Exception as exc:
            self._errors += 1
            if self._errors == 1:
                self._log("Status recorder error in %s (continuing without it): %s"
                          % (method.__name__, exc))
            if self._errors >= MAX_RECORDER_ERRORS:
                self._disabled = True
                self._log("Status recorder disabled after %d errors" % self._errors)
            return None
    return wrapper


class NullRecorder(object):
    """Recorder that does nothing; used when --status-db is not given."""

    # The sync skips work that only feeds the status page (counting files, an extra manifest
    # request for the size) when this is false.
    enabled = False

    def __getattr__(self, name):
        return self._noop

    @staticmethod
    def _noop(*args, **kwargs):
        return None

    @contextlib.contextmanager
    def batch(self):
        yield


class StatusRecorder(object):
    """Write-side API used by cvmfs-singularity-sync.

    All methods are no-ops until start_run() succeeds, and none of them raise.
    `clock` returns wall-clock seconds; durations are differences of it.
    """

    def __init__(self, path, clock=time.time, host=None, pid=None, boot_id=None, log=None):
        self._path = path
        self._clock = clock
        self._host = host or socket.gethostname()
        self._pid = pid if pid is not None else os.getpid()
        self._boot_id = boot_id if boot_id is not None else _read_boot_id()
        self._log = log or (lambda msg: print(msg, file=sys.stderr))
        self._conn = None
        self._disabled = False
        self._errors = 0
        self._batching = False
        self.run_id = None
        self._entries = []
        self._entry_idx = None
        self._dry_run = False
        self._image_id = None
        self._phase = None
        self._phase_start = None
        self._outcome_hint = None
        self._phases_ran = []
        self._v2 = False            # the database has the schema 2 columns and tables
        self._pub = None            # the publish being followed: {'stage', 'started', 'image'}
        self._pub_written = None    # (items_done, last_output_at, io_bytes) as last written
        self._pub_written_at = None

    # run_publish() reads the publish's I/O for recorders that say they take it.
    follows_io = True

    @property
    def enabled(self):
        return not self._disabled

    # -- internals ---------------------------------------------------------

    def _commit(self):
        if not self._batching:
            self._conn.commit()

    def _active(self):
        return self.run_id is not None and self._conn is not None

    def _close_phase(self, now):
        if self._image_id is None or self._phase is None:
            return
        if self._phase in PHASES:
            column = self._phase + '_s'
            self._conn.execute(
                "UPDATE image_runs SET {0} = COALESCE({0}, 0) + ? WHERE id = ?".format(column),
                (max(0.0, now - self._phase_start), self._image_id))
        self._phase = None
        self._phase_start = None

    def _close_entry(self, now):
        if self._entry_idx is None:
            return
        self._conn.execute(
            "UPDATE run_entries SET finished_at = ? "
            "WHERE run_id = ? AND idx = ? AND finished_at IS NULL",
            (now, self.run_id, self._entry_idx))
        self._entry_idx = None

    def _end_image(self, now, outcome, error):
        self._close_phase(now)
        if self._pub is not None and self._pub['image'] == self._image_id:
            self._finish_publish(now)
        if self._v2:
            # The hint is the outcome now; the phases that ran only matter for changes.
            self._conn.execute(
                "UPDATE image_runs SET outcome_hint = NULL, pub_stage = NULL, pub_stage_started_at = NULL, "
                "phases_ran = CASE WHEN ? THEN phases_ran END WHERE id = ?",
                (outcome not in ('unchanged', 'verified'), self._image_id))
        # Hash and size only matter for images that changed; dropping them
        # from the (very common) unchanged rows keeps the database small.
        keep_detail = outcome not in ('unchanged', 'verified')
        self._conn.execute(
            "UPDATE image_runs SET finished_at = ?, outcome = ?, error = ?, phase = NULL, "
            "phase_started_at = NULL, "
            "image_hash = CASE WHEN ? THEN image_hash END, "
            "compressed_bytes = CASE WHEN ? THEN compressed_bytes END WHERE id = ?",
            (now, outcome, error, keep_detail, keep_detail, self._image_id))
        if outcome in AVAILABLE_OUTCOMES and not self._dry_run and self._entry_idx is not None:
            self._conn.execute(
                "UPDATE entry_first_seen SET first_published_at = ? "
                "WHERE entry = ? AND first_published_at IS NULL",
                (now, self._entries[self._entry_idx]))
        self._image_id = None
        self._outcome_hint = None
        self._phases_ran = []

    def _publish_target(self):
        """(table, key column, key) of the row that holds the publish in progress."""
        if self._pub is not None and self._pub['image'] is not None:
            return 'image_runs', 'id', self._pub['image']
        return 'runs', 'run_id', self.run_id

    def _finish_stage(self, now):
        pub = self._pub
        if pub is None or pub['stage'] is None:
            return
        self._conn.execute(
            "INSERT INTO publish_stages (run_id, image_run_id, stage, started_at, seconds) "
            "VALUES (?, ?, ?, ?, ?)",
            (self.run_id, pub['image'], pub['stage'], pub['started'], max(0.0, now - pub['started'])))
        pub['stage'] = None

    def _finish_publish(self, now):
        self._finish_stage(now)
        table, key, value = self._publish_target()
        self._conn.execute(
            "UPDATE {0} SET pub_stage = NULL, pub_stage_started_at = NULL, pub_last_output_at = NULL, "
            "pub_items_done = NULL, pub_items_changed_at = NULL, pub_io_bytes = NULL, "
            "pub_io_changed_at = NULL WHERE {1} = ?".format(table, key), (value,))
        self._conn.execute(
            "DELETE FROM publish_samples WHERE run_id = ? AND image_run_id IS ?",
            (self.run_id, self._pub['image']))
        self._pub = None
        self._pub_written = None
        self._pub_written_at = None

    # -- run lifecycle -----------------------------------------------------

    @contextlib.contextmanager
    def batch(self):
        """Group many writes into one transaction (bulk simulation, tests)."""
        self._batching = True
        try:
            yield
        finally:
            self._batching = False
            if self._conn is not None:
                try:
                    self._conn.commit()
                except Exception:
                    pass

    @_best_effort
    def start_run(self, source, entries, dry_run=False):
        if self._conn is None:
            self._conn = connect(self._path)
        conn = self._conn
        self._v2 = schema_complete(conn)
        now = self._clock()
        self._entries = list(entries)
        self._dry_run = bool(dry_run)

        # Any run still marked running was killed; close it out.
        stale = [row[0] for row in conn.execute("SELECT run_id FROM runs WHERE state = 'running'")]
        if self._v2:
            conn.execute("DELETE FROM publish_samples")     # only ever needed by a live publish
        for run_id in stale:
            last = conn.execute(
                "SELECT MAX(COALESCE(finished_at, phase_started_at, started_at)) "
                "FROM image_runs WHERE run_id = ?", (run_id,)).fetchone()[0]
            conn.execute(
                "UPDATE image_runs SET outcome = 'aborted', error = 'run was interrupted', "
                "finished_at = COALESCE(phase_started_at, started_at), phase = NULL "
                "WHERE run_id = ? AND finished_at IS NULL", (run_id,))
            counts = _run_counts(conn, run_id)
            conn.execute(
                "UPDATE runs SET state = 'aborted', finished_at = COALESCE(?, started_at), "
                "n_checked = ?, n_unchanged = ?, n_built = ?, n_relinked = ?, n_failed = ? "
                "WHERE run_id = ?",
                (last, counts['checked'], counts['unchanged'], counts['built'],
                 counts['relinked'], counts['failed'], run_id))
            conn.execute("UPDATE run_entries SET tags = NULL WHERE run_id = ?", (run_id,))

        digest = hashlib.sha256('\n'.join(self._entries).encode('utf-8')).hexdigest()
        cur = conn.execute(
            "INSERT INTO runs (started_at, state, phase, host, pid, boot_id, source, "
            "source_sha256, dry_run, entries_total) VALUES (?, 'running', 'images', ?, ?, ?, ?, ?, ?, ?)",
            (now, self._host, self._pid, self._boot_id, source, digest,
             1 if self._dry_run else 0, len(self._entries)))
        self.run_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO run_entries (run_id, idx, entry) VALUES (?, ?, ?)",
            [(self.run_id, idx, entry) for idx, entry in enumerate(self._entries)])

        if not self._dry_run:
            baseline = conn.execute("SELECT COUNT(*) FROM entry_first_seen").fetchone()[0] == 0
            conn.executemany(
                "INSERT OR IGNORE INTO entry_first_seen (entry, first_seen_at, first_run_id, baseline) "
                "VALUES (?, ?, ?, ?)",
                [(entry, now, self.run_id, 1 if baseline else 0) for entry in self._entries])
        self._commit()
        return self.run_id

    @_best_effort
    def entry(self, idx):
        """List entry number `idx` (0-based, in start_run order) is starting."""
        if not self._active():
            return
        now = self._clock()
        self._close_entry(now)
        self._entry_idx = idx
        self._conn.execute(
            "UPDATE run_entries SET started_at = ? WHERE run_id = ? AND idx = ?",
            (now, self.run_id, idx))
        self._commit()

    @_best_effort
    def expanded(self, image, tags):
        """The current wildcard entry (`image`, ending in the glob) expanded to these tags."""
        if not self._active() or self._entry_idx is None:
            return
        tags = list(tags)
        now = self._clock()
        self._conn.execute(
            "UPDATE run_entries SET n_tags = ?, tags = ? WHERE run_id = ? AND idx = ?",
            (len(tags), json.dumps(tags), self.run_id, self._entry_idx))
        # A marker row, so a tag-listing failure streak ends when listing works again.
        self._conn.execute(
            "INSERT INTO image_runs (run_id, entry_idx, image, started_at, finished_at, attempts, outcome) "
            "VALUES (?, ?, ?, ?, ?, 1, 'expanded')", (self.run_id, self._entry_idx, image, now, now))
        self._commit()

    @_best_effort
    def expand_failed(self, image, error):
        """Listing tags for the current wildcard entry failed."""
        if not self._active():
            return
        now = self._clock()
        self._conn.execute(
            "INSERT INTO image_runs (run_id, entry_idx, image, started_at, finished_at, "
            "attempts, outcome, error) VALUES (?, ?, ?, ?, ?, 1, 'expand_failed', ?)",
            (self.run_id, self._entry_idx, image, now, now, sanitize_error(error)))
        self._commit()

    @_best_effort
    def image_start(self, image):
        if not self._active():
            return
        now = self._clock()
        if self._image_id is not None:
            self._end_image(now, 'failed', 'superseded before completion')
        cur = self._conn.execute(
            "INSERT INTO image_runs (run_id, entry_idx, image, started_at, attempts) "
            "VALUES (?, ?, ?, ?, 0)", (self.run_id, self._entry_idx, image, now))
        self._image_id = cur.lastrowid
        self._phase = None
        self._outcome_hint = None
        self._phases_ran = []
        self._commit()

    @_best_effort
    def attempt(self, number):
        if not self._active() or self._image_id is None:
            return
        now = self._clock()
        self._close_phase(now)
        if self._pub is not None:
            self._finish_publish(now)
        self._outcome_hint = None
        self._phases_ran = []
        self._conn.execute("UPDATE image_runs SET attempts = ? WHERE id = ?",
                           (number, self._image_id))
        if self._v2:
            self._conn.execute(
                "UPDATE image_runs SET outcome_hint = NULL, phases_ran = NULL, items_total = NULL "
                "WHERE id = ?", (self._image_id,))
        self._commit()

    @_best_effort
    def phase(self, name):
        """The current image entered phase `name` (manifest/build/move/publish)."""
        if not self._active() or self._image_id is None:
            return
        now = self._clock()
        self._close_phase(now)
        self._phase = name
        self._phase_start = now
        if name not in self._phases_ran:
            self._phases_ran.append(name)
        self._conn.execute(
            "UPDATE image_runs SET phase = ?, phase_started_at = ? WHERE id = ?",
            (name, now, self._image_id))
        if self._v2:
            self._conn.execute("UPDATE image_runs SET phases_ran = ? WHERE id = ?",
                               (','.join(self._phases_ran), self._image_id))
        self._commit()

    @_best_effort
    def phase_done(self):
        if not self._active() or self._image_id is None or self._phase is None:
            return
        self._close_phase(self._clock())
        self._conn.execute(
            "UPDATE image_runs SET phase = NULL, phase_started_at = NULL WHERE id = ?",
            (self._image_id,))
        self._commit()

    @_best_effort
    def info(self, image_hash=None, compressed_bytes=None, items_total=None):
        if not self._active() or self._image_id is None:
            return
        self._conn.execute(
            "UPDATE image_runs SET image_hash = COALESCE(?, image_hash), "
            "compressed_bytes = COALESCE(?, compressed_bytes) WHERE id = ?",
            (image_hash, compressed_bytes, self._image_id))
        if items_total is not None and self._v2:
            self._conn.execute("UPDATE image_runs SET items_total = ? WHERE id = ?",
                               (items_total, self._image_id))
        self._commit()

    @_best_effort
    def count_items(self, path, time_limit=20.0):
        """Count the entries of the built sandbox at path: about how many items the publish
        will process.  Takes at most time_limit seconds; skipped on any error."""
        if not self._active() or self._image_id is None or not self._v2:
            return None
        total = count_tree(path, time_limit=time_limit)
        if total is not None:
            self._conn.execute("UPDATE image_runs SET items_total = ? WHERE id = ?",
                               (total, self._image_id))
            self._commit()
        return total

    def note(self, outcome):
        """Hint how the current attempt changed CVMFS: unchanged/relinked/built."""
        self._outcome_hint = outcome
        self._save_hint(outcome)

    def outcome_hint(self):
        """The latest note() of the current attempt, or None."""
        return self._outcome_hint

    @_best_effort
    def _save_hint(self, outcome):
        # Written at once, so the page can tell a relink from a build while it is running.
        if not self._active() or self._image_id is None or not self._v2:
            return
        self._conn.execute("UPDATE image_runs SET outcome_hint = ? WHERE id = ?",
                           (outcome, self._image_id))
        self._commit()

    # -- publish stages ----------------------------------------------------

    @_best_effort
    def publish_stage(self, name):
        """The `cvmfs_server publish` in progress entered stage `name` (see PUBLISH_STAGES).

        It belongs to the current image, or to the run when there is none (the cleanup).
        """
        if not self._active() or not self._v2:
            return
        now = self._clock()
        if self._pub is not None and self._pub['image'] != self._image_id:
            self._finish_publish(now)   # left over from an image that ended
        if self._pub is None:
            self._pub = {'stage': None, 'started': None, 'image': self._image_id,
                         'items': 0, 'io': None, 'sampled_at': None}
        if self._pub['stage'] == name:
            return
        self._finish_stage(now)
        self._pub['stage'] = name
        self._pub['started'] = now
        table, key, value = self._publish_target()
        self._conn.execute(
            "UPDATE {0} SET pub_stage = ?, pub_stage_started_at = ? WHERE {1} = ?".format(table, key),
            (name, now, value))
        self._sample(now)   # the start of a stage is the start of its rate
        self._commit()

    def _sample(self, now):
        """Store (now, stage, items, io) for the publish in progress, and forget samples that are
        older than any window needs."""
        pub = self._pub
        self._conn.execute(
            "INSERT INTO publish_samples (run_id, image_run_id, t, stage, items_done, io_bytes) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (self.run_id, pub['image'], now, pub['stage'], pub['items'], pub['io']))
        self._conn.execute(
            "DELETE FROM publish_samples WHERE run_id = ? AND image_run_id IS ? AND t < ?",
            (self.run_id, pub['image'], now - KEEP_PUBLISH_SAMPLES_SECONDS))
        pub['sampled_at'] = now

    @_best_effort
    def publish_progress(self, items_done, last_output_at, force=False, io_bytes=None):
        """Items processed so far, the time of the publish's last output and, when known, the
        bytes read and written by cvmfs_server and its descendants so far.  Throttled: written at
        most every PUBLISH_PROGRESS_SECONDS, and only when something changed; a sample for the
        rate is kept at most every PUBLISH_SAMPLE_SECONDS."""
        if not self._active() or self._pub is None:
            return
        now = self._clock()
        pub = self._pub
        values = (items_done or None, last_output_at, io_bytes)
        if values == self._pub_written:
            return
        if not force and self._pub_written_at is not None \
                and now - self._pub_written_at < PUBLISH_PROGRESS_SECONDS:
            return
        if items_done and items_done > pub.get('items', 0):
            pub['items'] = items_done
            pub['items_at'] = now
        if io_bytes is not None and (pub.get('io') is None or io_bytes > pub['io']):
            if io_bytes > (pub.get('io') or 0):
                pub['io_at'] = now
            pub['io'] = io_bytes
        table, key, value = self._publish_target()
        if self._v2:
            self._conn.execute(
                "UPDATE {0} SET pub_items_done = ?, pub_last_output_at = ?, pub_items_changed_at = ?, "
                "pub_io_bytes = ?, pub_io_changed_at = ? WHERE {1} = ?".format(table, key),
                (values[0], last_output_at, pub.get('items_at'), pub.get('io'), pub.get('io_at'), value))
            if pub.get('sampled_at') is None or now - pub['sampled_at'] >= PUBLISH_SAMPLE_SECONDS:
                self._sample(now)
        else:
            self._conn.execute(
                "UPDATE {0} SET pub_items_done = ?, pub_last_output_at = ? WHERE {1} = ?".format(table, key),
                (values[0], last_output_at, value))
        self._commit()
        self._pub_written = values
        self._pub_written_at = now

    @_best_effort
    def publish_done(self):
        """The publish ended (either way): record the last stage and clear the live fields."""
        if not self._active() or self._pub is None:
            return
        self._finish_publish(self._clock())
        self._commit()

    @_best_effort
    def image_end(self, retval, error=None):
        """The current image is done.  A non-zero retval means it failed."""
        if not self._active() or self._image_id is None:
            return
        now = self._clock()
        if retval:
            outcome = 'failed'
            message = sanitize_error(error) if error is not None else 'return code %s' % retval
        else:
            outcome = self._outcome_hint or ('verified' if self._dry_run else 'unchanged')
            message = None
        self._end_image(now, outcome, message)
        self._commit()

    @_best_effort
    def run_phase(self, name):
        if not self._active():
            return
        now = self._clock()
        self._close_entry(now)
        if name == 'cleanup':
            self._conn.execute(
                "UPDATE runs SET phase = ?, cleanup_started_at = ? WHERE run_id = ?",
                (name, now, self.run_id))
        else:
            self._conn.execute("UPDATE runs SET phase = ? WHERE run_id = ?", (name, self.run_id))
        self._commit()

    @_best_effort
    def finish_run(self, exit_code):
        """End the run.  exit_code None means it ended abnormally."""
        if not self._active():
            return
        now = self._clock()
        if self._image_id is not None:
            self._end_image(now, 'failed', 'run ended while processing this image')
        if self._pub is not None:
            self._finish_publish(now)
        self._close_entry(now)
        counts = _run_counts(self._conn, self.run_id)
        state = 'completed' if exit_code is not None else 'error'
        self._conn.execute(
            "UPDATE runs SET finished_at = ?, state = ?, exit_code = ?, n_checked = ?, "
            "n_unchanged = ?, n_built = ?, n_relinked = ?, n_failed = ? WHERE run_id = ?",
            (now, state, exit_code, counts['checked'], counts['unchanged'], counts['built'],
             counts['relinked'], counts['failed'], self.run_id))
        # The expanded tag lists are only needed for "what is next" while running.
        self._conn.execute("UPDATE run_entries SET tags = NULL WHERE run_id = ?", (self.run_id,))
        self._conn.commit()
        self.run_id = None
        self._conn.close()
        self._conn = None


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------

def prune(conn, now=None, keep_unchanged_days=3, keep_changes_days=365, keep_entries_days=3):
    """Delete old detail rows.  Run summaries in `runs` are kept.

    Unchanged checks are most of the rows and only matter for the recent
    lists and the ETA, so they are kept briefly.  The latest successful row of
    every image is always kept, so failure streaks can find their start.
    """
    now = now or time.time()
    deleted = {}
    cur = conn.execute(
        "DELETE FROM image_runs WHERE outcome IN ('unchanged', 'verified', 'aborted', 'expanded') "
        "AND finished_at < ? AND id NOT IN ("
        "  SELECT MAX(id) FROM image_runs "
        "  WHERE outcome IN ('unchanged', 'verified', 'built', 'relinked', 'expanded') GROUP BY image)",
        (now - keep_unchanged_days * DAY,))
    deleted['unchanged'] = cur.rowcount
    cur = conn.execute(
        "DELETE FROM image_runs WHERE finished_at < ?", (now - keep_changes_days * DAY,))
    deleted['changes'] = cur.rowcount
    cur = conn.execute(
        "DELETE FROM run_entries WHERE run_id IN "
        "(SELECT run_id FROM runs WHERE state != 'running' AND started_at < ?)",
        (now - keep_entries_days * DAY,))
    deleted['run_entries'] = cur.rowcount
    if _has_table(conn, 'publish_stages'):
        cur = conn.execute("DELETE FROM publish_stages WHERE started_at < ?",
                           (now - KEEP_PUBLISH_STAGES_DAYS * DAY,))
        deleted['publish_stages'] = cur.rowcount
    if _has_table(conn, 'publish_samples'):
        # The recorder deletes them when the publish ends; these are left by a killed sync.
        cur = conn.execute("DELETE FROM publish_samples WHERE t < ?", (now - DAY,))
        deleted['publish_samples'] = cur.rowcount
    conn.commit()
    return deleted


# ---------------------------------------------------------------------------
# Reading: the status.json snapshot
# ---------------------------------------------------------------------------

def _process_alive(run, marker='cvmfs-singularity-sync'):
    """True/False if we can tell whether the run's process is alive, else None."""
    if run['host'] != socket.gethostname():
        return None
    boot_id = _read_boot_id()
    if run['boot_id'] and boot_id and run['boot_id'] != boot_id:
        return False
    pid = run['pid']
    if not pid:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    if marker:
        try:
            with open('/proc/%d/cmdline' % pid, 'rb') as fp:
                if marker.encode() not in fp.read():
                    return False  # PID was reused by something else
        except OSError:
            pass
    return True


def _previous_build(conn, image, exclude_id=None):
    """Most recent successful build of this image, else of its repository."""
    row = conn.execute(
        "SELECT build_s, finished_at, manifest_s, move_s, publish_s FROM image_runs "
        "WHERE image = ? AND outcome = 'built' AND id IS NOT ? "
        "ORDER BY finished_at DESC LIMIT 1", (image, exclude_id)).fetchone()
    basis = 'image'
    if row is None and ':' in image:
        prefix = image.rsplit(':', 1)[0] + ':'
        row = conn.execute(
            "SELECT build_s, finished_at, manifest_s, move_s, publish_s FROM image_runs "
            "WHERE substr(image, 1, ?) = ? AND outcome = 'built' AND id IS NOT ? "
            "ORDER BY finished_at DESC LIMIT 1", (len(prefix), prefix, exclude_id)).fetchone()
        basis = 'repository'
    if row is None:
        return None
    total = sum(v for v in (row['manifest_s'], row['build_s'], row['move_s'], row['publish_s']) if v)
    return {'build_s': _round(row['build_s']), 'total_s': _round(total),
            'finished_at': _iso(row['finished_at']), 'basis': basis}


def _image_path(hint, phases):
    """How the current attempt is publishing the image: build, relink or unchanged (or None)."""
    if 'build' in phases or hint == 'built':
        return 'build'
    if hint == 'relinked':
        return 'relink'
    if hint == 'unchanged':
        return 'unchanged'
    return None


def _sample_before(samples, t, key):
    """The last sample at or before t that has `key`, else the first one after (a shorter window)."""
    best = None
    for sample in samples:
        if sample[key] is None:
            continue
        if sample['t'] <= t:
            best = sample
        elif best is None:
            return sample
        else:
            break
    return best


def _publish_recent(conn, row, now, image_run_id, run_id, items_total):
    """publish.recent: how much the publish moved lately, from the samples (schema 3), or None.

    Items over the last PUBLISH_RATE_WINDOW_SECONDS (or since the stage began, when shorter) while
    processing changes, with the rate and, when the size is known, the time left at that rate; bytes
    of I/O over the last PUBLISH_IO_WINDOW_SECONDS; and when each last went up.
    """
    if not _has_table(conn, 'publish_samples'):
        return None
    if image_run_id is not None:
        samples = conn.execute(
            "SELECT t, stage, items_done, io_bytes FROM publish_samples WHERE image_run_id = ? "
            "ORDER BY t, id", (image_run_id,)).fetchall()
    else:
        samples = conn.execute(
            "SELECT t, stage, items_done, io_bytes FROM publish_samples WHERE run_id = ? "
            "AND image_run_id IS NULL ORDER BY t, id", (run_id,)).fetchall()
    recent = {}
    stage = _col(row, 'pub_stage')
    stage_start = _col(row, 'pub_stage_started_at')
    items_now = _col(row, 'pub_items_done') or 0
    if stage == 'processing' and samples and stage_start is not None:
        start = max(now - PUBLISH_RATE_WINDOW_SECONDS, stage_start)
        base = _sample_before([r for r in samples if r['t'] >= stage_start], start, 'items_done')
        if base is not None:
            window = max(0.0, now - base['t'])
            items = max(0, items_now - (base['items_done'] or 0))
            recent['items'] = items
            recent['window_s'] = _round(window, 0)
            if window >= 120:
                rate = items / window
                recent['items_per_min'] = _round(rate * 60)
                changed = _col(row, 'pub_items_changed_at')
                # No time left "at this rate" once the count has stopped: the rate is history then.
                if items_total and rate > 0 and items_now < items_total and changed is not None \
                        and now - changed < STUCK_QUIET_SECONDS:
                    recent['eta_s'] = _round((items_total - items_now) / rate, 0)
    if _col(row, 'pub_items_changed_at') is not None:
        recent['items_changed_at'] = _iso(_col(row, 'pub_items_changed_at'))
    io_now = _col(row, 'pub_io_bytes')
    if io_now is not None:
        base = _sample_before(samples, now - PUBLISH_IO_WINDOW_SECONDS, 'io_bytes')
        if base is not None:
            recent['io_bytes'] = max(0, io_now - base['io_bytes'])
            recent['io_window_s'] = _round(max(0.0, now - base['t']), 0)
        if _col(row, 'pub_io_changed_at') is not None:
            recent['io_changed_at'] = _iso(_col(row, 'pub_io_changed_at'))
    return recent or None


def _last_movement(row):
    """(time, kind) of the publish's latest sign of life: output, items or I/O, or (None, None)."""
    best = (None, None)
    for column, kind in (('pub_last_output_at', 'output'), ('pub_items_changed_at', 'items'),
                         ('pub_io_changed_at', 'io')):
        value = _col(row, column)
        if value is not None and (best[0] is None or value >= best[0]):
            best = (value, kind)
    return best


def _publish_info(conn, row, since, image_run_id=None, run_id=None, items_total=None, now=None):
    """current.publish: the stage of the publish in progress, from an image_runs or runs row with
    the schema 2 pub_* columns, and the stages already finished.  None when not publishing."""
    stage = _col(row, 'pub_stage')
    if not stage:
        return None
    info = {
        'stage': stage,
        'stage_started_at': _iso(_col(row, 'pub_stage_started_at')),
        'last_output_at': _iso(_col(row, 'pub_last_output_at')),
        'items_done': _col(row, 'pub_items_done') or 0,
        'stages': [],
    }
    if items_total:
        info['items_total'] = items_total
    if _has_table(conn, 'publish_stages'):
        if image_run_id is not None:
            rows = conn.execute(
                "SELECT stage, started_at, seconds FROM publish_stages WHERE image_run_id = ? AND started_at >= ? "
                "ORDER BY started_at, id", (image_run_id, since or 0))
        else:
            rows = conn.execute(
                "SELECT stage, started_at, seconds FROM publish_stages WHERE run_id = ? AND image_run_id IS NULL "
                "AND started_at >= ? ORDER BY started_at, id", (run_id, since or 0))
        rows = rows.fetchall()
        info['stages'] = [{'name': r['stage'], 'seconds': _round(r['seconds'])} for r in rows]
    else:
        rows = []
    if is_gc_stage(stage):
        # When the garbage collection began: its first finished stage, else the current one.
        # Only GC stages after the last non-GC stage count (an earlier, failed publish of the same
        # image may have had its own).
        started = _col(row, 'pub_stage_started_at')
        for r in reversed(rows):
            if not is_gc_stage(r['stage']):
                break
            started = r['started_at']
        info['gc_started_at'] = _iso(started)
    if now is not None:
        recent = _publish_recent(conn, row, now, image_run_id, run_id, items_total)
        if recent:
            info['recent'] = recent
    moved_at, _ = _last_movement(row)
    if moved_at is not None:
        info['last_movement_at'] = _iso(moved_at)
    return info


def _publish_stage_stats(conn, now, seconds=7 * DAY):
    """Per-stage publish durations: {'image': [...], 'cleanup': [...]}, each in stage order."""
    if not _has_table(conn, 'publish_stages'):
        return None
    groups = {}
    for row in conn.execute(
            "SELECT stage, image_run_id IS NULL AS cleanup, seconds FROM publish_stages "
            "WHERE started_at >= ?", (now - seconds,)):
        key = ('cleanup' if row['cleanup'] else 'image', row['stage'])
        groups.setdefault(key, []).append(row['seconds'])
    if not groups:
        return None
    out = {'image': [], 'cleanup': []}
    for (kind, stage) in sorted(groups, key=lambda k: (k[0], PUBLISH_STAGE_ORDER.get(k[1], 99), k[1])):
        values = groups[(kind, stage)]
        out[kind].append({'stage': stage, 'n': len(values),
                          'p50_s': _round(_percentile(values, 50)),
                          'p90_s': _round(_percentile(values, 90)),
                          'max_s': _round(max(values)),
                          'total_s': _round(sum(values), 0)})
    return out


def _slowest_publishes(conn, now, seconds=7 * DAY, limit=5):
    """stats.slowest_publishes_7d: the image publishes that took longest, without garbage collection.

    CVMFS runs its automatic garbage collection inside a publish, about once a day, and on a big
    repository it takes hours.  Ranked by total time, those publishes would always come first, for
    a reason that has nothing to do with the image.  So each publish is ranked by its own time,
    publish_s minus the seconds of its GC stages, and the GC is reported apart (gc_s).  A publish
    without recorded stages (a database from before schema 2) counts with publish_s as it is.  The
    publish at the end of a run's cleanup has no image and is left out.
    """
    gc_sql = 'NULL'
    if _has_table(conn, 'publish_stages'):
        gc_sql = ("(SELECT SUM(s.seconds) FROM publish_stages s WHERE s.image_run_id = r.id "
                  "AND (s.stage = 'gc' OR s.stage LIKE 'gc\\_%' ESCAPE '\\'))")
    rows = conn.execute(
        "SELECT * FROM (SELECT r.*, COALESCE({0}, 0) AS gc_total FROM image_runs r "
        "               WHERE r.outcome IN ('built', 'relinked') AND r.finished_at >= ? "
        "               AND r.publish_s IS NOT NULL) "
        "ORDER BY MAX(publish_s - gc_total, 0) DESC, finished_at DESC, id DESC LIMIT ?".format(gc_sql),
        (now - seconds, limit)).fetchall()
    out = []
    for r in rows:
        gc = r['gc_total'] or 0.0
        item = {'image': r['image'], 'outcome': r['outcome'],
                'publish_s': _round(max(0.0, r['publish_s'] - gc), 0),
                'finished_at': _iso(r['finished_at'])}
        if _round(gc, 0):
            item['gc_s'] = _round(gc, 0)
        if r['compressed_bytes'] is not None:
            item['compressed_bytes'] = r['compressed_bytes']
        items_total = _col(r, 'items_total')
        if items_total:
            item['items_total'] = items_total
        out.append(item)
    return out


def gc_history(conn, limit=GC_HISTORY_KEEP):
    """The garbage collections that completed, newest first, from the recorded publish stages.

    A collection completed when its publish went on from a GC stage to remounting: CVMFS aborts
    the publish when GC fails, and a sync that is killed never records the stage.  Each item has
    started_at, finished_at (epoch seconds), seconds and phases [(stage, seconds), ...].  Stages
    are kept KEEP_PUBLISH_STAGES_DAYS, so older collections are not known.
    """
    if not _has_table(conn, 'publish_stages'):
        return []
    groups = conn.execute(
        "SELECT DISTINCT run_id, image_run_id FROM publish_stages "
        "WHERE stage = 'gc' OR stage LIKE 'gc\\_%' ESCAPE '\\'").fetchall()
    done = []
    for group in groups:
        if group['image_run_id'] is not None:
            rows = conn.execute(
                "SELECT stage, started_at, seconds FROM publish_stages WHERE image_run_id = ? "
                "ORDER BY started_at, id", (group['image_run_id'],))
        else:
            rows = conn.execute(
                "SELECT stage, started_at, seconds FROM publish_stages WHERE run_id = ? "
                "AND image_run_id IS NULL ORDER BY started_at, id", (group['run_id'],))
        gc = None
        for row in rows:
            if is_gc_stage(row['stage']):
                if gc is None:
                    gc = {'started_at': row['started_at'], 'phases': []}
                gc['phases'].append((row['stage'], row['seconds']))
            elif row['stage'] == 'remounting' and gc is not None:
                gc['finished_at'] = row['started_at']
                gc['seconds'] = sum(sec for _, sec in gc['phases'])
                done.append(gc)
                gc = None
            else:
                gc = None   # another publish began, or the stages are out of order
    done.sort(key=lambda g: g['finished_at'], reverse=True)
    return done[:limit]


_LAPSE_RE = re.compile(r'^\s*(\d+)\s*(second|sec|minute|min|hour|day|week|fortnight)s?\s+ago\s*$', re.I)
_LAPSE_UNIT = {'second': 1, 'sec': 1, 'minute': 60, 'min': 60, 'hour': 3600, 'day': DAY,
               'week': 7 * DAY, 'fortnight': 14 * DAY}


def lapse_seconds(text):
    """Seconds in a CVMFS_AUTO_GC_LAPSE such as "1 day ago" or "12 hours ago", else None.

    Only the simple "N unit(s) ago" form is understood (GNU date accepts much more: months and
    years have no fixed length, so they are not converted).
    """
    match = _LAPSE_RE.match(text or '')
    if not match:
        return None
    return int(match.group(1)) * _LAPSE_UNIT[match.group(2).lower()]


_MONTHS = dict((name, i + 1) for i, name in enumerate(
    ('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec')))
_DATE_UTC_RE = re.compile(
    r'^\s*(?:[A-Za-z]{3},?\s+)?([A-Za-z]{3})\s+(\d{1,2})\s+(\d{1,2}):(\d{2}):(\d{2})\s+'
    r'(?:UTC|GMT|Z)\s+(\d{4})\s*$')


def parse_date_utc(text):
    """Epoch seconds from `date --utc` output in the C locale ("Sat Dec 12 12:13:19 UTC 2026"),
    else None.  Parsed by hand: strptime would follow the locale of the exporter."""
    match = _DATE_UTC_RE.match(text or '')
    if not match:
        return None
    month = _MONTHS.get(match.group(1).lower())
    if month is None:
        return None
    year, day = int(match.group(6)), int(match.group(2))
    hour, minute, second = int(match.group(3)), int(match.group(4)), int(match.group(5))
    if not (1 <= day <= calendar.monthrange(year, month)[1] and hour < 24 and minute < 60 and second < 61):
        return None
    return calendar.timegm((year, month, day, hour, minute, second, 0, 0, 0))


def parse_server_conf(text):
    """KEY=value lines of a CVMFS server.conf as a dict.  Not run as shell: quotes around the
    value are removed, comments and anything that is not a plain assignment are ignored."""
    conf = {}
    for line in (text or '').splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[len('export '):].strip()
        key, sep, value = line.partition('=')
        key = key.strip()
        if not sep or not re.match(r'^[A-Za-z_][A-Za-z0-9_]*$', key):
            continue
        value = value.strip()
        if value[:1] in ('"', "'"):
            end = value.find(value[0], 1)
            value = value[1:end] if end > 0 else value[1:]
        else:
            value = value.split(' #', 1)[0].strip()
        conf[key] = value
    return conf


def _default_read_file(path):
    with open(path, 'rb') as fp:
        return fp.read(1 << 20)


def _default_fetch(url, timeout):
    import urllib.request
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return resp.read(1 << 20)


def read_gc_config(repository, server_conf=None, read_file=None, fetch=None, timeout=GC_STATUS_TIMEOUT):
    """What the repository's configuration says about automatic garbage collection, best effort.

    Reads server_conf (default /etc/cvmfs/repositories.d/<repository>/server.conf) and
    .cvmfs_status.json, where CVMFS records the end of the last successful collection (last_gc).
    Like cvmfs_server, that file is read from the local upstream storage when there is one, else
    from $CVMFS_STRATUM0 over HTTP (the other is tried when the first fails).  read_file(path) and
    fetch(url, timeout) return bytes; tests replace them.  Never raises: what could not be read is
    left out and `errors` says why.
    """
    read_file = read_file or _default_read_file
    fetch = fetch or _default_fetch
    out = {'errors': []}
    try:
        path = server_conf or '/etc/cvmfs/repositories.d/%s/server.conf' % repository
        try:
            conf = parse_server_conf(read_file(path).decode('utf-8', 'replace'))
        except Exception as exc:
            out['errors'].append('server.conf: %s' % sanitize_error(exc, 120))
            return out
        auto = conf.get('CVMFS_AUTO_GC')
        out['enabled'] = auto == 'true' if auto is not None else False
        lapse = conf.get('CVMFS_AUTO_GC_LAPSE') or None
        out['lapse_default'] = lapse is None
        out['lapse'] = lapse or DEFAULT_AUTO_GC_LAPSE
        if conf.get('CVMFS_AUTO_GC_TIMESPAN'):
            out['timespan'] = conf['CVMFS_AUTO_GC_TIMESPAN']

        sources = []
        upstream = conf.get('CVMFS_UPSTREAM_STORAGE') or ''
        if upstream.startswith('local,'):
            parts = upstream.split(',')
            if len(parts) >= 3 and parts[2]:
                sources.append(('file', os.path.join(parts[2], '.cvmfs_status.json')))
        if conf.get('CVMFS_STRATUM0', '').startswith(('http://', 'https://')):
            sources.append(('url', conf['CVMFS_STRATUM0'].rstrip('/') + '/.cvmfs_status.json'))
        for kind, where in sources:
            try:
                raw = read_file(where) if kind == 'file' else fetch(where, timeout)
                status = json.loads(raw.decode('utf-8', 'replace'))
                last = status.get('last_gc') if isinstance(status, dict) else None
            except Exception as exc:
                out['errors'].append('.cvmfs_status.json (%s): %s' % (kind, sanitize_error(exc, 120)))
                continue
            out['status_read'] = True
            if isinstance(last, str) and last.strip():
                parsed = parse_date_utc(last)
                if parsed is not None:
                    out['last_gc'] = parsed
                else:
                    out['last_gc_raw'] = last.strip()[:64]
            break
        if not sources:
            out['errors'].append('.cvmfs_status.json: no local upstream or CVMFS_STRATUM0 in server.conf')
    except Exception as exc:     # never let this break the export
        out['errors'].append(sanitize_error(exc, 120))
    return out


def _stuck_or_slow(current, row, now):
    """A publish past its threshold: possibly stuck only when nothing has moved for
    STUCK_QUIET_SECONDS, else slow (current.slow, with what moved).  Without any movement signal
    (older data) the time rule stands."""
    moved_at, kind = _last_movement(row)
    if moved_at is None:
        return
    quiet = max(0.0, now - moved_at)
    if quiet < STUCK_QUIET_SECONDS:
        current['possibly_stuck'] = False
        current['slow'] = {'reason': kind, 'last_movement_at': _iso(moved_at)}
    else:
        current['quiet_s'] = _round(quiet, 0)


def _gc_threshold(last_seconds):
    """The "possibly stuck" limit for a running garbage collection (see GC_STUCK_FACTOR)."""
    if last_seconds:
        return max(STUCK_MIN_SECONDS, GC_STUCK_FACTOR * last_seconds)
    return GC_STUCK_NO_HISTORY_SECONDS


def _gc_summary(history, config, current_publish, now):
    """status.json `gc`: the configuration, the last collections and the one running, or None."""
    gc = {}
    if config:
        for key in ('enabled', 'lapse', 'lapse_default', 'timespan'):
            if key in config:
                gc[key] = config[key]
        if config.get('last_gc') is not None:
            gc['last_finished_at'] = _iso(config['last_gc'])
        elif config.get('last_gc_raw'):
            gc['last_finished_raw'] = config['last_gc_raw']
        lapse = lapse_seconds(config.get('lapse'))
        if lapse:
            gc['lapse_s'] = lapse
        if config.get('enabled') and lapse and config.get('last_gc') is not None:
            # Due on the first publish once last_gc is older than the lapse.
            gc['next_due_at'] = _iso(config['last_gc'] + lapse)
        elif config.get('enabled') and config.get('status_read') and 'last_gc' not in config \
                and 'last_gc_raw' not in config:
            gc['never_run'] = True   # no last_gc at all: due on the next publish
    if history:
        last = history[0]
        gc['last_duration_s'] = _round(last['seconds'], 0)
        gc['last_completed_at'] = _iso(last['finished_at'])
        gc['last_phases'] = [{'name': name, 'seconds': _round(sec)} for name, sec in last['phases']]
        gc['recent'] = [{'finished_at': _iso(g['finished_at']), 'duration_s': _round(g['seconds'], 0)}
                        for g in history]
    running = bool(current_publish and is_gc_stage(current_publish.get('stage')))
    if running:
        gc['running'] = True
        gc['started_at'] = current_publish.get('gc_started_at') or current_publish.get('stage_started_at')
        gc['stage'] = current_publish['stage']
        gc['threshold_s'] = _round(_gc_threshold(history[0]['seconds'] if history else None), 0)
    elif gc:
        gc['running'] = False
    return gc or None


def _previous_completed_run(conn, before_run_id):
    return conn.execute(
        "SELECT * FROM runs WHERE state = 'completed' AND dry_run = 0 AND run_id < ? "
        "ORDER BY run_id DESC LIMIT 1", (before_run_id,)).fetchone()


def _image_row(row, detail=False):
    out = {
        'image': row['image'],
        'outcome': row['outcome'],
        'started_at': _iso(row['started_at']),
        'finished_at': _iso(row['finished_at']),
        'duration_s': _round(row['finished_at'] - row['started_at'])
        if row['finished_at'] is not None else None,
        'attempts': row['attempts'],
    }
    if row['error']:
        out['error'] = row['error']
    if detail:
        for column in ('manifest_s', 'build_s', 'move_s', 'publish_s'):
            if row[column] is not None:
                out[column] = _round(row[column])
        if row['compressed_bytes']:
            out['compressed_bytes'] = row['compressed_bytes']
    return out


def _failing(conn, now, latest_completed_id, current_run_id, limit):
    """Images whose most recent result is a failure, with streak length.

    Only images that failed in the latest completed run (or the current one)
    count, so entries removed from the list drop off.
    """
    min_run = latest_completed_id or current_run_id or 0
    candidates = [r[0] for r in conn.execute(
        "SELECT DISTINCT image FROM image_runs WHERE outcome IN ('failed', 'expand_failed') "
        "AND run_id >= ?", (min_run,))]
    failing = []
    for image in candidates:
        last = conn.execute(
            "SELECT outcome, finished_at, error FROM image_runs "
            "WHERE image = ? AND finished_at IS NOT NULL AND outcome != 'aborted' "
            "ORDER BY finished_at DESC, id DESC LIMIT 1", (image,)).fetchone()
        if last is None or last['outcome'] not in FAIL_OUTCOMES:
            continue
        last_ok = conn.execute(
            "SELECT MAX(finished_at) FROM image_runs WHERE image = ? AND outcome IN (%s)"
            % ','.join('?' * len(SUCCESS_OUTCOMES)), (image,) + SUCCESS_OUTCOMES).fetchone()[0]
        streak, since = conn.execute(
            "SELECT COUNT(*), MIN(finished_at) FROM image_runs WHERE image = ? "
            "AND outcome IN ('failed', 'expand_failed') AND finished_at > ?",
            (image, last_ok or 0)).fetchone()
        failing.append({
            'image': image,
            'outcome': last['outcome'],
            'consecutive_failures': streak,
            'failing_since': _iso(since),
            'last_success_at': _iso(last_ok),
            'last_failed_at': _iso(last['finished_at']),
            'last_error': last['error'],
        })
    # Order: images whose failure is new in the latest completed run first (newest first), whatever
    # their last_success_at (a newly listed image that fails its first check has none); then recent
    # failures with a past success, newest first; then images that never succeeded.  Applied before
    # the limit so that a long tail of old failures cannot push the actionable ones out.
    new_images = set()
    if latest_completed_id:
        run_row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (latest_completed_id,)).fetchone()
        if run_row is not None:
            new_images = _new_failure_images(conn, [run_row]).get(latest_completed_id, set())

    def newest_first(items):
        return sorted(items, key=lambda f: (f['failing_since'] or '', f['image']), reverse=True)
    fresh = newest_first(f for f in failing if f['image'] in new_images)
    rest = [f for f in failing if f['image'] not in new_images]
    recent = newest_first(f for f in rest if f['last_success_at'])
    never = newest_first(f for f in rest if not f['last_success_at'])
    ordered = fresh + recent + never
    return ordered[:limit], len(ordered)


def _window_stats(conn, now, seconds):
    since = now - seconds
    runs = conn.execute(
        "SELECT started_at, finished_at, n_checked, n_failed FROM runs "
        "WHERE state = 'completed' AND dry_run = 0 AND finished_at >= ?", (since,)).fetchall()
    durations = [r['finished_at'] - r['started_at'] for r in runs]
    other_runs = conn.execute(
        "SELECT COUNT(*) FROM runs WHERE state IN ('aborted', 'error') AND finished_at >= ?",
        (since,)).fetchone()[0]
    builds = conn.execute(
        "SELECT build_s, publish_s, started_at, finished_at, compressed_bytes FROM image_runs "
        "WHERE outcome = 'built' AND finished_at >= ?", (since,)).fetchall()
    relinked = conn.execute(
        "SELECT publish_s FROM image_runs WHERE outcome = 'relinked' AND finished_at >= ?",
        (since,)).fetchall()
    failing_images = conn.execute(
        "SELECT COUNT(DISTINCT image) FROM image_runs "
        "WHERE outcome IN ('failed', 'expand_failed') AND finished_at >= ?", (since,)).fetchone()[0]
    build_s = [b['build_s'] for b in builds]
    publish_s = [b['publish_s'] for b in builds] + [r['publish_s'] for r in relinked]
    return {
        'runs': len(runs),
        'runs_interrupted': other_runs,
        'run_duration_s': {'p50': _round(_percentile(durations, 50), 0),
                           'max': _round(max(durations), 0) if durations else None},
        'checks': sum(r['n_checked'] or 0 for r in runs),
        'built': len(builds),
        'relinked': len(relinked),
        'build_s': {'p50': _round(_percentile(build_s, 50), 0),
                    'p90': _round(_percentile(build_s, 90), 0),
                    'max': _round(max(build_s), 0) if build_s else None},
        'publish_s': {'p50': _round(_percentile(publish_s, 50), 0),
                      'p90': _round(_percentile(publish_s, 90), 0)},
        'built_bytes': sum(b['compressed_bytes'] or 0 for b in builds),
        'failed_checks': sum(r['n_failed'] or 0 for r in runs),
        'failing_images': failing_images,
    }


def _daily(conn, now, days=30):
    """Per-UTC-day series for the dashboard charts."""
    start_day = int(now // DAY) - (days - 1)
    since = start_day * DAY
    series = {}
    for d in range(start_day, start_day + days):
        key = time.strftime('%Y-%m-%d', time.gmtime(d * DAY))
        series[key] = {'date': key, 'built': 0, 'relinked': 0, 'runs': 0,
                       'run_p50_s': None, '_durations': []}
    for row in conn.execute(
            "SELECT date(finished_at, 'unixepoch') AS day, outcome, COUNT(*) AS n FROM image_runs "
            "WHERE outcome IN ('built', 'relinked') AND finished_at >= ? GROUP BY day, outcome",
            (since,)):
        if row['day'] in series:
            series[row['day']][row['outcome']] = row['n']
    for row in conn.execute(
            "SELECT date(finished_at, 'unixepoch') AS day, finished_at - started_at AS dur "
            "FROM runs WHERE state = 'completed' AND dry_run = 0 AND finished_at >= ?", (since,)):
        if row['day'] in series:
            series[row['day']]['runs'] += 1
            series[row['day']]['_durations'].append(row['dur'])
    out = []
    for key in sorted(series):
        day = series[key]
        day['run_p50_s'] = _round(_percentile(day.pop('_durations'), 50), 0)
        out.append(day)
    return out


def _new_failure_images(conn, run_rows):
    """{run_id: set of images that failed in the run but not in the previous completed run}.

    Only for completed or running real runs that have a previous completed run to compare with.
    """
    previous = {}
    for r in run_rows:
        if r['dry_run'] or r['state'] not in ('running', 'completed'):
            continue
        prev = _previous_completed_run(conn, r['run_id'])
        if prev is not None:
            previous[r['run_id']] = prev['run_id']
    if not previous:
        return {}
    wanted = sorted(set(previous) | set(previous.values()))
    failed = {run_id: set() for run_id in wanted}
    for run_id, image in conn.execute(
            "SELECT run_id, image FROM image_runs WHERE outcome IN ('failed', 'expand_failed') "
            "AND run_id IN (%s)" % ','.join('?' * len(wanted)), wanted):
        failed[run_id].add(image)
    return {run_id: failed[run_id] - failed[prev] for run_id, prev in previous.items()}


def _new_failures(conn, run_rows):
    """{run_id: number of images that failed in the run but not in the previous completed run}."""
    return {run_id: len(images) for run_id, images in _new_failure_images(conn, run_rows).items()}


def build_snapshot(conn, now=None, timer_interval=900, check_liveness=True,
                   repository='singularity.opensciencegrid.org',
                   recent_limit=25, next_limit=10, runs_limit=15, failing_limit=20, gc_config=None):
    """Build the status.json document (a dict) from a database connection.

    gc_config is what read_gc_config() found (optional): with it, `gc` also says when the last
    garbage collection finished and when the next one is due.
    """
    now = now if now is not None else time.time()
    snap = {
        'schema': SNAPSHOT_SCHEMA,
        'generated_at': _iso(now),
        'repository': repository,
        'timer_interval_s': timer_interval,
        'sync': {'state': 'unknown'},
        'current': None,
        'next': [],
        'recent': [],
        'recent_changes': [],
        'failing': [],
        'failing_total': 0,
        'runs': [],
        'stats': {},
    }
    try:
        history = gc_history(conn)
    except sqlite3.Error:
        history = []
    run = conn.execute("SELECT * FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()
    if run is None:
        gc = _gc_summary(history, gc_config, None, now)
        if gc:
            snap['gc'] = gc
        return snap

    run_id = run['run_id']
    latest_completed = conn.execute(
        "SELECT * FROM runs WHERE state = 'completed' AND dry_run = 0 "
        "ORDER BY run_id DESC LIMIT 1").fetchone()

    # -- overall state -------------------------------------------------------
    running = run['state'] == 'running'
    interrupted = None
    if running and check_liveness and _process_alive(run) is False:
        running = False
        interrupted = 'process is no longer running'

    sync = {
        'run_id': run_id,
        'run_started_at': _iso(run['started_at']),
        'dry_run': bool(run['dry_run']),
    }
    if run['source'] and run['source'].startswith('https://'):
        sync['source'] = run['source']

    if running:
        sync['state'] = 'cleanup' if run['phase'] == 'cleanup' else 'running'
        counts = _run_counts(conn, run_id)
        position = conn.execute(
            "SELECT MAX(idx) FROM run_entries WHERE run_id = ? AND started_at IS NOT NULL",
            (run_id,)).fetchone()[0]
        sync['progress'] = dict(counts, entry=(position + 1) if position is not None else 0,
                                entries_total=run['entries_total'])
    else:
        sync['state'] = 'aborted' if interrupted else 'idle'
        if interrupted:
            sync['interrupted_reason'] = interrupted
        last = run
        finished = last['finished_at'] if last['finished_at'] is not None else None
        sync['last_run'] = {
            'run_id': last['run_id'],
            'state': 'aborted' if interrupted else last['state'],
            'started_at': _iso(last['started_at']),
            'finished_at': _iso(finished),
            'duration_s': _round(finished - last['started_at'], 0) if finished else None,
        }
        if not interrupted:
            base = max(last['started_at'] + timer_interval, finished or last['started_at'])
            sync['next_run_at'] = _iso(base)
            sync['next_run_estimated'] = True
    if latest_completed is not None:
        sync['last_completed_run_finished_at'] = _iso(latest_completed['finished_at'])
    snap['sync'] = sync

    # -- current image, next, ETA --------------------------------------------
    if running:
        prev_run = _previous_completed_run(conn, run_id)
        entries = conn.execute(
            "SELECT idx, entry, n_tags, tags, started_at, finished_at FROM run_entries "
            "WHERE run_id = ? ORDER BY idx", (run_id,)).fetchall()
        position = sync['progress']['entry'] - 1
        current_entry = entries[position] if 0 <= position < len(entries) else None

        current = {}
        if run['phase'] == 'cleanup':
            current = {'activity': 'cleanup', 'started_at': _iso(run['cleanup_started_at'])}
            publish = _publish_info(conn, run, run['cleanup_started_at'], run_id=run_id, now=now)
            if publish:
                current['publish'] = publish
        elif current_entry is not None:
            current = {
                'activity': 'images',
                'entry': current_entry['entry'],
                'entry_index': position + 1,
                'entry_started_at': _iso(current_entry['started_at']),
            }
            img = conn.execute(
                "SELECT * FROM image_runs WHERE run_id = ? AND finished_at IS NULL "
                "ORDER BY id DESC LIMIT 1", (run_id,)).fetchone()
            tags = json.loads(current_entry['tags']) if current_entry['tags'] else None
            if img is not None:
                current.update({
                    'image': img['image'],
                    'started_at': _iso(img['started_at']),
                    'phase': img['phase'],
                    'phase_started_at': _iso(img['phase_started_at']),
                    'attempt': img['attempts'] or 1,
                    'max_attempts': 3,
                })
                if img['compressed_bytes']:
                    current['compressed_bytes'] = img['compressed_bytes']
                # Optional (schema 2 recorder): which phases this attempt ran, and whether it is a
                # build, a relink or unchanged; absent when the recorder did not write them.
                phases_ran = _col(img, 'phases_ran')
                if phases_ran is not None:
                    current['phases_ran'] = [p for p in phases_ran.split(',') if p]
                    path = _image_path(_col(img, 'outcome_hint'), current['phases_ran'])
                    if path:
                        current['path'] = path
                items_total = _col(img, 'items_total')
                if items_total:
                    current['items_total'] = items_total
                if img['phase'] == 'publish':
                    publish = _publish_info(conn, img, img['phase_started_at'], image_run_id=img['id'],
                                            items_total=items_total, now=now)
                    if publish:
                        current['publish'] = publish
                if tags:
                    tag = img['image'].rsplit(':', 1)[-1]
                    if tag in tags:
                        current['tag_index'] = tags.index(tag) + 1
                    current['tag_count'] = len(tags)
                previous = _previous_build(conn, img['image'], exclude_id=img['id'])
                if previous:
                    current['previous_build'] = previous
                publish = current.get('publish')
                gc_start = _parse_iso(publish.get('gc_started_at')) if publish else None
                if gc_start is not None:
                    # In garbage collection: the whole collection against the last one.
                    threshold = _gc_threshold(history[0]['seconds'] if history else None)
                    current['possibly_stuck'] = now - gc_start > threshold
                    current['stuck_threshold_s'] = _round(threshold, 0)
                    current['stuck_basis'] = 'gc'
                elif img['phase_started_at'] is not None:
                    elapsed = now - img['phase_started_at']
                    threshold = STUCK_MIN_SECONDS
                    if img['phase'] == 'build' and previous and previous['build_s']:
                        threshold = max(threshold, 3 * previous['build_s'])
                    current['possibly_stuck'] = elapsed > threshold
                    current['stuck_threshold_s'] = _round(threshold, 0)
                if current.get('possibly_stuck') and img['phase'] == 'publish':
                    _stuck_or_slow(current, img, now)

            # What is next: a few more of this wildcard's tags, then later entries.
            upcoming = []
            if tags and img is not None and current.get('tag_index'):
                repo = img['image'].rsplit(':', 1)[0]
                remaining = tags[current['tag_index']:]
                shown = remaining[:max(1, next_limit // 2)]
                for tag in shown:
                    upcoming.append({'image': '%s:%s' % (repo, tag), 'kind': 'tag',
                                     'entry': current_entry['entry']})
                if len(remaining) > len(shown):
                    upcoming.append({'kind': 'more_tags', 'count': len(remaining) - len(shown),
                                     'entry': current_entry['entry']})
            prev_tags = {}
            prev_durations = {}
            if prev_run is not None:
                for row in conn.execute(
                        "SELECT entry, n_tags, started_at, finished_at FROM run_entries "
                        "WHERE run_id = ?", (prev_run['run_id'],)):
                    prev_tags[row['entry']] = row['n_tags']
                    if row['started_at'] is not None and row['finished_at'] is not None:
                        prev_durations[row['entry']] = row['finished_at'] - row['started_at']
            for row in entries[position + 1:]:
                if len(upcoming) >= next_limit:
                    break
                item = {'entry': row['entry'],
                        'kind': 'wildcard' if '*' in row['entry'] else 'entry'}
                if item['kind'] == 'wildcard' and prev_tags.get(row['entry']) is not None:
                    item['last_tag_count'] = prev_tags[row['entry']]
                upcoming.append(item)
            snap['next'] = upcoming
            snap['next_remaining_entries'] = max(0, len(entries) - position - 1)

            # ETA: how long the same remaining work took in the previous run.
            if prev_run is not None and prev_durations:
                eta = sum(prev_durations.get(row['entry'], 0) for row in entries[position + 1:])
                if current_entry['started_at'] is not None:
                    eta += max(0.0, prev_durations.get(current_entry['entry'], 0)
                               - (now - current_entry['started_at']))
                if prev_run['cleanup_started_at'] and prev_run['finished_at']:
                    eta += prev_run['finished_at'] - prev_run['cleanup_started_at']
                sync['eta_s'] = _round(eta, 0)
                sync['eta_basis_run_id'] = prev_run['run_id']
        if run['phase'] == 'cleanup':
            prev_run = _previous_completed_run(conn, run_id)
            if prev_run is not None and prev_run['cleanup_started_at'] and run['cleanup_started_at']:
                prev_cleanup = prev_run['finished_at'] - prev_run['cleanup_started_at']
                sync['eta_s'] = _round(max(0.0, prev_cleanup - (now - run['cleanup_started_at'])), 0)
                sync['eta_basis_run_id'] = prev_run['run_id']
        snap['current'] = current or None
        if current.get('possibly_stuck'):
            sync['possibly_stuck'] = True
        elif current.get('slow'):
            sync['slow'] = True

    # -- idle: the next run processes the latest run's list in order ----------
    if not running:
        listed = conn.execute(
            "SELECT entry, n_tags FROM run_entries WHERE run_id = ? ORDER BY idx",
            (run_id,)).fetchall()
        if listed:
            upcoming = []
            for row in listed[:next_limit]:
                item = {'entry': row['entry'], 'kind': 'wildcard' if '*' in row['entry'] else 'entry'}
                if item['kind'] == 'wildcard' and row['n_tags'] is not None:
                    item['last_tag_count'] = row['n_tags']
                upcoming.append(item)
            snap['next'] = upcoming
            snap['next_remaining_entries'] = len(listed)
            snap['next_basis'] = 'last_run'

    # -- recent activity -----------------------------------------------------
    snap['recent'] = [_image_row(r) for r in conn.execute(
        "SELECT * FROM image_runs WHERE finished_at IS NOT NULL AND outcome NOT IN ('aborted', 'expanded') "
        "ORDER BY finished_at DESC, id DESC LIMIT ?", (recent_limit,))]
    snap['recent_changes'] = [_image_row(r, detail=True) for r in conn.execute(
        "SELECT * FROM image_runs WHERE outcome IN ('built', 'relinked') "
        "ORDER BY finished_at DESC, id DESC LIMIT ?", (recent_limit,))]
    snap['failing'], snap['failing_total'] = _failing(
        conn, now, latest_completed['run_id'] if latest_completed else None, run_id, failing_limit)

    run_rows = conn.execute("SELECT * FROM runs ORDER BY run_id DESC LIMIT ?", (runs_limit,)).fetchall()
    new_failures = _new_failures(conn, run_rows)
    expand_failed = {row[0]: row[1] for row in conn.execute(
        "SELECT run_id, COUNT(*) FROM image_runs WHERE outcome = 'expand_failed' AND run_id IN (%s) "
        "GROUP BY run_id" % ','.join('?' * len(run_rows)), [r['run_id'] for r in run_rows])} if run_rows else {}
    runs = []
    for r in run_rows:
        state = r['state']
        if state == 'running':
            counts = _run_counts(conn, r['run_id'])
            if r['run_id'] == run_id and not running:
                state = 'aborted'
        else:
            counts = {'checked': r['n_checked'], 'unchanged': r['n_unchanged'],
                      'built': r['n_built'], 'relinked': r['n_relinked'], 'failed': r['n_failed']}
        end = r['finished_at'] if r['finished_at'] is not None else (now if state == 'running' else None)
        item = {
            'run_id': r['run_id'],
            'state': state,
            'started_at': _iso(r['started_at']),
            'finished_at': _iso(r['finished_at']),
            'duration_s': _round(end - r['started_at'], 0) if end is not None else None,
            'exit_code': r['exit_code'],
            'dry_run': bool(r['dry_run']),
            'checked': counts.get('checked'),
            'unchanged': counts.get('unchanged'),
            'built': counts.get('built'),
            'relinked': counts.get('relinked'),
            'failed': counts.get('failed'),
        }
        # Optional: how many of the failed checks were tag-listing failures, and how many
        # images failed in this run that did not fail in the previous completed run.
        if expand_failed.get(r['run_id']):
            item['expand_failed'] = expand_failed[r['run_id']]
        if state in ('running', 'completed') and r['run_id'] in new_failures:
            item['new_failures'] = new_failures[r['run_id']]
        runs.append(item)
    snap['runs'] = runs

    # -- statistics ----------------------------------------------------------
    stats = {'windows': {
        '24h': _window_stats(conn, now, DAY),
        '7d': _window_stats(conn, now, 7 * DAY),
        '30d': _window_stats(conn, now, 30 * DAY),
    }}
    stats['slowest_builds_7d'] = [
        {'image': r['image'], 'build_s': _round(r['build_s'], 0), 'finished_at': _iso(r['finished_at']),
         'compressed_bytes': r['compressed_bytes']}
        for r in conn.execute(
            "SELECT image, build_s, finished_at, compressed_bytes FROM image_runs "
            "WHERE outcome = 'built' AND finished_at >= ? AND build_s IS NOT NULL "
            "ORDER BY build_s DESC LIMIT 5", (now - 7 * DAY,))]
    stats['slowest_publishes_7d'] = _slowest_publishes(conn, now)
    stats['most_rebuilt_30d'] = [
        {'image': r['image'], 'builds': r['n']}
        for r in conn.execute(
            "SELECT image, COUNT(*) AS n FROM image_runs WHERE outcome = 'built' "
            "AND finished_at >= ? GROUP BY image HAVING n > 1 ORDER BY n DESC, image LIMIT 5",
            (now - 30 * DAY,))]
    new_entries = []
    new_rows = conn.execute(
        "SELECT entry, first_seen_at, first_published_at FROM entry_first_seen "
        "WHERE baseline = 0 ORDER BY first_seen_at DESC LIMIT 10").fetchall()
    # Position of each entry in the latest run's list (1-based), so the page can say where a
    # pending entry is in the queue.
    positions = {}
    if new_rows:
        positions = {row[0]: row[1] + 1 for row in conn.execute(
            "SELECT entry, idx FROM run_entries WHERE run_id = ? AND entry IN (%s)"
            % ','.join('?' * len(new_rows)), [run_id] + [r['entry'] for r in new_rows])}
    for r in new_rows:
        item = {
            'entry': r['entry'],
            'first_seen_at': _iso(r['first_seen_at']),
            'first_published_at': _iso(r['first_published_at']),
            'time_to_publish_s': _round(r['first_published_at'] - r['first_seen_at'], 0)
            if r['first_published_at'] is not None else None,
        }
        if r['entry'] in positions:
            item['position'] = positions[r['entry']]
        new_entries.append(item)
    stats['new_entries'] = new_entries
    stats['daily'] = _daily(conn, now)
    publish_stages = _publish_stage_stats(conn, now)
    if publish_stages:
        stats['publish_stages_7d'] = publish_stages
    snap['stats'] = stats
    gc = _gc_summary(history, gc_config, (snap['current'] or {}).get('publish') if running else None, now)
    if gc:
        snap['gc'] = gc
    return snap


# ---------------------------------------------------------------------------
# Reading: the entries.json lookup file
# ---------------------------------------------------------------------------

def cvmfs_path(image, repository):
    """Where an image is published: /cvmfs/<repository>/<namespace>/<repo>:<tag>.

    The same rule as cvmfsPath() in status/index.html: drop the registry, keep the rest.
    """
    return '/cvmfs/%s/%s' % (repository, '/'.join(image.split('/')[1:]))


def _chunks(items, size=400):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _failure_starts(conn, images):
    """{image: first failure time of its current streak} for images whose latest result is a failure."""
    out = {}
    for chunk in _chunks(images):
        marks = ','.join('?' * len(chunk))
        rows = conn.execute(
            "SELECT f.image, MIN(f.finished_at) FROM image_runs f "
            "LEFT JOIN (SELECT image, MAX(finished_at) AS ok FROM image_runs "
            "           WHERE outcome IN (%s) AND image IN (%s) GROUP BY image) s ON s.image = f.image "
            "WHERE f.image IN (%s) AND f.outcome IN ('failed', 'expand_failed') "
            "AND f.finished_at > COALESCE(s.ok, 0) GROUP BY f.image"
            % (','.join('?' * len(SUCCESS_OUTCOMES)), marks, marks),
            SUCCESS_OUTCOMES + tuple(chunk) + tuple(chunk))
        out.update({image: since for image, since in rows})
    return out


def build_entries(conn, now=None, repository='singularity.opensciencegrid.org'):
    """Build the entries.json document (a dict): every entry of the latest run's list with the
    images known for it, so that a page can answer "is my image on CVMFS?".

    Field names are short because there are about 1,800 images.  Entry record: e entry text,
    n position in the list (1-based), w wildcard flag, t images.  Image record: i image name,
    p CVMFS path, o outcome of the latest check, c when it was checked, u when it was last
    built or linked (published), f when it started failing and x its last error (both only
    while its latest result is a failure).  Absent keys mean "not known" (never checked, never
    published since records began, not failing).

    Two aggregate queries over image_runs, then one for the failing images; no per-image loops.
    """
    now = now if now is not None else time.time()
    doc = {'schema': ENTRIES_SCHEMA, 'generated_at': _iso(now), 'entries': []}
    run = conn.execute("SELECT run_id FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()
    if run is None:
        return doc
    listed = [row[0] for row in conn.execute(
        "SELECT entry FROM run_entries WHERE run_id = ? ORDER BY idx", (run['run_id'],))]

    records = []
    exact = {}      # normalised entry -> record (plain entries and the glob itself)
    wild = {}       # repository part -> [(tag pattern, record)]
    for position, entry in enumerate(listed, 1):
        record = {'e': entry, 'n': position, 'w': '*' in entry, 't': []}
        records.append(record)
        normal = normalize_image(entry)
        exact.setdefault(normal, record)
        if record['w']:
            repo, _, pattern = normal.rpartition(':')
            wild.setdefault(repo, []).append((pattern, record))

    def owner(image):
        record = exact.get(image)
        if record is not None:
            return record
        repo, _, tag = image.rpartition(':')
        for pattern, candidate in wild.get(repo, ()):
            if fnmatch.fnmatchcase(tag, pattern):
                return candidate
        return None

    latest = conn.execute(
        "SELECT r.image, r.outcome, r.finished_at, r.error FROM image_runs r JOIN "
        "(SELECT MAX(id) AS id FROM image_runs WHERE finished_at IS NOT NULL AND outcome != 'aborted' "
        " GROUP BY image) m ON r.id = m.id").fetchall()
    published = dict(conn.execute(
        "SELECT image, MAX(finished_at) FROM image_runs WHERE outcome IN ('built', 'relinked') "
        "GROUP BY image").fetchall())
    failing = [row['image'] for row in latest if row['outcome'] in FAIL_OUTCOMES]
    since = _failure_starts(conn, failing) if failing else {}

    seen = set()
    for row in latest:
        image, outcome = row['image'], row['outcome']
        if outcome == 'expanded':
            continue  # only a marker that ended a tag-listing failure streak
        record = owner(image)
        if record is None:
            continue  # no longer in the list
        item = {'i': image}
        if not image.endswith(':*') and '*' not in image.rpartition(':')[2]:
            item['p'] = cvmfs_path(image, repository)
        item['o'] = outcome
        item['c'] = _iso(row['finished_at'])
        if published.get(image) is not None:
            item['u'] = _iso(published[image])
        if outcome in FAIL_OUTCOMES:
            if since.get(image) is not None:
                item['f'] = _iso(since[image])
            if row['error']:
                item['x'] = row['error']
        record['t'].append(item)
        seen.add(image)
    # A plain entry that has never been checked still names its one image.
    for record in records:
        if not record['w']:
            image = normalize_image(record['e'])
            if image not in seen:
                record['t'].append({'i': image, 'p': cvmfs_path(image, repository)})
        record['t'].sort(key=lambda item: item['i'])
    doc['entries'] = records
    return doc
