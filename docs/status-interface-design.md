# Read-only status interface for cvmfs-singularity-sync

Status: implemented (recorder, CLI, S3 exporter, dashboard). Prometheus metrics are a possible follow-up.

## 1. Goals

Give operators and image maintainers a read-only view of what the sync is doing:

| Question | Answered by |
|---|---|
| What image is it working on right now? | `current`: image, source list entry, phase (manifest / build / move / publish), attempt |
| How long has the current image been running? | `current.started_at` and `current.phase_started_at`; elapsed time is computed live in the viewer |
| What is next? | `next`: remaining tags of the current wildcard, then the following list entries |
| What were the last several images? | `recent` (every check) and `recent_changes` (only images built or linked into CVMFS) |
| How long did previous images take? | Per-image duration with a per-phase breakdown, plus "last build of this image took X" |
| Summary statistics | Per-run counts, 24 h / 7 d / 30 d windows, daily series, slowest builds, failing images, time to publish for new entries |

### Constraints

1. The sync runs on an internal node. **No inbound network service** runs on that node.
2. Status reporting must never slow down or break the sync. It is best effort.
3. Read-only by construction: no viewer can change anything.
4. Small footprint: the sync side uses only the Python standard library. The exporter adds `boto3`.

## 2. Key design decisions

1. **Separate recording from presenting.** The sync writes structured events to a local SQLite database. Every viewer reads that database or a snapshot of it. The sync never talks to the network for status.
2. **One snapshot contract.** `status.json` feeds the static dashboard and `cvmfs-sync-status json`; the CLI's other views read the same database.
3. **Push, don't serve.** A separate exporter uploads `status.json` and the dashboard to an S3 bucket every minute. The internal node opens no ports. If the node goes down, the last known state stays visible and the page flags it as stale.

## 3. Architecture

```mermaid
flowchart LR
  subgraph node["Internal sync node (no inbound ports)"]
    sync["cvmfs-singularity-sync<br/>systemd timer, 15 min"] -- "best-effort writes" --> db[("status.sqlite<br/>WAL mode")]
    db -- "read-only" --> cli["cvmfs-sync-status<br/>CLI for SSH users"]
    db -- "read-only" --> exp["cvmfs-sync-status export<br/>systemd timer, 1 min"]
  end
  exp -- "HTTPS PUT only" --> s3[("S3 bucket<br/>status.json + index.html")]
  s3 --> dash["Static dashboard<br/>in the browser"]
  dash --> viewers(("Anyone, read-only"))
```

| File | Role |
|---|---|
| `sync_status.py` | Schema, `StatusRecorder` (write side), `build_snapshot()` (read side), `prune()`. Standard library only. |
| `cvmfs-singularity-sync` | Calls the recorder at each step when `--status-db` is given. |
| `cvmfs-sync-status` | CLI: `show`, `recent`, `runs`, `image`, `json`, and `export` (writes `status.json`, uploads to S3, prunes daily). |
| `status/index.html` | The dashboard: one static file, vanilla JS, no build step. |
| `status/demo_data.py` | Generates a realistic database from simulated runs, for development and demos. |
| `cvmfs-singularity-sync-status.{service,timer}`, `status-s3.env.example` | Deployment. |
| `tests/test_sync_status.py` | Unit tests, an integration test that drives the real sync with stubbed registry and singularity, and S3 tests against moto. |

The sync and the exporter only meet through SQLite. That keeps S3 credentials out of the sync process, lets the exporter keep reporting when the sync is wedged or dead, and means a slow upload can never delay a build.

## 4. Recording (inside the sync)

### 4.1 Recorder API

```python
rec = sync_status.StatusRecorder(path)
rec.start_run(source, entries, dry_run)   # entries: comment-stripped list, in order
rec.entry(idx)                            # list entry idx starts
rec.expanded(glob_image, tags)            # wildcard listed its tags
rec.expand_failed(glob_image, error)
rec.image_start(image)
rec.attempt(n)                            # retry counter (1..3)
rec.phase(name) / rec.phase_done()        # manifest | build | move | publish
rec.info(image_hash=..., compressed_bytes=...)
rec.note(outcome)                         # unchanged | relinked | built, set where CVMFS changes
rec.image_end(retval, error)              # non-zero retval means failed
rec.run_phase('cleanup')
rec.finish_run(exit_code)                 # None means it ended abnormally
```

The sync holds the recorder in a module global (`STATUS`), the same pattern it uses for `DOCKER_CREDS` and `_in_txn`, so no function signatures changed. Without `--status-db` it is a `NullRecorder` whose methods do nothing; the GitHub Actions dry run is unaffected.

Rules:

- **Never raises.** Every method catches all exceptions, logs the first one, and after 20 errors disables itself for the rest of the run. An unwritable database path just means no status.
- **Never blocks for long.** SQLite busy timeout of 2 s, WAL mode (readers never block the writer), `synchronous=NORMAL`, a handful of single-row writes per image.
- **Durations** are differences of wall-clock time, so `started_at + duration = finished_at` holds in the data.

### 4.2 Hook points

| Where | Hook |
|---|---|
| `main()` after loading the list | `start_run()` |
| List loop | `entry(idx)`; `expanded()` or `expand_failed()` for wildcards |
| Per-tag retry loop | `image_start()`, `attempt()` per try, `image_end(retval, last_error)` |
| `publish_image()` | `phase('manifest')` around `get_manifest`; `info()` with the layer hash and compressed size (summed from the manifest, which is already fetched); `phase('build')` around `singularity build`; `phase('move')` around the move from `--build-dir` |
| `make_final_symlink()` | `note('unchanged')` when the link is already right, `note('relinked')` after creating or replacing it |
| End of the build path | `note('built')` |
| `publish_txn()` | `phase('publish')` around `cvmfs_server publish` |
| Before cleanup | `run_phase('cleanup')` |
| `run()` wrapper around `main()` | `finish_run(rc)` in a `finally`, so the `sys.exit(1)` after a failed move is recorded as an error |

Existing `print()` output is unchanged.

### 4.3 Outcomes and run states

| Outcome | Meaning |
|---|---|
| `unchanged` | Content already staged and the tag symlink already correct. No transaction. Most checks. |
| `relinked` (shown as "Linked") | Content already staged (often under another tag) but the symlink was created or changed. Published. |
| `built` | New sandbox built and published. |
| `failed` | All 3 attempts failed, or a non-zero return code. |
| `expand_failed` | Listing a wildcard's tags failed; existing tags were kept. |
| `expanded` | Marker row: the wildcard's tags were listed. Ends an `expand_failed` streak; not shown in lists. |
| `verified` | Dry run. |
| `aborted` | The run was killed while on this image. |

Run states are `running`, `completed`, `error` (an exception escaped `main()`) and `aborted` (the process died). A run with failed images is still `completed`: the sync exits non-zero whenever any image fails, and a handful always do, so the exit code alone is not a useful health signal. The dashboard shows "Completed with failures" instead.

### 4.4 Schema

See `SCHEMA` in `sync_status.py`. Tables:

- `runs`: one row per run, with per-run counters copied in at the end so they survive pruning.
- `run_entries`: the ordered list for each run, with per-entry start and finish times. The expanded tag list is kept only while the run is active.
- `image_runs`: one row per tag checked, with phase durations, attempts, outcome and a sanitised error.
- `entry_first_seen`: when each list entry first appeared and was first available, for "time to publish". Entries present when tracking began are marked as baseline and excluded.

The database lives at `/var/lib/cvmfs-singularity-sync/status.sqlite` (systemd `StateDirectory=`), separate from the `--sqlite-cache` manifest cache.

### 4.5 Retention and size

Nearly every row is an `unchanged` check, so:

- `unchanged`, `verified`, `aborted` and `expanded` rows are kept for 3 days, except the most recent success of every image, which is always kept so failure streaks can find their start.
- `built`, `relinked`, `failed` and `expand_failed` rows are kept for a year.
- `run_entries` are kept for 3 days (the ETA only needs the previous run).
- `runs` are kept forever.
- Image hash and size are dropped from `unchanged` rows.

The exporter prunes once a day. In the 30-day demo (about 950 runs and 1,300 checks per run) the database settles at about 45 MB.

### 4.6 Crashes

- `start_run()` marks any run still `running` as `aborted`, with its end time set to its last recorded activity, and marks its open image `aborted`.
- The exporter checks liveness: if the latest run is `running` on this host but its PID is gone, belongs to another program, or the machine has rebooted (boot ID changed), it reports `aborted` rather than a phantom current image.

## 5. The snapshot: `status.json`

Produced by `build_snapshot()`; about 25 KB. Only these fields are published. Abridged:

```json
{
  "schema": 1,
  "generated_at": "2026-12-13T15:04:05Z",
  "repository": "singularity.opensciencegrid.org",
  "timer_interval_s": 900,
  "sync": {
    "state": "running",
    "run_id": 958, "run_started_at": "...", "source": "https://raw.githubusercontent.com/.../docker_images.txt",
    "progress": {"entry": 452, "entries_total": 588, "checked": 1292, "built": 5, "relinked": 1,
                 "unchanged": 1280, "failed": 7},
    "eta_s": 611, "eta_basis_run_id": 957,
    "last_completed_run_finished_at": "..."
  },
  "current": {
    "activity": "images", "entry": "valetov/beam_track:*", "entry_index": 452,
    "image": "registry.hub.docker.com/valetov/beam_track:1.2-py3.10",
    "started_at": "...", "phase": "build", "phase_started_at": "...",
    "attempt": 1, "max_attempts": 3, "compressed_bytes": 9123456789,
    "tag_index": 3, "tag_count": 13,
    "previous_build": {"build_s": 1865.0, "total_s": 1990.2, "finished_at": "...", "basis": "image"},
    "possibly_stuck": false, "stuck_threshold_s": 7200
  },
  "next": [
    {"image": "registry.hub.docker.com/valetov/beam_track:1.3-py3.10", "kind": "tag", "entry": "valetov/beam_track:*"},
    {"kind": "more_tags", "count": 6, "entry": "valetov/beam_track:*"},
    {"entry": "gromacs/gromacs:*", "kind": "wildcard", "last_tag_count": 52},
    {"entry": "rocker/r-ver:latest", "kind": "entry"}
  ],
  "next_remaining_entries": 136,
  "recent": [{"image": "...", "outcome": "unchanged", "started_at": "...", "finished_at": "...",
              "duration_s": 0.8, "attempts": 1}],
  "recent_changes": [{"image": "...", "outcome": "built", "duration_s": 441.3, "manifest_s": 0.5,
                      "build_s": 380.2, "move_s": 7.9, "publish_s": 52.4, "compressed_bytes": 2100000000}],
  "failing": [{"image": "...", "outcome": "failed", "consecutive_failures": 12, "failing_since": "...",
               "last_success_at": "...", "last_failed_at": "...", "last_error": "HTTPError: 404 Client Error: ..."}],
  "runs": [{"run_id": 957, "state": "completed", "started_at": "...", "finished_at": "...", "duration_s": 2412,
            "exit_code": 1, "checked": 1301, "unchanged": 1290, "built": 2, "relinked": 1, "failed": 8}],
  "stats": {
    "windows": {"24h": {"runs": 30, "runs_interrupted": 0, "run_duration_s": {"p50": 2412, "max": 3010},
                        "checks": 39000, "built": 65, "relinked": 12,
                        "build_s": {"p50": 295, "p90": 889, "max": 1865},
                        "publish_s": {"p50": 41, "p90": 120}, "built_bytes": 120000000000,
                        "failed_checks": 240, "failing_images": 8},
                "7d": {}, "30d": {}},
    "slowest_builds_7d": [{"image": "...", "build_s": 1865, "finished_at": "...", "compressed_bytes": 9100000000}],
    "most_rebuilt_30d": [{"image": "...", "builds": 6}],
    "new_entries": [{"entry": "...", "first_seen_at": "...", "first_published_at": "...", "time_to_publish_s": 1450}],
    "daily": [{"date": "2026-12-13", "built": 41, "relinked": 7, "runs": 19, "run_p50_s": 2398}]
  }
}
```

Notes:

- **Elapsed times are not stored**; the page computes them from start times so they tick between refreshes.
- **`sync.state`**: `running`, `cleanup`, `idle` (with `last_run`, `next_run_at`), `aborted` (with `interrupted_reason`), or `unknown` (no runs yet). `sync.possibly_stuck` is set when the current phase has run longer than the larger of 2 hours and 3 times the last build of that image.
- **`next_run_at`** is estimated as the later of last start plus the timer interval and last finish. Runs usually outlast the 15 minute interval, so in practice the next run starts within the timer's 1 minute randomized delay and the idle state is brief.
- **`eta_s`**: how long the remaining entries plus cleanup took in the previous completed run, minus time already spent on the current entry. New builds cannot be predicted, so it excludes them.
- **`next`** shows at most five more tags of the wildcard in progress, then a `more_tags` item with the count of the rest, then the following list entries.
- **`failing`** lists images whose most recent result is a failure and that failed in the latest completed (or current) run, so entries removed from the list drop off.
- **Sanitising**: image names are already public (`docker_images.txt` is on GitHub, CVMFS paths are world-readable). Error text is reduced to one line of at most 200 characters, with URL query strings, user info, bearer tokens and `token=`/`password=`-style values removed. The list source is included only when it is an `https://` URL. Hostname, PID and filesystem paths are never published.

## 6. Presentation

### 6.1 CLI on the node

```
$ cvmfs-sync-status
cvmfs-singularity-sync   RUNNING   run #958, started 1h 02m ago
  entry 452/588   checked 1292: 5 built, 1 linked, 1280 unchanged, 7 failed
  ETA ~10m 11s (based on run #957, excluding new builds)

Current  valetov/beam_track:1.2-py3.10   (tag 3/13 of valetov/beam_track:*)
         phase build, running 18m 36s   image total 18m 37s
         last build of this image took 31m 05s

Next
  valetov/beam_track:1.3-py3.10
  ...
```

Other subcommands: `recent [--all] [-n N]`, `runs [-n N]`, `image NAME` (one image's history), `json`. These open the database with SQLite's `mode=ro`. `export` also opens it read-write once a day to prune.

### 6.2 Dashboard

`status/index.html` fetches `status.json` from the same directory every 30 seconds:

1. Header: state pill (Running, Running with cleanup, Idle, Interrupted, Possibly stuck), "updated N ago", theme toggle.
2. Current image: name, source entry and tag position, phase steps, a large live timer for the current phase, total time on the image, and a meter comparing the build so far with the last build of the same image.
3. Run progress: elapsed, time left, entry progress bar, counts.
4. Up next (grouped: the rest of the current wildcard, then later entries); recently published (with build, publish, size); failing images (last error under the name, how long it has failed, consecutive failed runs); all recent checks.
5. Statistics with a 24 h / 7 d / 30 d switch: runs, median run time, images built, median build and publish times, failing images.
6. Charts: images published per day (stacked built / linked) and median run duration per day, each with hover tooltips and a table view.
7. Slowest builds, most rebuilt images, new list entries and time until available, recent runs.

Banners appear when the data is more than 5 minutes old (the node or exporter may be down) or `status.json` can't be fetched. All data is inserted with `textContent`, never as HTML. The page follows the OS light or dark setting and can be switched by hand.

### 6.3 Transport: S3

`cvmfs-sync-status export`, run every minute by `cvmfs-singularity-sync-status.timer`:

1. Builds the snapshot and writes `status.json` atomically to `/var/lib/cvmfs-singularity-sync/public/`, together with `index.html`.
2. Uploads `status.json` with `Cache-Control: no-cache, max-age=0`, and `index.html` (with `max-age=300`) only when it has changed.
3. Prunes the database once a day.

Configuration comes from `/etc/cvmfs-singularity-sync/status-s3.env` (see `status-s3.env.example`): `STATUS_S3_BUCKET`, `STATUS_S3_PREFIX`, `STATUS_S3_ENDPOINT` (for S3-compatible stores such as Ceph RGW or MinIO), `STATUS_S3_REGION`, optional `STATUS_S3_ACL`, and the standard `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`. boto3's default CRC32 request checksums are switched to "when required", because some S3-compatible stores reject them. If the upload fails, the local files are still written and the unit exits non-zero, so the failure is visible in `systemctl` and the journal.

Bucket setup: the page and `status.json` are served from the same bucket and prefix, so no CORS configuration is needed. Grant anonymous read on the prefix, for example:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Sid": "PublicReadStatus",
    "Effect": "Allow",
    "Principal": "*",
    "Action": "s3:GetObject",
    "Resource": "arn:aws:s3:::cvmfs-sync-status/*"
  }]
}
```

The upload credentials need only `s3:PutObject` on that prefix. The dashboard is then at `https://<endpoint>/<bucket>/<prefix>/index.html`, or wherever the bucket's website or CDN endpoint points.

Not used for live status, and why:

- **OSDF/Pelican** caches objects by name, so an overwritten `status.json` would be served stale.
- **The CVMFS repository itself** only changes at publish time and takes minutes to propagate.

## 7. Deployment

1. Install `boto3` for the exporter (`requirements.txt`).
2. Add `--status-db /var/lib/cvmfs-singularity-sync/status.sqlite` and `StateDirectory=cvmfs-singularity-sync` to the sync service (done in `cvmfs-singularity-sync.service`).
3. Create the bucket, the public-read policy, and credentials limited to `PutObject` on the prefix.
4. Install `/etc/cvmfs-singularity-sync/status-s3.env` (mode 0600, owned by the service user).
5. Install and enable `cvmfs-singularity-sync-status.service` and `.timer`.
6. Check with `cvmfs-sync-status show` on the node, and `systemctl status cvmfs-singularity-sync-status` for upload errors.

Security summary: no listening sockets on the sync node; S3 credentials live only in the exporter's environment file; viewers get static files with no API or query parameters; published fields are an allow-list with error text scrubbed.

## 8. Trying it locally

```
python3 status/demo_data.py --db /tmp/demo.sqlite --state running   # or idle, stuck
./cvmfs-sync-status --db /tmp/demo.sqlite show
./cvmfs-sync-status --db /tmp/demo.sqlite export --out /tmp/public --no-prune
python3 -m http.server -d /tmp/public 8000                         # open http://localhost:8000/
```

`demo_data.py` replays 30 days of simulated runs through the real recorder API, using names from `docker_images.txt`. All of its data is simulated.

Tests: `python3 -m unittest discover -s tests -v` (needs `requests furl sqlitedict` for the sync integration test and `boto3 moto` for the S3 tests; each is skipped if missing). CI runs them in `.github/workflows/status-tests.yml`.

## 9. Alternatives considered

| Alternative | Why not |
|---|---|
| Parse journald logs instead of instrumenting | No change to the sync, but couples the dashboard to free-form `print()` text, can't see "what's next" without re-deriving the queue, and handles retries badly. Could still backfill build times from the `singularity build ... seconds=` lines. |
| A web app on the node | Needs an inbound listener, which is what we wanted to avoid. |
| Prometheus only | Good for alerting, poor at "which image" and "last N images" (high-cardinality labels). A textfile-collector add-on remains possible. |
| Upload from the sync process | Puts network I/O and credentials in the sync, and nothing reports when the sync is hung or dead. |
| GitHub Pages or a git branch as transport | Pages build limits and `raw.githubusercontent.com` caching make it laggy, and it would need a write credential on the internal node. |

## 10. Open questions

1. Which S3 provider and bucket, and should the page be fully public or behind the provider's access controls?
2. Is `node_exporter` (or another collector) on the sync node, for alerts such as "no completed run in 6 hours" or "possibly stuck"?
3. Are 3 days of per-check rows and one year of builds and failures the right retention windows?
