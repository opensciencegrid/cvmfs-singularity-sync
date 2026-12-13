## CVMFS Singularly Image Repository

To add images to the repository for use on OSG, follow the instructions on the
documentation pages below:

 - [Containers Overview](https://portal.osg-htc.org/documentation/htc_workloads/using_software/containers-singularity/)
 - [Containers - Docker](https://portal.osg-htc.org/documentation/htc_workloads/using_software/containers-docker/)

## Monitoring the sync

The sync can record its progress (current image, what's next, recent images, timings and
statistics) to a local SQLite database with `--status-db`. Read it on the node with
`./cvmfs-sync-status`, or publish a read-only dashboard to an S3 bucket with
`./cvmfs-sync-status export` (run every minute by `cvmfs-singularity-sync-status.timer`).
See [docs/status-interface-design.md](docs/status-interface-design.md).
