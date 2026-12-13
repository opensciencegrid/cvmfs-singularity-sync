# Plan: serve the status dashboard from GitHub Pages, data from S3

Status: in progress. Follows `docs/status-interface-design.md` (implemented in commit `ed7cbea`).

## 1. Goal

Today `cvmfs-sync-status export` uploads both `index.html` and `status.json` to S3 and the page fetches `status.json` from its own directory. The new arrangement:

- The page (`status/index.html`) is published by GitHub Actions to GitHub Pages, for example `https://opensciencegrid.github.io/cvmfs-singularity-sync/`.
- The browser fetches `status.json` directly from the S3 bucket, which is a different origin, so the bucket needs a CORS rule.
- The sync node keeps pushing only `status.json` to S3. Nothing changes about the node's network exposure.

S3-only hosting (page and data in the bucket) must keep working, because it is the zero-setup fallback and what the local demo uses.

## 2. Facts that drive the design

**Size of `status.json`.** Measured on the 30-day demo data set (958 runs, 588 list entries):

| State | Raw | gzip -9 |
|---|---|---|
| running | 24.8 KB | 5.0 KB |
| idle | 22.5 KB | 4.4 KB |
| stuck | 24.8 KB | 5.0 KB |

Largest sections: `recent_changes` 6.8 KB, `recent` 5.1 KB, `stats` 4.8 KB, `runs` 3.3 KB, `failing` 2.7 KB. Every list is capped (25 recent, 10 next, 15 runs, 20 failing, 30 days) and error strings are cut to 200 characters, so the file does not grow with history. A pessimistic worst case (every capped list full, every error at 200 characters) is about 40 KB raw, about 8 KB gzipped. That downloads in well under a second on any connection.

**Conclusion on a loading state:** size alone does not need one, but GitHub Pages hosting does. The first request now goes to another host, and the likely failures (CORS rule missing, bucket unreachable, wrong URL configured) leave the page blank today. So: a light loading skeleton, and a clear first-load error state that names the cause.

**Transfer cost.** One open tab polls every 30 seconds. Uncompressed that is about 72 MB per tab per day. Three cheap measures cut this a lot: gzip on upload (5x), conditional requests that can return 304 when the object has not changed (at most about half of the polls, because `generated_at` changes on every export), and no polling while the tab is hidden.

**Version skew.** The page now deploys from `master` while the exporter runs whatever version is installed on the node. The page must cope with a `schema` number it does not know.

**GitHub Pages is not enabled** for this repository (`has_pages: false`). A repository admin must enable it once (section 6).

## 3. Contracts between workstreams

These are fixed so the three workstreams can run in parallel.

### 3.1 Data URL in the page

`status/index.html` gets, in `<head>`:

```html
<meta name="cvmfs-sync-status-url" content="status.json">
```

The script resolves it against the page URL: `new URL(meta.content || 'status.json', location.href)`. The default `status.json` keeps S3-only hosting and the local demo working. There is no query-string override, so nobody can craft a link that shows other data under the project's domain.

### 3.2 Pages build script

`status/build_pages.py --data-url URL [--source PATH] [--out DIR] [--allow-http]` copies the page to `DIR/index.html` (default `_site`) with the meta tag's `content` replaced by the HTML-escaped URL. It requires an absolute `https://` URL unless `--allow-http` is given (local testing only), and fails if the meta tag is missing or present more than once.

### 3.3 Exporter options

| Option | Environment variable | Default | Effect |
|---|---|---|---|
| `--gzip` / `--no-gzip` | `STATUS_S3_GZIP` (`0`, `false`, `no` disable) | on | Upload `status.json` gzip-compressed with `Content-Encoding: gzip`. The local file stays plain. |
| `--no-dashboard-upload` | `STATUS_S3_UPLOAD_DASHBOARD` (`0`, `false`, `no` disable) | upload | Skip uploading `index.html` when the page is served from GitHub Pages. |

`Content-Type` stays `application/json; charset=utf-8` and `Cache-Control` stays `no-cache, max-age=0`.

### 3.4 Bucket CORS rule

New file `status-s3-cors.json`, applied once with `aws s3api put-bucket-cors --bucket BUCKET --cors-configuration file://status-s3-cors.json`:

```json
{
  "CORSRules": [
    {
      "AllowedOrigins": ["https://opensciencegrid.github.io"],
      "AllowedMethods": ["GET", "HEAD"],
      "AllowedHeaders": ["*"],
      "ExposeHeaders": ["ETag"],
      "MaxAgeSeconds": 3600
    }
  ]
}
```

The origin must match the real Pages origin, which can differ if the organisation has a custom Pages domain. Confirm it after enabling Pages (section 6).

## 4. Workstreams

Shared rules for every workstream:

- Edit only the files your workstream owns. Do not run git commands that change state (no `add`, `commit`, `stash`, `checkout`, `reset`).
- No em dashes or en dashes (U+2014, U+2013) in any file or message.
- Dashboard code inserts data with `textContent` only, never `innerHTML`. `sync_status.py` stays standard library only.
- Python with all dependencies: `/tmp/claude-0/s/558250600229/scratchpad/venv/bin/python`. Full test run: `$VENV -W ignore::SyntaxWarning -m unittest discover -s tests` from the repository root. Everything must pass before you report.
- Playwright and Chromium are preinstalled (`require('playwright')`); do not install them. A moto S3 server is already running on `127.0.0.1:5055` for the lead's demo; do not start or stop it. Tests use moto's `mock_aws` instead.
- Report: files changed, test results, anything not done or uncertain.

### Workstream A: dashboard loading, errors and polling

Owns: `status/index.html`, new `tests/test_dashboard.py`.

1. Add the meta tag from 3.1 and resolve `DATA_URL` from it.
2. Fetching:
   - `fetch(DATA_URL, { cache: 'no-cache', signal })`, so the browser revalidates with the ETag and S3 can answer 304.
   - Abort after 20 seconds with an `AbortController`.
   - Classify failures as `timeout`, `http` (with the status code), `network` (fetch rejected: unreachable host or CORS) or `invalid` (bad JSON, or missing `schema`, `sync` or `stats`).
3. Polling:
   - Replace `setInterval(load, ...)` with a `setTimeout` chain, so a slow request never overlaps the next one.
   - While `document.hidden`, do not poll. On `visibilitychange` to visible, fetch at once if the last attempt was more than 30 seconds ago.
   - The 1-second `tick` keeps running for the live timers.
4. Loading state, before the first data arrives:
   - Replace the current "Loading status" card with skeleton cards shaped like the first two grid rows (span-8 + span-4, span-4 + span-8).
   - The first card says "Loading sync status from HOST".
   - Set `aria-busy="true"` on `main`, and clear it on render.
   - Use a gentle shimmer, off under `prefers-reduced-motion`.
   - The header pill reads "Loading".
5. First-load failure, with no data yet:
   - An error card with `role="alert"`, titled "Could not load the sync status".
   - One sentence per failure kind. For `network`, say the host may be unreachable or its CORS rule may not allow this page's origin, and print `location.origin`.
   - Show the full data URL in monospace, a live "Trying again in N s" countdown, and a "Retry now" button.
   - The header pill reads "Unavailable", with the critical dot.
6. Refresh failure after data was shown: keep the data. The existing banner names the failure kind in a few words. The stale banner stays as is.
7. Schema: `SUPPORTED_SCHEMA = 1`. If `snap.schema` is a larger number, render anyway and show a warning banner: the data uses a newer format than this page understands, so reload the page.
8. Footer: add "Data from HOST".
9. `tests/test_dashboard.py`, using the standard library and Node only (no browser in CI). Check that:
   - the script still passes `node --check`;
   - exactly one `cvmfs-sync-status-url` meta tag exists, with default `status.json`;
   - the page contains no `innerHTML`, no `setInterval(load`, and no em or en dashes;
   - the strings for each failure kind exist.
10. Check it in a real browser before reporting:
    - Serve the page with a static `status.json` (for example `python3 -m http.server` in a temporary copy).
    - With Playwright, confirm the loaded, loading (delay the route 3 s) and error (abort the route, and return 404) states render without console errors.
    - Put screenshots at device scale 1 in `/tmp/claude-0/s/558250600229/scratchpad/agent-a/`.

### Workstream B: exporter and bucket setup

Owns: `cvmfs-sync-status`, `status-s3.env.example`, new `status-s3-cors.json`, `tests/test_sync_status.py`.

1. Implement the two options in 3.3. When gzip is on, use `gzip.compress(data, mtime=0)` so a given JSON always compresses to the same bytes (every export still has new content, because `generated_at` changes). Keep the existing behaviour:
   - atomic local write;
   - `index.html` uploaded only when changed (but never with `--no-dashboard-upload`);
   - daily prune;
   - exit code 1 on S3 failure with local files still written.
2. Parse the boolean environment variables in one helper. Unknown values are an error with a clear message.
3. `status-s3.env.example`: document both variables. Leave `STATUS_S3_UPLOAD_DASHBOARD=0` commented out, with a note to set it to 0 once the Pages site is live and the bucket has `status-s3-cors.json`.
4. Add `status-s3-cors.json` exactly as in 3.4.
5. Tests in `CliTest` with `mock_aws`:
   - by default the object has `ContentEncoding == 'gzip'` and decompresses to the local file's bytes;
   - `--no-gzip` and `STATUS_S3_GZIP=0` give plain bytes with no encoding;
   - `--no-dashboard-upload` and the environment variable leave no `index.html` key;
   - the default still uploads `index.html`;
   - a bad boolean value fails clearly;
   - `status-s3-cors.json` parses and allows `GET` from `https://opensciencegrid.github.io`.

### Workstream C: Pages build, workflow and docs

Owns: new `status/build_pages.py`, new `tests/test_build_pages.py`, new `.github/workflows/status-pages.yml`, `.github/workflows/status-tests.yml`, `docs/status-interface-design.md`, `README.md`.

1. `status/build_pages.py` per 3.2, standard library only, with clear errors and non-zero exit codes.
2. `tests/test_build_pages.py`. Check that it:
   - injects the URL;
   - HTML-escapes quotes and ampersands;
   - rejects `http://` without `--allow-http`, and rejects relative URLs;
   - fails on a missing or duplicate meta tag;
   - leaves the rest of the page byte-for-byte unchanged.
3. `.github/workflows/status-pages.yml`, named "Status dashboard (GitHub Pages)":
   - Trigger on push to `master` touching `status/index.html`, `status/build_pages.py` or the workflow itself, plus `workflow_dispatch`.
   - Permissions: `contents: read` at the top level, `pages: read` on the build job, `pages: write` and `id-token: write` on the deploy job only. Concurrency group `pages`, with `cancel-in-progress: false`.
   - Build job: check out; if `vars.STATUS_JSON_URL` is empty, emit a `::notice::` and skip the remaining steps (the run must succeed, not fail); otherwise run the build script. Pass the variable through `env:`, never by expanding `${{ }}` inside `run:`. Then upload the Pages artifact.
   - Deploy job: environment `github-pages`, using the deploy action.
   - Look up the current major versions of `actions/checkout`, `actions/configure-pages`, `actions/upload-pages-artifact` and `actions/deploy-pages` with Context7. If that fails, use `@v4`, `@v5`, `@v3` and `@v4` and say so in your report.
4. `.github/workflows/status-tests.yml`: add the new paths (`status/**`, `tests/**`, `status-s3-cors.json`) to the triggers if missing.
5. Docs. `docs/status-interface-design.md`:
   - rewrite the transport and presentation sections for GitHub Pages plus S3 data;
   - cover the CORS rule and origin check, gzip and 304 caching, no polling while hidden, the size table from section 2, and the loading and error states;
   - describe the schema version-skew rule (the page warns on a newer schema; for a schema bump, deploy a page that handles both versions first, then upgrade the exporter);
   - keep S3-only hosting as an alternative;
   - add the one-time admin steps from section 6.

   `README.md` "Monitoring the sync": short and current. Describe Workstreams A and B by the contracts in section 3; do not wait for their code.

## 5. Lead verification after A, B and C

1. The full test suite passes.
2. Cross-origin demo:
   - apply `status-s3-cors.json` (with the local origin added) to the moto bucket;
   - export with gzip and `--no-dashboard-upload`;
   - build the page with `build_pages.py --allow-http --data-url http://127.0.0.1:5055/cvmfs-sync-status/running/status.json`;
   - serve `_site` on `127.0.0.1:8000`;
   - screenshot the loaded, loading and error states (the error case is a bucket without CORS).
3. `curl -sI` shows `Content-Encoding: gzip` on `status.json`. A repeat request with `If-None-Match` gets 304, if the S3 implementation supports it.

## 6. Review and finish

1. An independent review of the diff from `ed7cbea` for correctness and security bugs, reported as a ranked list, with no edits by the reviewer.
2. Fix the accepted findings, then rerun the tests and the demo.
3. Commit and push to `claude/admiring-albattani-uwvsgq`. No pull request unless asked.

One-time admin steps once merged:

1. Repository Settings, Pages: set the source to "GitHub Actions".
2. Repository Settings, Secrets and variables, Actions, Variables: set `STATUS_JSON_URL` to the public `https` URL of `status.json`.
3. Apply `status-s3-cors.json` to the bucket, with the origin set to the real Pages origin (check the URL shown on the Pages settings page).
4. Run the "Status dashboard (GitHub Pages)" workflow once from the Actions tab, or push a change to `status/index.html`, `status/build_pages.py` or the workflow file (the path filter covers only those).
5. Once the Pages site is live, set `STATUS_S3_UPLOAD_DASHBOARD=0` in `/etc/cvmfs-singularity-sync/status-s3.env`, and delete the old page from the bucket (`aws s3 rm s3://BUCKET/PREFIX/index.html`), since it would otherwise stay there frozen and keep being served.
