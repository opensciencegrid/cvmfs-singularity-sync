## CVMFS Singularly Image Repository

To add images to the repository for use on OSG, follow the instructions on the
documentation pages below:

 - [Containers Overview](https://portal.osg-htc.org/documentation/htc_workloads/using_software/containers-singularity/)
 - [Containers - Docker](https://portal.osg-htc.org/documentation/htc_workloads/using_software/containers-docker/)

## Monitoring the sync

The sync can record its progress (current image, what's next, recent images, timings and
statistics) to a local SQLite database with `--status-db`. Read it on the node with
`./cvmfs-sync-status`, or publish a read-only dashboard:

- `./cvmfs-sync-status export` (run every minute by `cvmfs-singularity-sync-status.timer`)
  pushes `status.json` and `entries.json` (the image lookup behind the page's search field) to an S3 bucket, gzip-compressed by default.
- The dashboard page (`status/index.html`) is published to GitHub Pages by the
  "Status dashboard (GitHub Pages)" workflow and fetches `status.json` from the bucket.
  This needs the repository variable `STATUS_JSON_URL` and a CORS rule on the bucket
  (`status-s3-cors.json`). Once the Pages site is live, set `STATUS_S3_UPLOAD_DASHBOARD=0` on the
  node and delete the old copy of the page from the bucket, which would otherwise stay there
  frozen at its last version and keep being served:
  `aws s3 rm s3://BUCKET/PREFIX/index.html` (omit `PREFIX/` if you use no prefix).
- Without Pages, leave the defaults and the exporter uploads the page to the bucket too.

The dashboard's two charts use [Chart.js](https://www.chartjs.org/) 4.6.3 (MIT license), loaded
by the viewer's browser from `cdn.jsdelivr.net`, pinned to that version and protected by a
Subresource Integrity hash. Nothing is vendored in this repository and there is no build step. If
the script cannot be loaded, the page shows each chart's table instead. To upgrade, change the
version in the script URL in `status/index.html`, recompute the hash with
`openssl dgst -sha384 -binary chart.umd.min.js | openssl base64 -A` on the `dist/chart.umd.min.js`
of the npm package, and update the constants in `tests/test_dashboard.py`; CI and the Pages build
run `status/check_chartjs_sri.sh`, which fails if the hash is wrong.
The page is about 156 KB (45 KB gzipped) plus about 75 KB gzipped for Chart.js, which the browser
caches.

See [docs/status-interface-design.md](docs/status-interface-design.md) for the design and the
one-time setup steps.
