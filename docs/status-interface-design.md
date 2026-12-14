# Read-only status interface for cvmfs-singularity-sync

Status: implemented (recorder, CLI, S3 exporter, dashboard). The dashboard page is served from GitHub Pages and fetches `status.json` from S3 (section 6.3); S3-only hosting remains supported. The page's charts use Chart.js, loaded from jsDelivr with Subresource Integrity (section 6.2). Prometheus metrics are a possible follow-up.

## 1. Goals

Give operators and image maintainers a read-only view of what the sync is doing:

| Question | Answered by |
|---|---|
| What image is it working on right now? | `current`: image, source list entry, phase (manifest / build / move / publish), attempt |
| How long has the current image been running? | `current.started_at` and `current.phase_started_at`; elapsed time is computed live in the viewer |
| What is next? | `next`: remaining tags of the current wildcard, then the following list entries |
| What were the last several images? | `recent` (every check) and `recent_changes` (only images built or linked into CVMFS) |
| How long did previous images take? | Per-image duration with a per-phase breakdown, plus "last build of this image took X" |
| Summary statistics | Per-run counts, 24 h / 7 d / 30 d windows, daily series, slowest publishes (without garbage collection) and builds, failing images, time to publish for new entries |

### Constraints

1. The sync runs on an internal node. **No inbound network service** runs on that node.
2. Status reporting must never slow down or break the sync. It is best effort.
3. Read-only by construction: no viewer can change anything.
4. Small footprint: the sync side uses only the Python standard library. The exporter adds `boto3`.

## 2. Key design decisions

1. **Separate recording from presenting.** The sync writes structured events to a local SQLite database. Every viewer reads that database or a snapshot of it. The sync never talks to the network for status.
2. **One snapshot contract.** `status.json` feeds the static dashboard and `cvmfs-sync-status json`; the CLI's other views read the same database.
3. **Push, don't serve.** A separate exporter uploads `status.json` to an S3 bucket every minute. The internal node opens no ports. If the node goes down, the last known state stays visible and the page flags it as stale.
4. **Page and data are hosted separately.** The static page is published to GitHub Pages by a workflow; the browser fetches `status.json` cross-origin from the bucket. The exporter can still upload the page too, so S3-only hosting keeps working.

## 3. Architecture

```mermaid
flowchart LR
  subgraph node["Internal sync node (no inbound ports)"]
    sync["cvmfs-singularity-sync<br/>systemd timer, 15 min"] -- "best-effort writes" --> db[("status.sqlite<br/>WAL mode")]
    db -- "read-only" --> cli["cvmfs-sync-status<br/>CLI for SSH users"]
    db -- "read-only" --> exp["cvmfs-sync-status export<br/>systemd timer, 1 min"]
  end
  exp -- "HTTPS PUT only" --> s3[("S3 bucket<br/>status.json")]
  gh["GitHub Pages<br/>index.html"] --> dash["Static dashboard<br/>in the browser"]
  s3 -- "GET, cross-origin (CORS)" --> dash
  dash --> viewers(("Anyone, read-only"))
```

| File | Role |
|---|---|
| `sync_status.py` | Schema, `StatusRecorder` (write side), `build_snapshot()` (read side), `prune()`. Standard library only. |
| `cvmfs-singularity-sync` | Calls the recorder at each step when `--status-db` is given. |
| `cvmfs-sync-status` | CLI: `show`, `recent`, `runs`, `image`, `json`, and `export` (writes `status.json`, uploads to S3, prunes daily). |
| `status/index.html` | The dashboard: one static file, vanilla JS, no build step. |
| `status/build_pages.py` | Copies the page for GitHub Pages with the `status.json` URL injected into its meta tag. Standard library only. |
| `.github/workflows/status-pages.yml` | Builds and deploys the page to GitHub Pages. |
| `status-s3-cors.json` | The bucket CORS rule that lets the Pages origin read `status.json`. |
| `status/demo_data.py` | Generates a realistic database from simulated runs, for development and demos. |
| `cvmfs-singularity-sync-status.{service,timer}`, `status-s3.env.example` | Deployment. |
| `tests/test_sync_status.py`, `tests/test_dashboard.py`, `tests/test_build_pages.py` | Unit tests, an integration test that drives the real sync with stubbed registry and singularity, S3 tests against moto, static checks of the page, and tests of the Pages build script. |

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
rec.info(image_hash=..., compressed_bytes=..., items_total=...)
rec.count_items(sandbox_path)             # items_total from the built sandbox (bounded in time)
rec.note(outcome)                         # unchanged | relinked | built, set where CVMFS changes
rec.publish_stage(name)                   # the cvmfs_server publish in progress entered a stage
rec.publish_progress(items_done, last_output_at)   # throttled: written at most every 5 s
rec.publish_done()                        # the publish ended: record its last stage
rec.image_end(retval, error)              # non-zero retval means failed
rec.run_phase('cleanup')
rec.finish_run(exit_code)                 # None means it ended abnormally
```

The publish methods are called by `sync_status.run_publish()`, not by the sync directly. The publish belongs to the current image, or to the run when there is none (the publish at the end of the cleanup).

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
| After the build | `count_items()` on the sandbox, before the move: about how many items the publish will process |
| Build or relink of a manifest list or OCI index | `info(compressed_bytes=...)` from the `linux/amd64` manifest: one extra request, only with `--status-db`, never for unchanged images. The image hash, and so the path in CVMFS, still comes from the list's own digest |
| `publish_txn()` | `phase('publish')` around `cvmfs_server publish`, which runs through `run_publish()` (section 4.7) |
| Before cleanup | `run_phase('cleanup')` |
| `run()` wrapper around `main()` | `finish_run(rc)` in a `finally`, so the `sys.exit(1)` after a failed move is recorded as an error |

Existing `print()` output is unchanged, and so is the output of `cvmfs_server publish` (section 4.7).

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
- `publish_stages` (schema 2): one row per finished stage of a `cvmfs_server publish`, with its image row (NULL for the cleanup publish) and duration. Kept 30 days.
- `publish_samples` (schema 3): the progress of the publish in progress over time, `(t, stage, items_done, io_bytes)`, for the recent rate (section 4.9). Written at most once a minute and only when something moved, plus one row at each stage change; rows older than 2 hours are dropped as it goes, all of them when the publish ends, and `prune()` removes any a killed sync left (older than a day). The `pub_items_changed_at`, `pub_io_bytes` and `pub_io_changed_at` columns of `image_runs` and `runs` hold when the item count last went up and the I/O so far.

Schema 2 also adds nullable columns (`ADDED_COLUMNS` in `sync_status.py`): on `image_runs`, `outcome_hint` (the `note()` of the current attempt, written as soon as it is known, so a relink can be told from a build while it runs), `phases_ran`, `items_total` and the live publish fields `pub_stage`, `pub_stage_started_at`, `pub_last_output_at`, `pub_items_done`; on `runs`, the same four publish fields for the cleanup publish.

**Migration.** There is no migration framework. Every writer (the sync, and the exporter when it prunes) runs `migrate()` when it connects: it adds the missing columns with `ALTER TABLE ... ADD COLUMN`, guarded by `PRAGMA table_info`, and creates the new table with `CREATE TABLE IF NOT EXISTS`. It is idempotent, and the old code keeps working on the result. If it fails (the database is busy), the connection is still used: the recorder then checks `schema_complete()` and simply does not write the new fields for that run. Readers never assume the new columns or table exist: the exporter may run new code against a database that a still-running older sync is writing, and then the new snapshot fields are omitted.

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

### 4.7 Following `cvmfs_server publish`

A publish can take long for reasons unrelated to the image: committing catalogs, removing old automatic tags, or the automatic garbage collection. `run_publish()` replaces `os.system("cvmfs_server publish ...")`:

- `subprocess.Popen` with stdout piped (unbuffered) and stderr inherited, so errors still go where they went.
- stdout is read with `os.read` and written straight to `sys.stdout.buffer`, flushed, so the journal gets exactly the same bytes, progress dots included.
- The bytes also go to `PublishOutputParser`, a pure class that finds the stage from the start of each line (lines may be split across reads) and counts the dots printed while processing changes (one per 100 items).
- It returns what `os.system()` returned: 0, exit code times 256, or the signal number; 127 times 256 when the command is missing. The `cvmfs_server publish image=... seconds=... rc=...` line is unchanged.
- The child is always waited for. On an exception the rest of its output is drained first, so it never blocks on a full pipe. Once `cvmfs_server` has exited, the wrapper only takes what is already in the pipe (non-blocking reads until `EAGAIN` or end of file) and returns: a process it started may still hold stdout open, and waiting for end of file would hang the sync where `os.system()` used to return. While it runs, SIGINT and SIGQUIT are ignored (as `system()` does) and SIGTERM and SIGHUP are held and delivered again after the child exits, so the sync does not die while `cvmfs_server` writes to a pipe only the sync reads.
- Following is best effort: a parser or recorder failure stops the following, never the publish or its output.
- For the recorder (`follows_io`), the I/O of `cvmfs_server` and every process it started is read from `/proc` at most once a minute in the same loop, which already wakes every 5 seconds: no extra thread, and nothing during the build phase. See section 4.9. `cvmfs_server publish -v` (one line per item) is not used: it would flood the journal.

| Line starts with | Stage |
|---|---|
| `Using auto tag '` (or the start of the publish) | `starting`, "Starting" |
| `Swissknife Sync: Processing changes` (no prefix before 2.12) | `processing`, "Processing changes" (dots: 100 items each) |
| `Waiting for upload of files before committing` | `uploading`, "Uploading files" |
| `Processing hardlinks` | `hardlinks` |
| `Processing file bundles` | `bundles` |
| `Committing file catalogs`, `Serialized committing of file catalogs` | `committing`, "Committing catalogs" |
| `Swissknife Sync: Wait for all uploads to finish` (no prefix before 2.12) | `finishing_uploads` |
| `Swissknife Sync: Exporting repository manifest` (no prefix before 2.12) | `exporting_manifest` |
| `Removing outdated automatically generated tags for` | `removing_tags`, "Removing old auto tags" |
| `Tagging ` | `tagging` |
| `Flushing file system buffers` | `flushing` |
| `Signing new manifest` | `signing` |
| `Running automatic garbage collection` | `gc`, "Garbage collection" (the start of the collection) |
| `  --> marking unreferenced objects [<time>]` | `gc_marking`, "GC: marking unreferenced objects" |
| `  --> pruning excluded subtrees [<time>]` (partial replicas, newer releases) | `gc_pruning` |
| `  --> sweeping unreferenced objects [<time>]` | `gc_sweeping`, "GC: sweeping unreferenced objects" |
| `  --> done garbage collecting [<time>]` | `gc_finishing`, "GC: finishing" (recording `last_gc`) |
| `Remounting newly created repository revision`, `Forcing remount` | `remounting` |

The markers come from `cvmfs/server/cvmfs_server_publish.sh`, `cvmfs/swissknife_sync.cc`, `cvmfs/sync_mediator.cc` and, for the `-->` lines of the garbage collection, `cvmfs/garbage_collection/garbage_collector_impl.h` (checked against releases 2.9.4, 2.10.1, 2.11.0, 2.12.0, 2.13.0 and `devel`); other lines are ignored. Matching is loose so that older and newer releases work: case-insensitive, on the start of the message, after removing leading dots, bracketed tags and a `Swissknife Sync:` prefix (added in 2.12; older releases print `Processing changes...` without it). Progress dots seen before any "Processing changes" line also mean processing. During a quiet stage the wrapper still wakes every 5 seconds, so the recorded time of the last output lags by at most a few seconds. A sync that runs older code records only `gc` for the whole collection; readers treat `gc` and every `gc_*` stage as garbage collection.

### 4.8 Automatic garbage collection

Garbage collection (GC) is repository-wide CVMFS maintenance: it deletes the files that no kept revision references any more. With `CVMFS_AUTO_GC=true` in the repository's `server.conf`, `cvmfs_server publish` runs it itself, after "Signing new manifest" and before remounting, on the first publish once the last successful collection (`last_gc` in `.cvmfs_status.json`) is older than `CVMFS_AUTO_GC_LAPSE` (default `1 day ago`, from `CVMFS_DEFAULT_AUTO_GC_LAPSE` in `cvmfs_server_coda.sh`, the same from 2.9 to 2.13). `CVMFS_AUTO_GC_TIMESPAN` says which revisions it keeps. So whichever image happens to publish then waits for it, and on `singularity.opensciencegrid.org` it takes hours: marking walks every catalog of every kept revision (named and automatic tags included) and prints nothing until it is done.

- **Restarts throw the work away.** CVMFS writes `last_gc` only after a collection succeeds. If the sync is stopped or restarted during GC, the collection is lost, and the next publish starts it over from the beginning. Before restarting the sync, check that no collection is running: `pgrep -af 'swissknife.* gc'`.
- **How often it runs** is `CVMFS_AUTO_GC_LAPSE`. A longer lapse means fewer collections (each one has more to sweep, but marking, the long part, depends on the number of kept revisions, not on the lapse).
- **Moving GC out of the sync.** With `CVMFS_AUTO_GC=false`, GC can run from its own timer (`cvmfs_server gc`, which on a stratum 0 opens its own transaction). That timer must never overlap a sync run: `start_txn` in `cvmfs-singularity-sync` runs `cvmfs_server abort -f` when it finds a transaction open, which would abort the collection's transaction. Stop the sync timer for the duration, or put both behind one lock.
- **Checks on the node** while a collection runs: `pgrep -af 'swissknife.* gc'` (the process and its age), two reads of `/proc/<pid>/io` a minute apart (a growing `read_bytes` means it is working), and `journalctl -u cvmfs-singularity-sync | grep -- '-->'` (the phases it has reached, with their times). The `cvmfs_server` syslog messages ("started garbage collection") did not show up under `journalctl -t cvmfs_server` on the production node, so nothing here depends on them.

What the status interface does with it:

- **Phases.** The recorder stores the GC phases as publish stages (section 4.7), so the page can say "Garbage collection: marking unreferenced objects", phase 1 of 3, and the time in this phase and in the whole collection.
- **History.** A collection completed when its publish went on from a GC stage to `remounting` (CVMFS aborts the publish when GC fails, and a killed sync never records the stage). The reader derives the last few completed collections, with their phases and durations, from `publish_stages` (kept 30 days).
- **Settings and `last_gc`.** The exporter reads the repository's `server.conf` (`--server-conf`, default `/etc/cvmfs/repositories.d/<repository>/server.conf`) as `KEY=value` lines, never as shell, for `CVMFS_AUTO_GC`, `CVMFS_AUTO_GC_LAPSE`, `CVMFS_AUTO_GC_TIMESPAN`, `CVMFS_UPSTREAM_STORAGE` and `CVMFS_STRATUM0`. Like `cvmfs_server`, it reads `.cvmfs_status.json` from the local upstream storage (`local,<tmp>,<dir>`) when there is one, else from `$CVMFS_STRATUM0` over HTTP with a 3 second timeout, and tries the other when the first fails. `last_gc` is `date --utc` output ("Sat Dec 12 12:13:19 UTC 2026"), parsed by hand so the exporter's locale does not matter; an unparsable value is passed through as text. The next due time is `last_gc` plus the lapse when the lapse is a simple "N unit(s) ago" (months and years have no fixed length and are not converted). All of this is best effort: any failure leaves fields out, never fails the export. `--no-gc-info` turns it off.
- **"Possibly stuck" during GC.** The usual rule (2 hours, or 3 times the last build) would fire on every collection. While the publish is in a GC stage, the whole collection so far is compared with the last completed one instead: flagged past twice its duration, never before 2 hours. With no completed collection on record the limit is 12 hours: one on this repository ran for more than 5 hours before a restart killed it, so 12 hours leaves room for a normal collection while one that really hangs (and holds up every image after it) is still flagged within a working day. The constants are `GC_STUCK_FACTOR` and `GC_STUCK_NO_HISTORY_SECONDS` in `sync_status.py`.

### 4.9 Progress over time, and "possibly stuck" only when nothing moves

"Possibly stuck" used to look only at elapsed time against a threshold, so a slow but healthy publish (the item count still going up) was flagged. Now the recorder keeps progress over time, and the reader flags a phase only when it is past its threshold and nothing has moved for a while.

- **Samples.** `publish_progress()` keeps, at most every `PUBLISH_SAMPLE_SECONDS` (60) and only when something changed, a row of `(time, stage, items done, I/O bytes)` in `publish_samples`, plus one at each stage change (the start of the stage's rate). A rate over an hour needs at most 60 rows; rows older than `KEEP_PUBLISH_SAMPLES_SECONDS` (2 hours) are dropped as it goes and all of them when the publish ends.
- **The I/O signal.** Silent stages, GC marking above all, print nothing for hours. `ProcIOSampler` adds up `rchar + wchar` from `/proc/<pid>/io` for `cvmfs_server` and all its descendants (found by walking `/proc/*/stat` for parent pids), at most every `PUBLISH_IO_SAMPLE_SECONDS` (60). It uses `rchar`, not `read_bytes`: marking reads catalogs that are mostly in the page cache, and on the production node `/proc/<gc pid>/io` showed 41 GB of `rchar` against 11 MB of `read_bytes`. Each process's counters are kept as last seen, keyed by pid and start time, so the total never drops when one exits and a reused pid is a new process. Any error other than a process exiting under it (no `/proc`, no permission) turns it off quietly for the rest of the publish.
- **The rate.** While processing changes: the items in the last `PUBLISH_RATE_WINDOW_SECONDS` (1 hour), or since the stage began when that is shorter, measured from the last sample at or before the window's start (so the window actually used is reported); items per minute once the window is at least 2 minutes; and the time left at that rate when the number of items in the build is known. The I/O is taken over `PUBLISH_IO_WINDOW_SECONDS` (10 minutes).
- **Stuck or slow.** The threshold is unchanged: 2 hours, or 3 times the last build in the build phase, or the GC rule (section 4.8). Past it, a publish is `possibly_stuck` only when there has been no movement (no new output, no new items, no I/O increase) for `STUCK_QUIET_SECONDS` (15 minutes). 15 minutes because the dots come every 100 items and, with the I/O signal, even GC marking moves every minute, while some stages (committing catalogs, removing old tags) can be silent for several minutes as they work. Past the threshold but moving, it is `slow` instead, with what moved. With no movement signal at all (the build phase, data from before #589) the time rule stands as before. The cleanup publish has no threshold and is unchanged.

## 5. The snapshot: `status.json`

Produced by `build_snapshot()`; about 25 KB raw (section 6.4). Only these fields are published. Abridged:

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
  "next_basis": "last_run",   // optional; only when idle: next[] is the start of the latest run's list
  "recent": [{"image": "...", "outcome": "unchanged", "started_at": "...", "finished_at": "...",
              "duration_s": 0.8, "attempts": 1}],
  "recent_changes": [{"image": "...", "outcome": "built", "duration_s": 441.3, "manifest_s": 0.5,
                      "build_s": 380.2, "move_s": 7.9, "publish_s": 52.4, "compressed_bytes": 2100000000}],
  "failing": [{"image": "...", "outcome": "failed", "consecutive_failures": 12, "failing_since": "...",
               "last_success_at": "...", "last_failed_at": "...", "last_error": "HTTPError: 404 Client Error: ..."}],
  "failing_total": 8,   // optional; all failing images before the limit. Order: recent failures first (newest failing_since first), then images that never succeeded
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
    "slowest_publishes_7d": [{"image": "...", "outcome": "built", "publish_s": 3430, "gc_s": 13327, "finished_at": "...",
                              "compressed_bytes": 961994466, "items_total": 64547}],
    "most_rebuilt_30d": [{"image": "...", "builds": 6}],
    "new_entries": [{"entry": "...", "first_seen_at": "...", "first_published_at": "...", "time_to_publish_s": 1450}],
    "daily": [{"date": "2026-12-13", "built": 41, "relinked": 7, "runs": 19, "run_p50_s": 2398}]
  }
}
```

Notes:

- **Elapsed times are not stored**; the page computes them from start times so they tick between refreshes.
- **`sync.state`**: `running`, `cleanup`, `idle` (with `last_run`, `next_run_at`), `aborted` (with `interrupted_reason`), or `unknown` (no runs yet). `sync.possibly_stuck` is set when the current phase has run longer than the larger of 2 hours and 3 times the last build of that image, or, while the publish is in garbage collection, when the collection has run longer than twice the last completed one (at least 2 hours; 12 hours with none on record; section 4.8). In the publish phase it also needs 15 minutes without movement; past the threshold but still moving, `sync.slow` is set instead (section 4.9).
- **`next_run_at`** is estimated as the later of last start plus the timer interval and last finish. Runs usually outlast the 15 minute interval, so in practice the next run starts within the timer's 1 minute randomized delay and the idle state is brief.
- **`eta_s`**: how long the remaining entries plus cleanup took in the previous completed run, minus time already spent on the current entry. New builds cannot be predicted, so it excludes them.
- **`next`** shows at most five more tags of the wildcard in progress, then a `more_tags` item with the count of the rest, then the following list entries.
- **`failing`** lists images whose most recent result is a failure and that failed in the latest completed (or current) run, so entries removed from the list drop off.
- **Sanitising**: image names are already public (`docker_images.txt` is on GitHub, CVMFS paths are world-readable). Error text is reduced to one line of at most 200 characters, with URL query strings, user info, bearer tokens and `token=`/`password=`-style values removed. The list source is included only when it is an `https://` URL. Hostname, PID and filesystem paths are never published.

### 5.1 Additional optional fields and `entries.json`

These additions are optional; a page that does not know them ignores them, and a page that wants them copes with an older exporter that lacks them (the schema number is unchanged).

- `entries_url` (top level): `"entries.json"`, present only when the exporter wrote that file in the same export.
- `runs[].new_failures`: images that failed in that run but not in the previous completed run (omitted when there is no previous completed run, and for aborted and dry runs). `runs[].expand_failed` and `sync.progress.expand_failed`: tag listings that failed (omitted when zero).
- `stats.new_entries[].position`: 1-based position of a recently added entry in the latest run's list.
- `current.phases_ran` (list) and `current.path` (`build`, `relink` or `unchanged`): which phases the current attempt actually ran, and how it is publishing the image. Absent from an older recorder, in which case the page draws every phase before the current one as done, as before.
- `current.items_total`: entries in the built sandbox.
- `current.publish`, for an image in the publish phase, and for `activity: cleanup` while its publish runs: `{"stage": "committing", "stage_started_at": ..., "last_output_at": ..., "items_done": 12300, "items_total": 48217, "stages": [{"name": "starting", "seconds": 2.1}, ...]}`. `items_done` comes from the progress dots (a lower bound, in steps of 100); `items_total` only for builds; `stages` are the stages already finished in this publish.
- `stats.slowest_publishes_7d`: the 5 image publishes of the last 7 days (built and linked images) that took longest, ranked by the image's own publish time: `publish_s` is the publish time without garbage collection, and `gc_s`, present only when the publish ran a collection, is the time of its GC stages (`gc` and every `gc_*`). CVMFS runs the collection inside a publish about once a day and it takes hours, so a list by total time would always start with those publishes, for a reason that has nothing to do with the image. Without recorded stages (data from before schema 2) `publish_s` is the whole publish. `compressed_bytes` and `items_total` (entries in the built sandbox, builds only) are present when known. The publish at the end of a run has no image and is not listed. `stats.slowest_builds_7d` is still sent, unchanged, for pages from before this field.
- `stats.publish_stages_7d`: `{"image": [...], "cleanup": [...]}`, per stage in stage order: `{"stage", "n", "p50_s", "p90_s", "max_s", "total_s"}` over the last 7 days. Each GC phase is its own stage, so the `gc` row counts collections and `gc_marking` shows how long marking takes; data from older code has only `gc`, for the whole collection.
- `current.publish.gc_started_at`: while the publish is in a GC stage, when the collection began. `current.stuck_basis`: `"gc"` when `possibly_stuck` and `stuck_threshold_s` follow the GC rule (section 4.8); absent for the usual rule.
- `current.publish.recent` (schema 3 recorder), every field optional: `{"items": 4300, "window_s": 3600, "items_per_min": 71.7, "eta_s": 720, "items_changed_at": ..., "io_bytes": 1200000000, "io_window_s": 600, "io_changed_at": ...}`. `items`, `window_s`, `items_per_min` and `eta_s` only while processing changes; `io_*` only when the I/O signal works. `current.publish.last_movement_at`: the latest of the last output, the last item increase and the last I/O increase.
- `current.slow`: `{"reason": "items" | "io" | "output", "last_movement_at": ...}` when the phase is past its threshold but still moving (then `possibly_stuck` is false and `sync.slow` is true). `current.quiet_s`: seconds without movement, when `possibly_stuck` is set by the movement rule.
- `gc` (top level), automatic garbage collection, every field optional: `{"enabled": true, "lapse": "1 day ago", "lapse_default": true, "lapse_s": 86400, "timespan": "2 days ago", "last_finished_at": ..., "next_due_at": ..., "last_duration_s": 13345, "last_completed_at": ..., "last_phases": [{"name": "gc_marking", "seconds": 10810.2}, ...], "recent": [{"finished_at": ..., "duration_s": ...}], "running": true, "started_at": ..., "stage": "gc_marking", "threshold_s": 26690}`. `enabled`, `lapse*`, `timespan`, `last_finished_at` (or `last_finished_raw` when it could not be parsed, or `never_run`) and `next_due_at` come from the repository (section 4.8); `last_duration_s`, `last_completed_at`, `last_phases` and `recent` from the recorded publishes; `running`, `started_at`, `stage` and `threshold_s` describe the collection in progress. Absent when nothing is known.

`entries.json` is the lookup file for the page's search field, built from the database in one indexed pass: `{"schema": 1, "generated_at": ..., "entries": [{"e": entry text, "n": position, "w": wildcard?, "t": [{"i": image, "p": CVMFS path, "o": last outcome, "c": last checked, "u": last built or linked, "f": failing since, "x": last error}]}]}`. `f` and `x` appear only while the latest result for the image is a failure. The exporter uploads it before `status.json`, with the same headers and gzip handling. The page fetches it lazily, only when someone searches, and caches it for 5 minutes. With about 590 entries and 1,700 images it is about 369 KB raw and about 34 KB gzipped (a few percent more per 100 images).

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

During garbage collection the publish lines add "garbage collection running for ..." and the reminder not to restart the sync, and `show` ends with a `GC` line: running, or when the last collection finished, when the next is due, how long the last one took and the lapse. `--server-conf PATH` (or `$STATUS_CVMFS_SERVER_CONF`) names the repository's `server.conf`; `--no-gc-info` skips reading it.

Other subcommands: `recent [--all] [-n N]`, `runs [-n N]`, `image NAME` (one image's history), `json`. These open the database with SQLite's `mode=ro`. `export` also opens it read-write once a day to prune.

### 6.2 Dashboard

`status/index.html` fetches `status.json` every 30 seconds. Its URL comes from a meta tag in the page head:

```html
<meta name="cvmfs-sync-status-url" content="status.json">
```

The script resolves it against the page URL. The default, `status.json`, means "next to the page", which is what S3-only hosting and the local demo use. The Pages build replaces it with the absolute URL of the bucket object (section 6.3). There is deliberately no query-string override, so nobody can craft a link that shows other data under the project's domain.

Content, top to bottom:

1. Header: repository name, "updated N ago", a "Pause updates" button, the state pill (Running, Running · cleanup, Idle, Idle · last run errored, Interrupted, Possibly stuck, "No update for <age>" when the data is more than 5 minutes old, plus Loading and "No data" before the first data) and the theme toggle (auto, light, dark).
2. Search: "Find an image or list entry". It matches part of an image name against `entries.json` (section 5.1), which the page fetches the first time someone types and keeps for 5 minutes. Each match shows the image with its status, when it was last checked, built or linked, and its CVMFS path (with a button to copy it); a failing image shows the plain-language cause (not the raw error, which is under its row in Failing images) and a link to its row there, and a name that is not in the list says so and links to how to add it. Without `entries.json` the search covers only the images shown on the page. The field is disabled until the first status data has arrived.
   - The text is reduced to the exporter's canonical form before matching, so the usual Docker Hub spellings all find the same image: `debian`, `debian:latest`, `library/debian:latest`, `docker.io/library/debian:latest`, `docker.io/debian`, `index.docker.io/...`, `registry-1.docker.io/...`, `registry.hub.docker.com/...`, `docker://...` and Docker Hub page links (`https://hub.docker.com/_/debian`, `/r/org/name`). Other registries keep their host (`quay.io/library/debian` does not find a Docker Hub image). A pasted `/cvmfs/<repository>/...` path, with or without a trailing slash, is matched against the CVMFS path of each image.
   - `entries.json` is used only when its `schema` is 1 and `entries` is a list; records that are not objects with a list of images are dropped. Anything else counts as "no lookup file", and the search says "Full lookup is unavailable". A problem in the lookup never stops the status from refreshing: every step after the page is updated runs on its own, and a failure there is logged to the console only.
   - `entries_url` is followed only when it is an `http:` or `https:` URL on the same origin as the data URL and in the same directory as `status.json` or below it (other buckets on a path-style endpoint, `data:`, `blob:` and `file:` URLs are refused).
   - If the list cannot be refreshed after its 5 minutes (the fetch fails, or `entries_url` is gone from the data), the old list keeps answering and the search shows "Image list as of HH:MM" in local time.
3. Banners: a refresh that failed after data was shown, data more than 5 minutes old, and a schema newer than the page knows.
4. "Needs attention", only when something is abnormal: a possibly stuck phase (with "No progress (no output, items or I/O) for N min" when the exporter knows), a phase past its threshold that is still moving (an informational note, not a warning: "Taking longer than usual but still moving: 4,300 items in the last hour."; the header pill then says "Running · slower than usual"), an interrupted run or one that ended with an error, images that started failing in the latest run. A garbage collection past its threshold has its own text: it is repository maintenance, a restart throws its work away, and the checks that work on the node (`pgrep -af 'swissknife.* gc'`, `/proc/<pid>/io` read twice a minute apart, `journalctl -u cvmfs-singularity-sync | grep -- '-->'`).
5. The current state: "Current image" (name, source entry and tag position, phase steps, a live timer for the phase, total time on the image, and a meter comparing the build so far with the last build of the same image) with "Run #N" (elapsed, time left, entry progress bar, counts) while running; "Last run #N" when idle.
   - The phases are a numbered stepper, 1 Manifest, 2 Build, 3 Move, 4 Publish, joined by a line, so their order is visible (and spoken: "step 2 of 4"). Done is a filled circle, the current phase a blue ring with a bold label, a phase to come an empty circle. Phases the image did not need are "skipped" (dashed circle and line, label struck through, screen reader text), and a relink says "Already in CVMFS; updating the link for ...". With an older exporter every phase before the current one is drawn done.
   - During a publish (of an image, or at the end of the cleanup), under the steps: the stage, the time in it, "last output N s ago", for a build "about 12,300 of 48,000 items processed" with a bar, and the stages done with their durations. After 5 minutes without output it says it has been quiet, as information: garbage collection and catalog commits can be quiet for a long time, so silence alone raises no alarm (the usual "possibly stuck" threshold still applies). None of it is a live region.
   - During garbage collection the publish block is about the collection: the GC phase as its heading ("Garbage collection: marking unreferenced objects"), "phase 1 of 3", the time in this phase and in the whole collection, a time axis like the build's (the last full collection as a tick, the "possibly stuck" threshold at the end), when the last collection finished, and a short explanation: repository-wide CVMFS maintenance, not caused by this image, run on the first publish once the last successful collection is older than the lapse; restarting the sync throws away its progress. The time left in the run card says "until garbage collection finishes". With an older exporter (only `gc`, no `gc` object) the heading is "Garbage collection" and the rest of the block shows what the data has.
   - While processing changes, under the bar: "Processed 4,300 items in the last hour (about 72 a minute)" ("in the last 23 min" when the stage is younger), then "about 12 min left at this rate" when the size is known, counted down from the export. In stages that print nothing (GC included), with the I/O signal: "cvmfs_server read and wrote 1.2 GB in the last 10 min", with a small chip.
   - The bar (and the chip) get a slow moving stripe while the count (or the I/O) went up in the last 3 minutes by the page's clock, and stay still otherwise and while the data is stale. The trigger is recent movement, not a rate above some threshold: images range from a handful of items to 64,000 or more, so no fixed rate fits them all. Under `prefers-reduced-motion` there is no stripe and no animation; the text carries the meaning. The stripe is an attribute the clock updates, never a live region, and it keeps the bar's contrast in both themes.
   - The run card (and the last run card when idle) has one line, "Garbage collection: last finished 23h ago · next due in 1h · last took 3h 42m" (or "running now"), when the exporter sends `gc`.
   - History has "Publish time by stage" (last 7 days) when the exporter sends it.
6. "Up next" (grouped: the rest of the current wildcard, then later entries; when idle, "First up in the next run") and "Recently added to the list" with the time until each entry became available.
7. "Recently published": images built or linked into CVMFS, with build, publish and size.
8. "Failing images": last error under the name with its cause, how long it has failed and how many runs in a row, new failures first.
9. History: "Statistics" tiles with a 24 h / 7 d / 30 d switch, the two charts below, "Slowest publishes", "Rebuilt most often", "Recent runs" and "All recent checks". On phones these cards are disclosures, closed until opened.
   - "Slowest publishes" (last 7 days) is a bar list of `stats.slowest_publishes_7d`: the short image name, a "Linked" chip for a link (its bar takes the Linked colour of the charts), the publish time without garbage collection, and a quiet line with the item count, the compressed size and, when the publish ran a collection, "plus 3h 42m of garbage collection". The tooltip has the full name, the CVMFS path, when it was published and the total time. When a row has a collection, a note under the list says that the times leave it out. The rows take part in the search filter. With an older exporter (no `slowest_publishes_7d`) the card is "Slowest builds", as before.
10. Footer: refresh note, links (how to add an image, the image list, report a problem, the repository), a glossary of the terms, and where the data comes from.

**Charts.** Images published per day (stacked built and linked, today's partial bar lighter with a dashed outline) and median run duration per day (a line with gaps for days without runs and the latest value at its end). They are drawn by Chart.js 4.6.3 (MIT license) from `https://cdn.jsdelivr.net/npm/chart.js@4.6.3/dist/chart.umd.min.js`, the only resource the page loads from anywhere else. The script tag is pinned to that version, carries a Subresource Integrity hash (`integrity="sha384-..."`, `crossorigin="anonymous"`) and is `async`, placed after the page script, so it never delays the first render. A viewer's browser fetches it from `cdn.jsdelivr.net`, and refuses it if the bytes do not match the hash. Nothing is vendored: no Chart.js file is in the repository, and there is no build step or package manager.

- The page never waits for the library. Cards and tables render as soon as `status.json` arrives; each chart draws when Chart.js has loaded, which may be before or after the first data. If the script fails (network error, blocked host, integrity mismatch) or has not loaded after 10 seconds, each chart slot shows "Charts could not be loaded; the table below has the same numbers." and its "Show as table" opens by default (once; the reader can close it). If the script arrives later, the charts draw and the note goes away.
- Colours, fonts and sizes come from the page's CSS custom properties, read when a chart is drawn and again when the theme button or the OS light and dark setting changes, so the charts follow the theme without a reload. There is no animation.
- A refresh updates the existing chart instances in place (new data, `update('none')`). The chart moves with the card that holds it when the page rebuilds that card, so an open tooltip, an open table and the rest of the reader's state survive refreshes. A chart is only created on an attached canvas that has a width (a card that is closed in an engine that gives it none draws when it is opened).
- Tooltips are the page's own tooltip box, fed by Chart.js's hover search: the whole day under the pointer, no need to hit a bar or a point. A mouse shows it while hovering; a tap shows it and keeps it until a tap elsewhere, Escape or a scroll.
- Accessibility: each canvas has `role="img"` and an `aria-label` that summarises the data (totals, the busiest day; latest value and range). Each canvas is one Tab stop (`tabindex="0"`, with the page's focus ring). Tabbing in shows the tooltip for the last day; Left and Right move between days, Home and End jump to the first and last, and Escape or leaving the canvas closes the tooltip. The day is highlighted with `chart.setActiveElements` and shown by the same tooltip presenter that the mouse and a tap use; the tooltip text is also written to a visually hidden `role="status"` region next to the canvas, because the tooltip box itself is hidden from assistive technology. A refresh keeps the selected day (found again by its date) if it still exists. "Show as table" under each chart remains: a native disclosure with the same numbers for every day.

**Upgrading Chart.js.** Change the version in the script URL, recompute the hash from the npm package and put it in the `integrity` attribute:

```
npm pack chart.js@X.Y.Z && tar -xzf chart.js-X.Y.Z.tgz
openssl dgst -sha384 -binary package/dist/chart.umd.min.js | openssl base64 -A    # prefix the output with sha384-
```

then update `CHART_URL` and `CHART_INTEGRITY` in `tests/test_dashboard.py`. The static tests check the tag against those constants, and the CI step "Check the Chart.js integrity hash in the dashboard" (`.github/workflows/status-tests.yml`) downloads that version from the npm registry and fails if its hash is not the one in the page. A wrong hash would otherwise show up only as the table fallback. Look at the charts once in a browser after an upgrade: the options the page uses are the documented Chart.js 4 ones, but a major version needs a read of the migration notes.

All data is inserted with `textContent`, never as HTML (Chart.js draws on canvas from numbers and strings the page passes it). The page follows the OS light or dark setting and can be switched by hand.

**Fetching and polling.**

- Requests use `cache: 'no-cache'`, so the browser revalidates with the ETag and S3 can answer `304 Not Modified` when the object has not changed (section 6.4). Because `generated_at` changes on every export, each export uploads new bytes with a new ETag, so with exports every minute and polls every 30 seconds at most about half of the polls can get a `304`.
- New data is held back while updates are paused, and while the reader is reading: a text selection, or the pointer over a chart's plot area (not the rest of the card). A hold because of reading lasts at most 60 seconds; after that the data is shown anyway. A pause lasts until the reader resumes. Whenever data is held, the note next to the Pause button says so ("Updates paused, new data available" or "New data available") and is cleared when it is shown.
- A request is aborted after 20 seconds. Polling is a `setTimeout` chain, so a slow request never overlaps the next one.
- While the tab is hidden the page does not poll. When it becomes visible again it fetches at once if the last attempt was more than 30 seconds ago. The 1-second timer that drives the live clocks keeps running.
- A failure is classified as `timeout`, `http` (with the status code), `network` (no readable response: the host may be unreachable, or the server answered but its CORS rule does not allow this origin; the browser does not distinguish the two) or `invalid` (not JSON, or missing `schema`, `sync` or `stats`).

**Loading and error states.**

- Before the first data arrives the page shows skeleton cards in the shape of the first two grid rows, "Loading sync status from HOST", `aria-busy="true"` on `main`, and the pill "Loading". The shimmer is off under `prefers-reduced-motion`.
- If the first load fails, an error card gives one sentence per failure kind, the full data URL, the page's own origin (for checking against the CORS rule), a "Trying again in N s" countdown and a "Retry now" button. Only the heading ("Could not load the sync status") and the failure sentence are in a live region (`role="alert"`); the countdown and button are outside it, so screen readers do not re-announce it every second. A failure to display data that did arrive (a render failure) has its own sentence. The pill reads "No data".
- If a refresh fails after data was shown, the data stays and a banner names the failure kind. A separate banner appears when the data is more than 5 minutes old (the node or exporter may be down).

**Schema version skew.** The page deploys from `master`, while the exporter runs whatever version is installed on the node, so the two can disagree. The page supports `schema` 1. If it receives a larger number it still renders what it understands and shows a warning that the data uses a newer format and the page should be reloaded. The rule for changes: for a schema bump, first deploy a page that handles both the old and the new version, and only then upgrade the exporter. For added fields within a schema, upgrade the exporter first and only then deploy a page that depends on them; a page must keep working with the previous data.

### 6.3 Transport

`cvmfs-sync-status export`, run every minute by `cvmfs-singularity-sync-status.timer`:

1. Builds the snapshot and writes `status.json` atomically to `/var/lib/cvmfs-singularity-sync/public/`, together with `index.html`. The local copy stays uncompressed.
2. Uploads `status.json` with `Content-Type: application/json; charset=utf-8` and `Cache-Control: no-cache, max-age=0`. By default it is gzip-compressed with `Content-Encoding: gzip` (`--gzip` / `--no-gzip`, `STATUS_S3_GZIP`; compression uses `mtime=0` (through `gzip.GzipFile`, since `gzip.compress` takes `mtime` only from Python 3.8), so a given JSON always compresses to the same bytes, but `generated_at` changes on every export, so every upload is new content). `index.html` (with `max-age=300`) is uploaded only when it has changed, and not at all with `--no-dashboard-upload` (`STATUS_S3_UPLOAD_DASHBOARD=0`), which is the setting once the page is served from GitHub Pages. While dashboard upload is off, the exporter forgets its upload record, so switching it back on uploads `index.html` again.
3. Prunes the database once a day.

Configuration comes from `/etc/cvmfs-singularity-sync/status-s3.env` (see `status-s3.env.example`): `STATUS_S3_BUCKET`, `STATUS_S3_PREFIX`, `STATUS_S3_ENDPOINT` (for S3-compatible stores such as Ceph RGW or MinIO), `STATUS_S3_REGION`, optional `STATUS_S3_ACL`, `STATUS_S3_GZIP`, `STATUS_S3_UPLOAD_DASHBOARD`, and the standard `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`. The two boolean variables accept `0`, `false` or `no` to disable; an unrecognised value is an error. boto3's default CRC32 request checksums are switched to "when required", because some S3-compatible stores reject them. If the upload fails, the local files are still written and the unit exits non-zero, so the failure is visible in `systemctl` and the journal.

**Hosting option A: GitHub Pages for the page, S3 for the data (recommended).**

- `.github/workflows/status-pages.yml` ("Status dashboard (GitHub Pages)") runs on pushes to `master` that touch `status/index.html`, `status/build_pages.py` or the workflow, and on manual dispatch. It runs `status/build_pages.py --data-url "$STATUS_JSON_URL"`, which copies the page to `_site/index.html` with the meta tag's `content` set to the HTML-escaped URL, then uploads `_site` as the Pages artifact and deploys it. The script requires an absolute `https://` URL (`--allow-http` exists for local testing only) and fails if the meta tag is missing or appears more than once.
- The URL comes from the repository variable `STATUS_JSON_URL`, passed to the script through `env:`, never interpolated into the shell command. If the variable is empty, the workflow succeeds, prints a notice, and skips the build and deploy.
- Permissions: `contents: read` at the top level, `pages: read` on the build job (`configure-pages` reads the Pages site settings), and `pages: write` and `id-token: write` on the deploy job only; deployments are serialised by the `pages` concurrency group without cancelling a running deploy.
- The browser reads `status.json` cross-origin, so the bucket needs a CORS rule. `status-s3-cors.json` allows `GET` and `HEAD` from `https://osg-htc.org`, with `AllowedHeaders: ["*"]`, `ExposeHeaders: ["ETag"]` and `MaxAgeSeconds: 3600`. Only the origin and the `GET`/`HEAD` methods matter here: the page makes a plain cross-origin `GET`, the browser's HTTP cache adds `If-None-Match` itself, and that triggers no preflight. S3 evaluates `AllowedHeaders` and `MaxAgeSeconds` only on a preflight, so those two fields (and `ExposeHeaders`) are harmless extras. Apply it with `aws s3api put-bucket-cors --bucket BUCKET --cors-configuration file://status-s3-cors.json`. For a non-AWS store, use its equivalent. The origin must be the real Pages origin, which differs from the default when the organisation uses a custom Pages domain: after enabling Pages, read the URL on the repository's Pages settings page and use its scheme and host (no path, no trailing slash). The page's own origin is also printed in the first-load error card, which helps when the rule is wrong.
- The bucket still needs anonymous read on `status.json`, as in the policy below. The Pages site is public, so `status.json` is public either way; see the sanitising notes in section 5.

**Hosting option B: S3 only.** Leave the meta tag at its default, leave `STATUS_S3_UPLOAD_DASHBOARD` enabled, and the exporter uploads `index.html` next to `status.json`. Page and data share an origin, so no CORS rule is needed. The dashboard is at `https://<endpoint>/<bucket>/<prefix>/index.html`, or wherever the bucket's website or CDN endpoint points. This is the zero-setup fallback.

Anonymous read, for either option:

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

The upload credentials need only `s3:PutObject` on that prefix.

Not used for live status, and why:

- **OSDF/Pelican** caches objects by name, so an overwritten `status.json` would be served stale.
- **The CVMFS repository itself** only changes at publish time and takes minutes to propagate.

### 6.4 Size and transfer cost

`status.json` measured on the 30-day demo data set (958 runs, 588 list entries):

| State | Raw | gzip -9 |
|---|---|---|
| running | 25.2 KB | 5.1 KB |
| idle | 23.4 KB | 4.5 KB |
| stuck | 25.2 KB | 5.1 KB |

The largest sections are `recent_changes` (7.3 KB), `stats` (5.4 KB), `recent` (5.4 KB), `runs` (4.0 KB) and `failing` (2.8 KB). Every list is capped (25 recent, 10 next, 15 runs, 20 failing, 30 days) and error strings are cut to 200 characters, so the file does not grow with history. A pessimistic worst case (every capped list full, every error at 200 characters) is about 40 KB raw, about 8 KB gzipped, which downloads in well under a second on any connection.

What a viewer downloads:

| File | Raw | gzip | When |
|---|---|---|---|
| `index.html` (page, styles and script) | 156 KB | 45 KB | on a visit; GitHub Pages serves it gzipped and revalidates it |
| Chart.js 4.6.3 (`chart.umd.min.js`, from jsDelivr) | 222 KB | about 75 KB | the first visit; the browser caches it, because the URL names one immutable version |
| `status.json` | about 25 KB | about 5 KB | every 30 seconds while the tab is visible (a `304` when unchanged) |
| `entries.json` | 369 KB (588 entries) | 34 KB | the first time someone searches; cached for 5 minutes |

The page was 140 KB raw and 39 KB gzipped before the charts moved to Chart.js; the hand-written chart code it replaced is gone, so the page grew by about 8 KB raw and 3 KB gzipped for the new chart setup. A first visit is therefore about 120 KB gzipped (page, Chart.js and the first `status.json`); a repeat visit costs the page revalidation and the polls. The page does not wait for Chart.js, so on a slow connection the cards and tables appear first and the charts follow.

So file size does not justify a loading state. The loading skeleton and the first-load error state exist because the first request now goes to a different host, and the likely failures (CORS rule missing or wrong origin, bucket unreachable, wrong URL configured) would otherwise leave the page blank. They are for cross-origin failures, not for size.

One open tab polling every 30 seconds would fetch about 72 MB per day uncompressed. Three measures cut that: gzip on upload (about 5x smaller), conditional requests that return `304` with no body when the object has not changed since the last poll (at most about half of the polls, since each export writes a new object), and no polling while the tab is hidden.

## 7. Deployment

1. Install `boto3` for the exporter (`requirements.txt`). The production node runs the sync and the exporter with Python 3.6 (boto3 1.23.10, the last release for 3.6, and SQLite 3.26), so the recorder and the exporter must stay 3.6-compatible: no `subprocess.run(capture_output=...)`, no `gzip.compress(mtime=...)` (use `gzip_bytes()`), no walrus operator. The tests avoid these too, so the suite can be run on the node.
2. Add `--status-db /var/lib/cvmfs-singularity-sync/status.sqlite` and `StateDirectory=cvmfs-singularity-sync` to the sync service (done in `cvmfs-singularity-sync.service`).
3. Create the bucket, the public-read policy, and credentials limited to `PutObject` on the prefix.
4. Install `/etc/cvmfs-singularity-sync/status-s3.env` (mode 0600, owned by the service user).
5. Install and enable `cvmfs-singularity-sync-status.service` and `.timer`.
6. Check with `cvmfs-sync-status show` on the node, and `systemctl status cvmfs-singularity-sync-status` for upload errors.

One-time steps for GitHub Pages hosting (option A), once the workflow is merged:

1. Repository Settings, Pages: set the source to "GitHub Actions". Pages is not enabled for this repository by default.
2. Repository Settings, Secrets and variables, Actions, Variables: set `STATUS_JSON_URL` to the public `https` URL of `status.json`.
3. Apply `status-s3-cors.json` to the bucket, with the origin set to the real Pages origin (the URL shown on the Pages settings page).
4. Run the "Status dashboard (GitHub Pages)" workflow once (Actions tab, "Run workflow"), or push a change to `status/index.html`, `status/build_pages.py` or the workflow file (the workflow's path filter covers only those).
5. Open the Pages URL and check that data appears. If the first-load error card shows, compare the origin it prints with the bucket's CORS rule.
6. Only then, on the sync node, set `STATUS_S3_UPLOAD_DASHBOARD=0` in `/etc/cvmfs-singularity-sync/status-s3.env` (it is commented out in `status-s3.env.example`, so the default keeps uploading `index.html`).
7. Delete the old page from the bucket: `aws s3 rm s3://BUCKET/PREFIX/index.html` (omit `PREFIX/` if no prefix is used). Otherwise it stays there frozen at its last version and keeps being served.

Upgrade order: for a schema bump, deploy a page that handles both versions first, then upgrade the exporter; when a change only adds fields, upgrade the exporter before the page that uses them (section 6.2, schema version skew).

For the publish stages (database schema 2; `status.json` stays schema 1): install the new `sync_status.py`, `cvmfs-singularity-sync` and `cvmfs-sync-status` on the node together. The first writer to connect adds the columns; a run that was already going keeps writing the old columns only, and the new fields appear from the next run. Then merge the page.

For the garbage collection display: install the new `sync_status.py`, `cvmfs-singularity-sync` and `cvmfs-sync-status`, and publish the new page (GitHub Pages: merge; S3: the exporter uploads it when it changes). The exporter picks up the new files on its next minute; the sync keeps its old code until its next run, and until then a running collection shows as one `gc` stage. Do not restart the sync to pick up the code while `pgrep -af 'swissknife.* gc'` shows a collection: let the run finish. The exporter (`User=bbockelm`) must be able to read `server.conf` and the repository's `.cvmfs_status.json` (both are normally world-readable); if it cannot, the GC fields that depend on them are left out.

For "Slowest publishes": install the new `sync_status.py` and `cvmfs-sync-status` (only the exporter reads the new field; the sync needs no restart), then merge the page. Either order works: the new page shows "Slowest builds" until `stats.slowest_publishes_7d` arrives, and an older page ignores the field.

Security summary: no listening sockets on the sync node; S3 credentials live only in the exporter's environment file; viewers get static files with no API or query parameters, and the data URL is fixed at build time (no query-string override); the CORS rule allows read-only methods from one origin; the workflow gets the URL through `env:` and has minimal permissions; published fields are an allow-list with error text scrubbed.

## 8. Trying it locally

```
python3 status/demo_data.py --db /tmp/demo.sqlite --state running   # or idle, stuck, publish, build-publish, cleanup
./cvmfs-sync-status --db /tmp/demo.sqlite show
./cvmfs-sync-status --db /tmp/demo.sqlite export --out /tmp/public --no-prune
python3 -m http.server -d /tmp/public 8000                         # open http://localhost:8000/
```

This is the S3-only layout: the page finds `status.json` next to itself. To try the cross-origin setup, point the exporter at a local S3 server (for example moto, via `STATUS_S3_ENDPOINT`) with a CORS rule that includes the local origin, export with `--no-dashboard-upload`, then build and serve the page:

```
python3 status/build_pages.py --allow-http --data-url http://127.0.0.1:5055/BUCKET/PREFIX/status.json --out /tmp/site
python3 -m http.server -d /tmp/site 8000
```

For progress over time, use `slow` (processing for over 2 hours, still moving), `quiet` (the count and the output stopped 40 minutes ago: possibly stuck) or `gc-io` (GC past its threshold, moving by its I/O).

For garbage collection, use one of the states `gc-marking`, `gc-first` (none completed on record), `gc-sweeping`, `gc-stuck` or `gc-old` (one `gc` stage, as older code records it), and `--gc-dir DIR` to also write a `server.conf` and `.cvmfs_status.json` for the exporter:

```
python3 status/demo_data.py --db /tmp/gc.sqlite --state gc-marking --gc-dir /tmp/gc
./cvmfs-sync-status --db /tmp/gc.sqlite --no-liveness --server-conf /tmp/gc/server.conf export --out /tmp/public --no-prune
```

`demo_data.py` replays 30 days of simulated runs through the real recorder API, using names from `docker_images.txt`. All of its data is simulated. In every state the last week has a few slow publishes for the "Slowest publishes" card: a build whose publish took far longer than the build, two links with long publishes, and a build whose publish also ran a garbage collection (except in `gc-first`, which has no collection on record).

Tests: `python3 -m unittest discover -s tests -v` (needs `requests furl sqlitedict` for the sync integration test and `boto3 moto` for the S3 tests; each is skipped if missing; the dashboard tests need Node). CI runs them in `.github/workflows/status-tests.yml`, which also checks that the Chart.js integrity hash in the page matches the package on the npm registry (section 6.2).

## 9. Alternatives considered

| Alternative | Why not |
|---|---|
| Parse journald logs instead of instrumenting | No change to the sync, but couples the dashboard to free-form `print()` text, can't see "what's next" without re-deriving the queue, and handles retries badly. Could still backfill build times from the `singularity build ... seconds=` lines. |
| A web app on the node | Needs an inbound listener, which is what we wanted to avoid. |
| Prometheus only | Good for alerting, poor at "which image" and "last N images" (high-cardinality labels). A textfile-collector add-on remains possible. |
| Upload from the sync process | Puts network I/O and credentials in the sync, and nothing reports when the sync is hung or dead. |
| GitHub Pages or a git branch as transport for the data | Pages build limits and `raw.githubusercontent.com` caching make it laggy, and it would need a write credential on the internal node. (Pages is used only for the static page, which changes rarely.) |
| Page and data both in S3 only | Still supported (option B), but it ties the page to the bucket and needs a manual upload of each page change. |

## 10. Open questions

1. Which S3 provider and bucket, and should the data be fully public or behind the provider's access controls? (Pages hosting assumes a public `status.json`.)
2. Is `node_exporter` (or another collector) on the sync node, for alerts such as "no completed run in 6 hours" or "possibly stuck"?
3. Are 3 days of per-check rows and one year of builds and failures the right retention windows?
