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
  pushes `status.json` to an S3 bucket, gzip-compressed by default.
- The dashboard page (`status/index.html`) is published to GitHub Pages by the
  "Status dashboard (GitHub Pages)" workflow and fetches `status.json` from the bucket.
  This needs the repository variable `STATUS_JSON_URL` and a CORS rule on the bucket
  (`status-s3-cors.json`). Set `STATUS_S3_UPLOAD_DASHBOARD=0` on the node in this setup.
- Without Pages, leave the defaults and the exporter uploads the page to the bucket too.

See [docs/status-interface-design.md](docs/status-interface-design.md) for the design and the
one-time setup steps.
