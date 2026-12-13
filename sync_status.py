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

import contextlib
import fnmatch
import functools
import hashlib
import json
import os
import re
import socket
import sqlite3
import sys
import time
from urllib.parse import quote

SCHEMA_VERSION = 1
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
# After this many internal errors the recorder turns itself off for the run.
MAX_RECORDER_ERRORS = 20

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

CREATE TABLE IF NOT EXISTS entry_first_seen (
  entry              TEXT PRIMARY KEY,
  first_seen_at      REAL,
  first_run_id       INTEGER,
  baseline           INTEGER NOT NULL DEFAULT 0,  -- present when tracking began
  first_published_at REAL
);
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def connect(path, readonly=False, timeout=2.0):
    """Open the status database.

    Read-only connections use SQLite's ``mode=ro`` so readers cannot modify
    anything.  Read-write connections create the schema if needed.
    """
    if readonly:
        uri = 'file:%s?mode=ro' % quote(os.path.abspath(path))
        conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    else:
        conn = sqlite3.connect(path, timeout=timeout)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA synchronous=NORMAL')
        conn.executescript(SCHEMA)
        conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                     (str(SCHEMA_VERSION),))
        conn.commit()
    conn.row_factory = sqlite3.Row
    return conn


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
        now = self._clock()
        self._entries = list(entries)
        self._dry_run = bool(dry_run)

        # Any run still marked running was killed; close it out.
        stale = [row[0] for row in conn.execute("SELECT run_id FROM runs WHERE state = 'running'")]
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
        self._commit()

    @_best_effort
    def attempt(self, number):
        if not self._active() or self._image_id is None:
            return
        self._close_phase(self._clock())
        self._outcome_hint = None
        self._conn.execute("UPDATE image_runs SET attempts = ? WHERE id = ?",
                           (number, self._image_id))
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
        self._conn.execute(
            "UPDATE image_runs SET phase = ?, phase_started_at = ? WHERE id = ?",
            (name, now, self._image_id))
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
    def info(self, image_hash=None, compressed_bytes=None):
        if not self._active() or self._image_id is None:
            return
        self._conn.execute(
            "UPDATE image_runs SET image_hash = COALESCE(?, image_hash), "
            "compressed_bytes = COALESCE(?, compressed_bytes) WHERE id = ?",
            (image_hash, compressed_bytes, self._image_id))
        self._commit()

    def note(self, outcome):
        """Hint how the current attempt changed CVMFS: unchanged/relinked/built."""
        self._outcome_hint = outcome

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
                   recent_limit=25, next_limit=10, runs_limit=15, failing_limit=20):
    """Build the status.json document (a dict) from a database connection."""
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
    run = conn.execute("SELECT * FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()
    if run is None:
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
                if tags:
                    tag = img['image'].rsplit(':', 1)[-1]
                    if tag in tags:
                        current['tag_index'] = tags.index(tag) + 1
                    current['tag_count'] = len(tags)
                previous = _previous_build(conn, img['image'], exclude_id=img['id'])
                if previous:
                    current['previous_build'] = previous
                if img['phase_started_at'] is not None:
                    elapsed = now - img['phase_started_at']
                    threshold = STUCK_MIN_SECONDS
                    if img['phase'] == 'build' and previous and previous['build_s']:
                        threshold = max(threshold, 3 * previous['build_s'])
                    current['possibly_stuck'] = elapsed > threshold
                    current['stuck_threshold_s'] = _round(threshold, 0)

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
    snap['stats'] = stats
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
