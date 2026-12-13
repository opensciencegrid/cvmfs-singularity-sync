# Design: read-only status interface for cvmfs-singularity-sync

Status: proposal, not implemented.

## 1. Goals

Give operators and image maintainers a read-only view of what the sync is doing:

| Question | Answered by |
|---|---|
| What image is it working on right now? | `current` block: image, source list entry, phase (manifest / build / move / publish), attempt |
| How long has the current image been running? | `current.started_at` and `current.phase_started_at`, with elapsed time computed live in the viewer |
| What is next? | `next` list: remaining tags of the current wildcard, then the following list entries |
| What were the last several images? | `recent` (every tag checked) and `recent_changes` (only built, re-linked or failed) |
| How long did previous images take? | Per-image duration, broken down by phase, plus "last build of this image took X" |
| Summary statistics | Per-run counts, rolling 24 h / 7 d / 30 d stats, slowest builds, images that keep failing, time to publish for new entries |

### Constraints

1. The sync runs on an internal node. **No inbound network service is required** on that node.
2. Status reporting must never slow down or break the sync. It is best effort.
3. Read-only by construction: no viewer can change anything.
4. Small footprint: Python stdlib (`sqlite3`, `json`) plus what the repo already uses. No web framework.

### Non-goals

- Controlling the sync (pause, skip, retry) from the interface.
- Streaming `singularity build` output.

## 2. Key design decisions

1. **Separate recording from presenting.** The sync writes structured events to a local SQLite database. Every viewer reads from that database or from snapshots of it. The sync never talks to the network for status purposes.
2. **One snapshot contract, several transports.** A small exporter turns the database into `status.json`. The same file feeds the on-node CLI, a static web dashboard, and optional metrics. Choosing where to publish it is a deployment decision, not a code change.
3. **Push, don't serve.** The exporter pushes `status.json` outbound (HTTPS or SSH) to a host that already serves static files. The internal node opens no ports. A side benefit: if the sync node goes down, the last known state stays visible and is marked stale, which is exactly when you want visibility.

## 3. Architecture

```mermaid
flowchart LR
  subgraph node["Internal sync node (no inbound ports)"]
    sync["cvmfs-singularity-sync<br/>systemd timer, 15 min"] -- "best-effort writes" --> db[("status.sqlite<br/>WAL mode")]
    db -- "read-only" --> cli["cvmfs-sync-status CLI<br/>for SSH users"]
    db -- "read-only" --> exp["status exporter<br/>systemd timer, 60 s"]
    exp --> snap["status.json"]
    exp -. optional .-> prom["node_exporter<br/>textfile metrics"]
  end
  snap -- "outbound push only" --> host[("Static host<br/>S3 bucket or web server")]
  host --> dash["Static dashboard<br/>index.html + JS"]
  dash --> viewers(("Anyone, read-only"))
  prom -. optional .-> graf["Prometheus / Grafana<br/>alerts"]
```

Components:

| Component | Runs where | Writes | Reads | New code |
|---|---|---|---|---|
| Recorder (`sync_status.py`, imported by the sync) | Inside the sync process | `status.sqlite` | nothing | ~200 lines |
| CLI (`cvmfs-sync-status`) | Sync node, by SSH users | nothing | `status.sqlite` (`mode=ro`) | ~200 lines |
| Exporter (`cvmfs-sync-status export`) | Sync node, own systemd timer | `status.json`, optional `.prom` | `status.sqlite` (`mode=ro`) | ~250 lines |
| Dashboard (`status/index.html`) | Viewer's browser | nothing | `status.json` | one static file, vanilla JS |

The sync and the exporter only meet through SQLite. That keeps push credentials out of the sync process, lets the exporter keep reporting when the sync is wedged or dead, and means a slow or failing push can never delay a build.

## 4. Recording (inside the sync)

### 4.1 Recorder API

A new module `sync_status.py` exposes a recorder held in a module global, the same pattern the script already uses for `DOCKER_CREDS` and `_in_txn`, so function signatures don't change.

```python
class StatusRecorder:
    def start_run(self, source, entries, dry_run): ...   # entries = ordered, comment-stripped list
    def entry(self, idx, entry): ...                     # a list entry is starting
    def expanded(self, idx, tags): ...                   # wildcard expanded to these tags
    def expand_failed(self, idx, error): ...
    def image_start(self, image, idx): ...
    def attempt(self, n): ...                            # retry counter
    def phase(self, name, **info): ...                   # manifest | build | move | publish
    def phase_done(self, name, seconds, rc=None): ...
    def image_end(self, outcome, error=None): ...        # see 4.3
    def run_phase(self, name): ...                       # images | cleanup
    def finish_run(self, exit_code): ...

class NullRecorder:  # same methods, all no-ops
```

Rules for the recorder:

- **Opt-in.** Enabled only when `--status-db PATH` is passed. The GitHub Actions dry run and manual runs are unaffected.
- **Never raises.** Every method catches all exceptions, logs the first one per run, and carries on. After repeated failures it disables itself for the rest of the run.
- **Never blocks for long.** SQLite `busy_timeout` of about 2 s, `journal_mode=WAL` (readers never block the writer), `synchronous=NORMAL`. Each image costs a handful of single-row writes.
- **Times.** Wall-clock UTC epoch for start times; `time.monotonic()` for durations, as `e3e7a0a` already does.

### 4.2 Hook points in `cvmfs-singularity-sync`

| Location | Hook |
|---|---|
| `main()` after the list is loaded (around line 165) | `start_run(source, entries, dry_run)`. Wrap the rest of `main()` in `try/finally` so `finish_run()` runs on normal return, on exceptions, and on the `sys.exit(1)` in the move failure path (line 515). |
| Top of the list loop (line 166) | `entry(idx, entry)` |
| Wildcard expansion (lines 173 to 192) | `expanded(idx, tags)` on success, `expand_failed(idx, error)` in the `except` branch |
| Per-tag loop and retries (lines 195 to 225) | `image_start(image, idx)` before the retry loop, `attempt(i + 1)` per try, `image_end(...)` after it |
| `publish_image()`: `get_manifest` (line 402) | `phase('manifest')`. Also record compressed size (sum of `layers[].size` in a schema 2 manifest), which is free since the manifest is already fetched and is useful for build time estimates. |
| `publish_image()`: staged branch (lines 431 to 439) | Decide `unchanged` versus `relinked`. Needs `make_final_symlink()` (line 295) to return whether it changed the link, instead of only printing "Image is already latest revision." |
| `publish_image()`: `singularity build` (lines 477 to 489) | `phase('build')` / `phase_done('build', seconds, rc)`, reusing the existing timing |
| `publish_image()`: move from `--build-dir` (lines 506 to 515) | `phase('move')` / `phase_done(...)` |
| `publish_txn()` (lines 284 to 291) | `phase('publish')` / `phase_done('publish', seconds, rc)` |
| Cleanup (lines 231 to 236) | `run_phase('cleanup')`. Optionally have `cleanup.py` return counts of removed links and images. |

Existing `print()` output stays as is, so journald logs keep working.

### 4.3 Outcome taxonomy

| Outcome | Meaning |
|---|---|
| `unchanged` | Manifest hash already staged and the tag symlink already correct. No transaction. This is most checks. |
| `relinked` | Content already staged (for example under another tag) but the symlink changed. Published. |
| `built` | New sandbox built and published. |
| `failed` | All 3 attempts failed or a non-zero return code. |
| `expand_failed` | Wildcard tag listing failed; existing tags were kept. |
| `verified` | Dry run only. |

### 4.4 Database schema

Location: `/var/lib/cvmfs-singularity-sync/status.sqlite`, created through systemd `StateDirectory=cvmfs-singularity-sync`. It is kept separate from the `--sqlite-cache` manifest cache, which has a different lifecycle and stores pickled values.

```sql
CREATE TABLE runs (
  run_id        INTEGER PRIMARY KEY,
  started_at    REAL NOT NULL,
  finished_at   REAL,
  state         TEXT NOT NULL,   -- running | succeeded | failed | aborted
  exit_code     INTEGER,
  phase         TEXT,            -- images | cleanup
  host          TEXT,
  pid           INTEGER,
  boot_id       TEXT,            -- /proc/sys/kernel/random/boot_id, for liveness checks
  source        TEXT,            -- images URL or file path
  source_sha256 TEXT,            -- hash of the list as downloaded
  dry_run       INTEGER,
  entries_total INTEGER
);

CREATE TABLE run_entries (       -- the ordered queue, for "what is next"
  run_id   INTEGER,
  idx      INTEGER,
  entry    TEXT,                 -- as written in docker_images.txt
  n_tags   INTEGER,              -- filled in when expanded (1 for non-wildcards)
  tags     TEXT,                 -- JSON list of expanded tags (wildcards only)
  started_at REAL,
  finished_at REAL,
  PRIMARY KEY (run_id, idx)
);

CREATE TABLE image_runs (        -- one row per tag checked in a run
  id              INTEGER PRIMARY KEY,
  run_id          INTEGER NOT NULL,
  entry_idx       INTEGER,
  image           TEXT NOT NULL, -- registry/namespace/repo:tag
  started_at      REAL NOT NULL,
  finished_at     REAL,
  phase           TEXT,          -- current phase while running
  phase_started_at REAL,
  attempts        INTEGER,
  outcome         TEXT,
  manifest_s      REAL,
  build_s         REAL,
  move_s          REAL,
  publish_s       REAL,
  compressed_bytes INTEGER,
  image_hash      TEXT,
  error           TEXT           -- first line only, truncated, scrubbed
);
CREATE INDEX image_runs_image   ON image_runs(image, finished_at);
CREATE INDEX image_runs_outcome ON image_runs(outcome, finished_at);

CREATE TABLE entry_first_seen (  -- for "time to publish" of newly added entries
  entry           TEXT PRIMARY KEY,
  first_seen_at   REAL,
  first_published_at REAL
);
```

"Current image" needs no separate table: it is the row in `image_runs` with `finished_at IS NULL` for the running run.

### 4.5 Retention

Every run writes one row per expanded tag, and nearly all are `unchanged`. To keep the database small:

- Keep `unchanged` rows for 14 days (enough for "recent" and run-to-run ETA).
- Keep `built`, `relinked`, `failed`, `expand_failed` rows for a year.
- Keep `runs` forever (one row per run).
- Prune once a day from the exporter, not from the sync.

### 4.6 Crash and kill handling

- `start_run()` marks any older run still in state `running` as `aborted`.
- The exporter checks liveness: if the latest run is `running` but its `pid` is gone, or `boot_id` differs from the current boot, it reports `aborted (process gone)` instead of showing a phantom "current image" forever.
- A run killed by `systemctl stop` lands in the `finally` block where possible. `SIGKILL` and OOM are covered by the liveness check.

## 5. The snapshot: `status.json`

This is the only public contract. Every viewer consumes it, and only fields listed here are ever published.

```json
{
  "schema": 1,
  "generated_at": "2026-12-13T15:04:05Z",
  "sync": {
    "state": "running",
    "run_id": 1234,
    "run_started_at": "2026-12-13T14:10:22Z",
    "phase": "images",
    "progress": {
      "entry": 412, "entries_total": 588,
      "checked": 2211, "built": 3, "relinked": 1, "unchanged": 2201, "failed": 6
    },
    "eta_s": 1540,
    "next_run_at": null
  },
  "current": {
    "image": "registry.hub.docker.com/pytorch/pytorch:2.4.0-cuda12.1-cudnn9-devel",
    "entry": "pytorch/pytorch:*",
    "tag_index": 13, "tag_count": 37,
    "started_at": "2026-12-13T14:45:43Z",
    "phase": "build",
    "phase_started_at": "2026-12-13T14:45:51Z",
    "attempt": 1,
    "compressed_bytes": 9123456789,
    "previous_build_s": 1865,
    "possibly_stuck": false
  },
  "next": [
    {"image": "pytorch/pytorch:2.4.0-cuda12.4-cudnn9-runtime", "kind": "tag"},
    {"entry": "rocker/r-ver:latest", "kind": "entry"},
    {"entry": "gromacs/gromacs:*", "kind": "wildcard", "last_tag_count": 52}
  ],
  "recent": [
    {"image": "...", "outcome": "unchanged", "finished_at": "...", "duration_s": 1.2}
  ],
  "recent_changes": [
    {"image": "...", "outcome": "built", "finished_at": "...", "duration_s": 1912.4,
     "build_s": 1801.0, "publish_s": 96.3, "attempts": 1, "compressed_bytes": 8012345678}
  ],
  "runs": [
    {"run_id": 1233, "started_at": "...", "duration_s": 5321, "state": "succeeded",
     "checked": 3402, "built": 2, "relinked": 0, "failed": 7}
  ],
  "stats": {
    "windows": {
      "24h": {"runs": 9, "run_duration_s": {"p50": 5100, "max": 7800},
              "built": 14, "build_s": {"p50": 420, "p90": 1700, "max": 2950},
              "publish_s": {"p50": 60, "p90": 140},
              "failed_checks": 63, "failing_images": 7},
      "7d": {},
      "30d": {}
    },
    "slowest_builds_7d": [{"image": "...", "build_s": 2950}],
    "persistently_failing": [{"image": "...", "failed_runs": 12, "last_error": "manifest unknown"}],
    "most_rebuilt_30d": [{"image": "...", "builds": 22}],
    "new_entries": [{"entry": "...", "first_seen_at": "...", "first_published_at": "...", "time_to_publish_s": 2710}],
    "last_successful_run_finished_at": "2026-12-13T14:09:58Z"
  }
}
```

Field notes:

- **Elapsed times are not stored.** The snapshot carries start times; viewers compute "running for 18 m 22 s" against their own clock, so it ticks live between snapshot refreshes.
- **`state`** is one of `running`, `cleanup`, `idle`, `aborted`, or `stalled` (exporter cannot read the database or the run looks stuck).
- **`next`** comes from `run_entries`: the remaining tags of the current wildcard, then the following entries. Upcoming wildcards show the tag count from the previous run because they are expanded lazily.
- **`eta_s`**: sum of the previous completed run's durations for the entries still ahead. This works well because unchanged checks are very consistent between runs. Builds can't be predicted until their manifests are checked, so the ETA is labelled as "excluding new builds".
- **`previous_build_s`**: last successful build time of the same image, or failing that, the same repository. Gives a sense of whether a long build is normal.
- **`possibly_stuck`**: current phase has run longer than `max(3 x previous_build_s, 2 h)`.
- **`next_run_at`**: when idle, from the systemd timer (`systemctl list-timers`), or estimated as last start plus 15 minutes.
- **`recent`** is capped (for example 25 entries) and is mostly `unchanged`; `recent_changes` is the more useful list for humans.
- **Size** stays well under 100 KB. If history grows, split into `status.json` (every minute) and `history.json` (once per run).

### Sanitising

Image names are already public (`docker_images.txt` is on GitHub and the CVMFS paths are world-readable), so they are fine to publish. Error strings are reduced to the exception class plus the first line, truncated to 200 characters, and scrubbed of anything that looks like a URL query string, token or password. Hostname and filesystem paths are left out unless explicitly enabled.

## 6. Presentation

### 6.1 On-node CLI (phase 1, no network involved)

Opens the database with `file:...?mode=ro`, so it can't write.

```
$ cvmfs-sync-status
cvmfs-singularity-sync   RUNNING   run #1234, started 54m 13s ago
  entry 412/588   checked 2211: 3 built, 1 relinked, 2201 unchanged, 6 failed
  ETA ~26 min (excluding new builds)

Current  pytorch/pytorch:2.4.0-cuda12.1-cudnn9-devel   (tag 13/37 of pytorch/pytorch:*)
         phase build, running 18m 22s   (last build of this image: 31m 05s)

Next     pytorch/pytorch:2.4.0-cuda12.4-cudnn9-runtime
         rocker/r-ver:latest
         gromacs/gromacs:*   (52 tags last run)

Recent changes
  14:44  built     hub.opensciencegrid.org/htc/debian:13           7m 02s
  14:31  failed    ghcr.io/example/foo:latest      manifest unknown (3 attempts)
  13:58  relinked  ratpac/ratpac-two:latest-base                     0m 41s

Last 24h  9 runs (median 1h 25m)   14 builds (p50 7m, p90 28m)   7 images failing
```

Subcommands: `recent [--changes] [-n N]`, `image NAME` (history of one image), `runs`, `stats`, `json` (prints `status.json`), `export` (see below).

### 6.2 Static dashboard (phase 2)

A single `status/index.html` (no build step, no framework) that fetches `status.json` every 30 s and renders:

1. A header with the sync state, run progress bar and ETA, and "data as of N s ago". If the snapshot is older than 5 minutes it shows a "status feed stale" banner, so a dead node or exporter is obvious.
2. A current image card with live-ticking phase and total elapsed time, and the previous build time for comparison.
3. Up next.
4. Recent changes (built, re-linked, failed), with a toggle for all recent checks.
5. Recent runs table.
6. Stats: 24 h / 7 d / 30 d tiles, slowest builds, persistently failing images (an actionable list for whoever maintains `docker_images.txt`), and time to publish for new entries.

The dashboard is entirely static and reads one JSON file, so it is read-only by construction.

### 6.3 Where `status.json` goes: transport options

The exporter writes `status.json` atomically to `/var/lib/cvmfs-singularity-sync/public/` and then runs a configurable push command, for example `--push-cmd 'rclone copyto {file} status:bucket/status.json'`. Keeping the transport as a command means the exporter needs no cloud SDK, and changing destinations is a config change.

| Option | How | Fit |
|---|---|---|
| **S3-compatible bucket with public read** (recommended) | `rclone` or `aws s3 cp` every 60 s; dashboard HTML in the same bucket, or on GitHub Pages with CORS on the bucket | Built for frequently overwritten small objects. Write credentials can be scoped to a single prefix. Any S3-compatible store works, for example an NRP Nautilus Ceph bucket or AWS S3. |
| **Existing OSG/campus web server** | `rsync` or `scp` with an SSH key restricted by a forced command (`rrsync`) to one directory | Good if such a host exists. No new service. |
| **Separate GitHub repo, orphan branch** | Force-push a single commit with `status.json` every 5 to 10 minutes; dashboard on Pages | No new infrastructure, but GitHub Pages build limits and `raw.githubusercontent.com` caching make it laggy. Must be a **separate** repo with a token scoped to it alone, never a write key for this repo, which controls what gets published. |
| Serve directly from the node | Any httpd serving `public/` read-only, bound to an internal interface or behind a reverse proxy | Works with no design changes if you decide you are comfortable with it, but adds inbound exposure, and the view disappears when the node is down. |

Not recommended for live status:

- **OSDF/Pelican**: caches objects by name, so an overwritten `status.json` would be served stale.
- **The CVMFS repository itself**: only changes at publish time and takes minutes to propagate to Stratum 1s and clients. It could optionally carry a per-run summary (for example `/cvmfs/singularity.opensciencegrid.org/.sync/last-run.json`), written during the cleanup transaction every run already opens, at no extra publish cost. That would make the summary readable from every OSG worker node, but it is not suitable for "current image".

### 6.4 Metrics and alerting (optional, phase 3)

If `node_exporter` with the textfile collector runs on the node, the exporter also writes `cvmfs_sync.prom`. Labels stay low-cardinality, with no image names:

```
cvmfs_sync_run_in_progress 1
cvmfs_sync_run_started_timestamp_seconds 1.7656e9
cvmfs_sync_current_phase_started_timestamp_seconds{phase="build"} 1.7656e9
cvmfs_sync_last_success_timestamp_seconds 1.7656e9
cvmfs_sync_run_images{outcome="built"} 3
cvmfs_sync_build_seconds{quantile="0.5",window="24h"} 420
cvmfs_sync_status_export_timestamp_seconds 1.7656e9
```

Example alerts: no successful run in 6 h; current phase running more than 3 h; persistent failures above a threshold; exporter itself stale.

## 7. Deployment

New systemd units alongside the existing ones:

```ini
# cvmfs-singularity-sync.service (changes)
[Service]
StateDirectory=cvmfs-singularity-sync
ExecStart=.../cvmfs-singularity-sync --images-url ... --status-db ${STATE_DIRECTORY}/status.sqlite

# cvmfs-singularity-sync-status.service
[Service]
Type=oneshot
ExecStart=.../cvmfs-sync-status export --db /var/lib/cvmfs-singularity-sync/status.sqlite \
          --out /var/lib/cvmfs-singularity-sync/public --push-cmd '...'
EnvironmentFile=-/etc/cvmfs-singularity-sync/status-push.env   # push credentials, mode 0600
Nice=19

# cvmfs-singularity-sync-status.timer
[Timer]
OnBootSec=1min
OnUnitActiveSec=60s
```

Security summary:

- No listening sockets on the sync node.
- Push credentials live only in the exporter's environment file and can write only the status object or prefix.
- Viewers get static files; there is no API, no query parameters, nothing to inject into.
- Published fields are an allow-list (section 5), with error text scrubbed.

## 8. Rollout

| Phase | Delivers | Risk |
|---|---|---|
| 1 | Recorder, schema, hooks, `--status-db` flag, on-node CLI | Low: opt-in, best effort, no network |
| 2 | Exporter, `status.json`, static dashboard, push transport, systemd units | Low: separate process; needs a push target decision |
| 3 | Prometheus textfile metrics and alerts; optional per-run summary in CVMFS; optional backfill from journald | Optional |

Backfill: since `e3e7a0a`, the journal has `singularity build image=... seconds=...` and `cvmfs_server publish image=... seconds=...` lines. A one-off script can parse `journalctl -u cvmfs-singularity-sync` into `image_runs`, so build time history is available from day one.

## 9. Testing

- Unit tests for the recorder and for snapshot generation against a temporary database (run start, wildcard expansion, retries, each outcome, crash recovery).
- Fault injection: make every recorder write raise, and check that the sync result is unchanged.
- End to end: run `--dry-run --status-db` against a small images file in CI, then validate the generated `status.json` against a JSON schema.
- Kill the sync with `SIGKILL` mid-run on a test node and confirm the exporter reports `aborted`.

## 10. Alternatives considered

| Alternative | Why not (as the primary design) |
|---|---|
| Parse journald logs instead of instrumenting | No code change to the sync, but couples the dashboard to free-form `print()` text, can't see "what's next" without re-deriving the queue, and handles retries badly. Kept as the backfill path. |
| Small web app (Flask or similar) on the node | Needs an inbound listener, which is the thing to avoid. |
| Pushgateway or Prometheus only | Good for alerting, poor at "which image" and "last N images" (high-cardinality labels). Kept as an optional add-on. |
| Recorder pushes directly from the sync process | Puts network I/O and credentials in the sync, and nothing reports when the sync is hung or dead. |

## 11. Open questions

1. **Push target.** Is there an S3-compatible bucket, or an existing web host reachable by restricted SSH, that the sync node can push to? This is the only decision blocking phase 2.
2. **Visibility.** Fully public, or restricted (for example behind the host's existing auth)? The design assumes public, given what it publishes.
3. **Metrics.** Is `node_exporter` (or another collector) already on the sync node?
4. **Retention.** Are 14 days of per-check rows and one year of builds and failures the right windows?
