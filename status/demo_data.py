#!/usr/bin/env python3
"""
Generate a realistic status database for dashboard development and demos.

It replays weeks of simulated sync runs through the real StatusRecorder API,
calling it the same way cvmfs-singularity-sync does, with a simulated clock.
The timeline is then shifted so that "now" is the real current time.

    python3 status/demo_data.py --db /tmp/demo.sqlite --state running
    python3 status/demo_data.py --db /tmp/demo.sqlite --state publish   # a relink publishing

States: running (an image mid-build), idle, stuck (a build far past its threshold), publish (a
relink whose publish is in garbage collection), build-publish (a build whose publish is
processing changes) and cleanup (the publish at the end of a run).  In every state the last week
has a few slow publishes: one much slower than its build, links with long publishes, and one that
also ran a garbage collection.
    ./cvmfs-sync-status --db /tmp/demo.sqlite --no-liveness show

All data is simulated; image names come from docker_images.txt.
"""

import argparse
import math
import os
import random
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import sync_status  # noqa: E402

DAY = 86400
# The current image's publish is in automatic garbage collection (daily, hours long):
#   gc-marking   marking, with earlier collections on record
#   gc-first     marking for 3.5 hours with none on record (as after a restart killed the last one)
#   gc-sweeping  sweeping, after hours of marking
#   gc-stuck     marking for longer than twice the last collection
#   gc-old       a sync that runs older code: one gc stage for the whole collection
#   gc-io        marking for longer than twice the last collection, but its I/O keeps going up:
#                slow, not stuck
GC_STATES = ('gc-marking', 'gc-first', 'gc-sweeping', 'gc-stuck', 'gc-old', 'gc-io')
# A build whose publish has been processing changes for more than 2 hours (the threshold):
#   slow   the item count still goes up (about 72 a minute): slower than usual, still moving
#   quiet  the count and the output stopped 40 minutes ago: possibly stuck
PROGRESS_STATES = ('slow', 'quiet')
MUTABLE_TAGS = {'latest', 'stable', 'testing', 'unstable', 'devel', 'nightly', 'main',
                'master', 'dev', 'edge', 'base', 'latest-base'}
SOURCE = 'https://raw.githubusercontent.com/opensciencegrid/cvmfs-singularity-sync/master/docker_images.txt'


class Clock(object):
    def __init__(self, t):
        self.t = float(t)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += max(0.0, seconds)


def parse_image(image):
    """Same rules as parse_image() in cvmfs-singularity-sync."""
    registry = 'registry.hub.docker.com'
    parts = image.split('/')
    if len(parts) == 2:
        namespace, rest = parts
    elif len(parts) > 2:
        registry, namespace, rest = parts[0], parts[1], '/'.join(parts[2:])
    else:
        namespace, rest = 'library', parts[0]
    if ':' in rest:
        repo, tag = rest.split(':', 1)
    else:
        repo, tag = rest, 'latest'
    return registry, namespace, repo, tag


def make_tags(rng, count):
    style = rng.random()
    tags = []
    if style < 0.45:
        major, minor, patch = rng.randint(0, 3), rng.randint(0, 9), 0
        for _ in range(count):
            tags.append('v%d.%d.%d' % (major, minor, patch))
            if rng.random() < 0.6:
                patch += 1
            else:
                minor, patch = minor + 1, 0
    elif style < 0.75:
        year, month = rng.choice([2021, 2022, 2023]), rng.randint(1, 12)
        for _ in range(count):
            tags.append('%d.%02d' % (year, month))
            month += rng.randint(1, 3)
            if month > 12:
                year, month = year + 1, month - 12
    else:
        base = rng.choice(['cuda11.8', 'cuda12.1', 'cpu', 'el8', 'el9', 'py3.10', 'py3.11'])
        for i in range(count):
            tags.append('%d.%d-%s' % (1 + i // 6, i % 6, base))
    if rng.random() < 0.6:
        tags.append('latest')
    return tags


class Simulator(object):
    def __init__(self, entries, seed):
        self.rng = random.Random(seed)
        self.entries = entries
        self.tags = {}
        for entry in entries:
            registry, namespace, repo, tag = parse_image(entry)
            if '*' in tag:
                count = max(1, min(60, int(self.rng.lognormvariate(math.log(5), 0.9))))
                self.tags[entry] = make_tags(self.rng, count)
        plain = [e for e in entries if '*' not in e]
        picks = self.rng.sample(plain, 8)
        errors = [
            "HTTPError: 404 Client Error: Not Found for url: https://{reg}/v2/{path}/manifests/{tag}",
            "HTTPError: 401 Client Error: Unauthorized for url: https://{reg}/v2/{path}/manifests/{tag}?scope=pull",
            "KeyError: 'docker-content-digest'",
            "HTTPError: 404 Client Error: Not Found for url: https://{reg}/v2/{path}/manifests/{tag}",
            "CalledProcessError: Command '['singularity', '--silent', 'build']' returned non-zero exit status 255.",
            "HTTPError: 403 Client Error: Forbidden for url: https://{reg}/v2/{path}/manifests/{tag}",
        ]
        # Images that fail every run, and one that started failing recently.
        self.persistent = {}
        for entry, err in zip(picks[:6], errors):
            registry, namespace, repo, tag = parse_image(entry)
            reg = 'registry-1.docker.io' if registry == 'registry.hub.docker.com' else registry
            self.persistent[self.full(entry, tag)] = err.format(reg=reg, path='%s/%s' % (namespace, repo), tag=tag)
        registry, namespace, repo, tag = parse_image(picks[6])
        self.recent_failure = (self.full(picks[6], tag),
                               "ConnectionError: HTTPSConnectionPool(host='%s', port=443): Read timed out."
                               % registry.replace('registry.hub.docker.com', 'registry-1.docker.io'))
        wild = [e for e in entries if '*' in e]
        self.flaky_wildcard = self.rng.choice([e for e in wild if e.count('/') >= 2] or wild)
        self.protected = None
        # Daily garbage collection (the gc-* states): how often, how long, with its phases (newer
        # sync) or as one gc stage (older sync).  None keeps the occasional short gc of the others.
        self.gc_every = None
        self.gc_hours = (2.8, 4.2)
        self.gc_phases = True
        self.last_gc = 0.0
        self.gc_until = float('inf')    # no daily collection after this (the current one is next)

    @staticmethod
    def full(entry, tag):
        registry, namespace, repo, _ = parse_image(entry)
        return '%s/%s/%s:%s' % (registry, namespace, repo, tag)

    def publish(self, rec, clock, seconds, build=False, gc=False, gc_s=None):
        """Replay the stages of one cvmfs_server publish that takes about `seconds` in all, plus
        a garbage collection of gc_s seconds when given.

        Uses its own random generator, so the rest of the simulation is the same with or without
        publish stages.
        """
        r = self.stage_rng
        plan = [('starting', 0.03), ('processing', 0.5 if build else 0.04), ('uploading', 0.15 if build else 0.03),
                ('committing', 0.2), ('finishing_uploads', 0.02), ('exporting_manifest', 0.02)]
        if r.random() < 0.1:
            plan.append(('removing_tags', 0.3))
        plan += [('tagging', 0.04), ('flushing', 0.02), ('signing', 0.03)]
        daily = self.gc_every is not None and clock.t - self.last_gc > self.gc_every and clock.t < self.gc_until
        if self.gc_every is None and (gc or r.random() < 0.03) and not gc_s:
            plan.append(('gc', 2.0))
        weight = sum(w for _, w in plan) + 0.03
        for name, w in plan:
            rec.publish_stage(name)
            clock.advance(seconds * w / weight * r.uniform(0.8, 1.2))
        if gc_s:
            self.collect_garbage(rec, clock, total=gc_s)
        elif daily:
            self.collect_garbage(rec, clock)
        rec.publish_stage('remounting')
        clock.advance(seconds * 0.03 / weight * r.uniform(0.8, 1.2))
        rec.publish_done()

    def collect_garbage(self, rec, clock, total=None, phases=None):
        """A daily automatic garbage collection of a big repository: hours, mostly marking."""
        total = total or self.stage_rng.uniform(*self.gc_hours) * 3600
        if phases is None:
            phases = self.gc_phases
        plan = ([('gc', 0.002), ('gc_marking', 0.81), ('gc_sweeping', 0.18), ('gc_finishing', 0.008)]
                if phases else [('gc', 1.0)])
        for name, share in plan:
            rec.publish_stage(name)
            clock.advance(total * share)
        self.last_gc = clock.t

    def image_size(self):
        return int(min(18e9, max(40e6, self.rng.lognormvariate(math.log(1.4e9), 1.0))))

    def check(self, rec, clock, image, outcome, size=None, error=None, attempts=1, build_s=None,
              publish_s=None, gc_s=None):
        """Replay one image the way the sync's retry loop calls the recorder.  publish_s and gc_s
        replace the simulated publish time and add a garbage collection to the publish."""
        rng = self.rng
        rec.image_start(image)
        last_error = None
        retval = 1
        for attempt in range(1, attempts + 1):
            rec.attempt(attempt)
            rec.phase('manifest')
            clock.advance(rng.lognormvariate(math.log(0.45), 0.5))
            rec.phase_done()
            fail_this_attempt = outcome == 'failed' or attempt < attempts
            if fail_this_attempt:
                last_error = error or 'HTTPError: 502 Server Error: Bad Gateway'
                clock.advance(rng.uniform(0.2, 1.5))
                continue
            rec.info(image_hash='%064x' % rng.getrandbits(256), compressed_bytes=size)
            clock.advance(rng.uniform(0.05, 0.3))
            if outcome == 'built':
                rec.phase('build')
                if build_s is None:
                    build_s = 45 + size / rng.uniform(3.5e6, 7e6) * rng.lognormvariate(0, 0.25)
                clock.advance(build_s)
                rec.phase_done()
                rec.info(items_total=int(size / 60e3))
                rec.phase('move')
                clock.advance(size / 400e6 + rng.uniform(2, 10))
                rec.phase_done()
                rec.note('relinked')
                rec.note('built')
                rec.phase('publish')
                simulated = 15 + size / rng.uniform(40e6, 80e6)
                self.publish(rec, clock, simulated if publish_s is None else publish_s, build=True, gc_s=gc_s)
                rec.phase_done()
            elif outcome == 'relinked':
                rec.note('relinked')
                rec.phase('publish')
                simulated = rng.uniform(12, 45)
                self.publish(rec, clock, simulated if publish_s is None else publish_s, gc_s=gc_s)
                rec.phase_done()
            else:
                rec.note('unchanged')
            retval = 0
            break
        rec.image_end(retval, last_error if retval else None)

    def run(self, rec, clock, entries, forced=None, stop_at=None, abort_at=None, recent_failing=False,
            new_entries=None, stop_in_cleanup=False):
        """Simulate one sync run.  Returns 'done', 'stopped', 'aborted' or 'cleanup'."""
        rng = self.rng
        forced = forced or {}
        new_entries = new_entries if new_entries is not None else set()
        with rec.batch():
            rec.start_run(SOURCE, entries)
            for idx, entry in enumerate(entries):
                rec.entry(idx)
                clock.advance(rng.uniform(0.01, 0.08))
                registry, namespace, repo, tag = parse_image(entry)
                if '*' in tag:
                    clock.advance(rng.uniform(0.4, 2.5))
                    if entry == self.flaky_wildcard and rng.random() < 0.3:
                        rec.expand_failed('%s/%s/%s:%s' % (registry, namespace, repo, tag),
                                          "ConnectionError: HTTPSConnectionPool(host='%s', port=443): "
                                          "Max retries exceeded" % registry)
                        continue
                    new_tag = None
                    if rng.random() < 0.004:
                        # A new tag was pushed upstream; it gets built this run.
                        new_tag = 'v%d.%d.%d' % (rng.randint(4, 9), rng.randint(0, 9), rng.randint(0, 99))
                        position = len(self.tags[entry]) - (1 if self.tags[entry][-1] == 'latest' else 0)
                        self.tags[entry].insert(position, new_tag)
                    tags = list(self.tags[entry])
                    rec.expanded('%s/%s/%s:%s' % (registry, namespace, repo, tag), tags)
                else:
                    tags = [tag]
                    new_tag = None
                for tag_idx, t in enumerate(tags):
                    image = self.full(entry, t)
                    if stop_at == image:
                        return 'stopped', image
                    if abort_at is not None and idx == abort_at:
                        # Killed mid-build: the next start_run marks it aborted.
                        rec.image_start(image)
                        rec.attempt(1)
                        rec.phase('manifest')
                        clock.advance(0.5)
                        rec.phase_done()
                        rec.phase('build')
                        clock.advance(rng.uniform(300, 900))
                        return 'aborted', image
                    size = None
                    if image in forced:
                        # (outcome, build_s) or (outcome, build_s, publish_s, gc_s)
                        outcome, build_s, publish_s, gc_s = (tuple(forced[image]) + (None, None))[:4]
                        self.check(rec, clock, image, outcome, size=self.image_size(), build_s=build_s,
                                   publish_s=publish_s, gc_s=gc_s)
                        continue
                    if image in self.persistent:
                        self.check(rec, clock, image, 'failed', error=self.persistent[image], attempts=3)
                        continue
                    if recent_failing and image == self.recent_failure[0]:
                        self.check(rec, clock, image, 'failed', error=self.recent_failure[1], attempts=3)
                        continue
                    roll = rng.random()
                    if image == self.protected:
                        roll = 1.0  # keep the demo's "previous build" intact
                    mutable = t in MUTABLE_TAGS
                    if entry in new_entries or t == new_tag or roll < (0.0035 if mutable else 0.0002):
                        new_entries.discard(entry)
                        outcome = 'built'
                        size = self.image_size()
                    elif mutable and roll < 0.0045:
                        outcome = 'relinked'
                    else:
                        outcome = 'unchanged'
                    attempts = 2 if rng.random() < 0.001 else 1
                    self.check(rec, clock, image, outcome, size=size, attempts=attempts)
            rec.run_phase('cleanup')
            if stop_in_cleanup:
                return 'cleanup', None
            cleanup_s = rng.uniform(150, 420)
            clock.advance(cleanup_s * 0.4)      # removing unlisted images
            self.publish(rec, clock, cleanup_s * 0.6)
            rec.finish_run(1 if self.persistent else 0)
        return 'done', None


def shift_timestamps(conn, offset):
    columns = {
        'runs': ('started_at', 'finished_at', 'cleanup_started_at'),
        'run_entries': ('started_at', 'finished_at'),
        'image_runs': ('started_at', 'finished_at', 'phase_started_at', 'pub_stage_started_at',
                       'pub_last_output_at'),
        'entry_first_seen': ('first_seen_at', 'first_published_at'),
        'publish_stages': ('started_at',),
    }
    if 'pub_stage_started_at' in sync_status._table_columns(conn, 'runs'):
        columns['runs'] += ('pub_stage_started_at', 'pub_last_output_at')
    if 'pub_items_changed_at' in sync_status._table_columns(conn, 'runs'):
        columns['runs'] += ('pub_items_changed_at', 'pub_io_changed_at')
        columns['image_runs'] += ('pub_items_changed_at', 'pub_io_changed_at')
    if sync_status._has_table(conn, 'publish_samples'):
        columns['publish_samples'] = ('t',)
    for table, cols in columns.items():
        sets = ', '.join('%s = %s + ?' % (c, c) for c in cols)
        conn.execute('UPDATE %s SET %s' % (table, sets), (offset,) * len(cols))
    conn.commit()


def add_demo_extras(conn, now):
    """Two things the plain simulation lacks, so the dashboard can show them.

    An image that started failing in the latest run (a "new failure"), and a list entry added a
    few minutes ago that no run has checked yet (pending).  Applied after the timeline is
    shifted to real time; harmless to apply twice.
    """
    run = conn.execute("SELECT run_id, state FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()
    if run is None:
        return
    run_id, state = run
    if not conn.execute("SELECT 1 FROM image_runs WHERE error LIKE '%Service Unavailable%' LIMIT 1").fetchone():
        row = conn.execute(
            "SELECT id, image FROM image_runs WHERE run_id = ? AND outcome = 'unchanged' "
            "AND image NOT LIKE '%:*' AND finished_at IS NOT NULL ORDER BY id LIMIT 1 OFFSET 40",
            (run_id,)).fetchone()
        if row is not None:
            image = row[1]
            repo, _, tag = image.rpartition(':')
            path = '/'.join(repo.split('/')[1:])
            error = ('HTTPError: 503 Server Error: Service Unavailable for url: '
                     'https://registry-1.docker.io/v2/%s/manifests/%s' % (path, tag))
            conn.execute("UPDATE image_runs SET outcome = 'failed', error = ?, attempts = 3 WHERE id = ?",
                         (error, row[0]))
            if state == 'completed':
                conn.execute("UPDATE runs SET n_unchanged = n_unchanged - 1, n_failed = n_failed + 1 "
                             "WHERE run_id = ?", (run_id,))
    entries = [r[0] for r in conn.execute(
        "SELECT entry FROM run_entries WHERE run_id = ? ORDER BY idx", (run_id,))]
    plain = [e for e in entries[-30:] if '*' not in e]
    if plain:
        entry = plain[-8] if len(plain) > 8 else plain[-1]
        registry, namespace, repo, tag = parse_image(entry)
        image = '%s/%s/%s:%s' % (registry, namespace, repo, tag)
        conn.execute("DELETE FROM image_runs WHERE image = ?", (image,))
        conn.execute(
            "INSERT OR REPLACE INTO entry_first_seen (entry, first_seen_at, first_run_id, baseline, "
            "first_published_at) VALUES (?, ?, ?, 0, NULL)", (entry, now - 420, run_id))
    conn.commit()


def write_gc_files(directory, last_gc):
    """A server.conf with automatic garbage collection on, and the .cvmfs_status.json CVMFS writes
    after a successful collection (last_gc in `date --utc` format), in a local upstream storage."""
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, 'server.conf'), 'w') as fp:
        fp.write('# Simulated, for the status page demo\n'
                 'CVMFS_REPOSITORY_NAME=singularity.opensciencegrid.org\n'
                 'CVMFS_UPSTREAM_STORAGE=local,%s/txn,%s\n'
                 'CVMFS_STRATUM0=http://localhost/cvmfs/singularity.opensciencegrid.org\n'
                 'CVMFS_AUTO_GC=true\n'
                 'CVMFS_AUTO_GC_TIMESPAN="2 days ago"\n' % (directory, directory))
    days = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')
    months = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
    t = time.gmtime(last_gc)
    stamp = '%s %s %2d %02d:%02d:%02d UTC %d' % (days[t.tm_wday], months[t.tm_mon - 1], t.tm_mday,
                                                t.tm_hour, t.tm_min, t.tm_sec, t.tm_year)
    with open(os.path.join(directory, '.cvmfs_status.json'), 'w') as fp:
        fp.write('{"last_gc": "%s"}\n' % stamp)


def set_demo_now(conn, now):
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('demo_now', ?)", (repr(now),))
    conn.commit()


def reanchor(conn, state):
    """Shift an existing demo database so that "now" is the real current time again.

    The generator records its "now" in meta (demo_now).  Older demo databases have none: their
    active image is 1102 s into its phase (running) or 2 h 1300 s (stuck), and an idle database
    is 35 s after its last run ended.
    """
    row = conn.execute("SELECT value FROM meta WHERE key = 'demo_now'").fetchone()
    if row is not None:
        shift_timestamps(conn, time.time() - float(row[0]))
        set_demo_now(conn, time.time())
        return
    if state == 'idle':
        last = conn.execute("SELECT MAX(finished_at) FROM runs WHERE state = 'completed'").fetchone()[0]
        anchor = last + 35
    else:
        started = conn.execute("SELECT phase_started_at FROM image_runs WHERE finished_at IS NULL "
                               "ORDER BY id DESC LIMIT 1").fetchone()[0]
        anchor = started + (1102 if state == 'running' else 2 * 3600 + 1300)
    shift_timestamps(conn, time.time() - anchor)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--extras-only', action='store_true',
                        help="do not simulate: add the new failure and the pending entry to an existing "
                             "database made by this script")
    parser.add_argument('--reanchor', action='store_true',
                        help="do not simulate: move an existing database's timeline so that now is now")
    parser.add_argument('--db', required=True)
    parser.add_argument('--days', type=int, default=30)
    parser.add_argument('--state', choices=('running', 'idle', 'stuck', 'publish', 'build-publish', 'cleanup')
                        + GC_STATES + PROGRESS_STATES, default='running')
    parser.add_argument('--daily-gc', action='store_true',
                        help="simulate a daily garbage collection of a few hours (implied by the gc-* states)")
    parser.add_argument('--gc-dir',
                        help="also write a server.conf and .cvmfs_status.json for the simulated repository "
                             "here, for cvmfs-sync-status --server-conf DIR/server.conf")
    parser.add_argument('--seed', type=int, default=584)
    parser.add_argument('--images', default=os.path.join(os.path.dirname(HERE), 'docker_images.txt'))
    args = parser.parse_args()

    if args.extras_only or args.reanchor:
        conn = sync_status.connect(args.db)
        if args.reanchor:
            reanchor(conn, args.state)
        if args.extras_only:
            add_demo_extras(conn, time.time())
        conn.close()
        return
    if os.path.exists(args.db):
        os.unlink(args.db)
    with open(args.images) as fp:
        all_entries = [l.strip() for l in fp if l.strip() and not l.strip().startswith('#')]

    sim = Simulator(all_entries, args.seed)
    sim.stage_rng = random.Random(args.seed + 1)
    if args.state in GC_STATES or args.daily_gc:
        # Daily collections; for gc-first none ever completes (and no short one either).
        sim.gc_every = 1e12 if args.state == 'gc-first' else DAY
        sim.gc_phases = args.state != 'gc-old'
    rng = sim.rng
    real_start = time.time()
    t0 = 1.7e9
    clock = Clock(t0)

    def new_recorder(pid):
        return sync_status.StatusRecorder(args.db, clock=clock, host='sync01.internal', pid=pid,
                                          boot_id='demo', log=lambda m: print(m, file=sys.stderr))
    rec = new_recorder(4242)

    # Entries added to the list partway through the window.
    late = rng.sample([e for e in all_entries[-120:] if '*' not in e], 3)
    late_days = {late[0]: args.days - 19.6, late[1]: args.days - 5.3, late[2]: args.days - 1.2}
    unpublished = set(late)

    # The image shown as "current", and a build of it 9 days before.
    wild = [i for i, e in enumerate(all_entries) if '*' in e and i > 0.66 * len(all_entries)]
    target_idx = wild[0]
    target_entry = all_entries[target_idx]
    target_tags = sim.tags[target_entry]
    target_tag_idx = min(len(target_tags) - 1, max(0, len(target_tags) // 3))
    target_image = sim.full(target_entry, target_tags[target_tag_idx])
    sim.protected = target_image

    horizon = t0 + args.days * DAY
    # The collection in progress at the end is due because the last one is a day old.
    if args.state in GC_STATES:
        sim.gc_until = horizon - 0.95 * DAY
    # Slow publishes in the last week, as on the real node, where cvmfs_server publish takes far
    # longer than the build: one much slower than its build, two links whose publish took long, and
    # a build whose publish also ran a garbage collection (the daily collections land in short
    # publishes, which the card does not list; gc-first has no collection on record).  The images
    # are picked with their own generator.
    plain = [e for e in all_entries if '*' not in e and e not in late_days and e != target_entry]
    plain = [e for e in plain if sim.full(e, parse_image(e)[3]) not in sim.persistent
             and sim.full(e, parse_image(e)[3]) != sim.recent_failure[0]]
    slow_entries = random.Random(args.seed + 2).sample(plain, 4)
    slow_publishes = [
        (args.days - 6.2, slow_entries[0], ('built', 1520.0, 9240.0, None)),
        (args.days - 4.4, slow_entries[1], ('relinked', None, 2830.0, None)),
        (args.days - 2.7, slow_entries[2], ('built', 640.0, 3400.0, None if args.state == 'gc-first' else 3.7 * 3600)),
        (args.days - 0.8, slow_entries[3], ('relinked', None, 1350.0, None)),
    ]
    run_no = 0
    forced_done = aborted_done = False
    last_start = last_end = None
    while True:
        start = clock.t
        if start > horizon - 2.5 * 3600:
            break
        elapsed_days = (start - t0) / DAY
        entries = [e for e in all_entries if e not in late_days or elapsed_days >= late_days[e]]
        new_entries = {e for e in unpublished if late_days[e] <= elapsed_days}
        forced = {}
        if not forced_done and elapsed_days >= args.days - 9:
            forced[target_image] = ('built', 1865.0)
            forced_done = True
        while slow_publishes and elapsed_days >= slow_publishes[0][0]:
            _, entry, spec = slow_publishes.pop(0)
            forced[sim.full(entry, parse_image(entry)[3])] = spec
        abort_at = None
        if not aborted_done and elapsed_days >= args.days - 4:
            abort_at = int(len(entries) * 0.42)
            aborted_done = True
        result, _ = sim.run(rec, clock, entries, forced=forced, abort_at=abort_at,
                            recent_failing=elapsed_days >= args.days - 2, new_entries=new_entries)
        unpublished -= {e for e in late_days if late_days[e] <= elapsed_days} - new_entries
        if result == 'aborted':
            # The process was killed; the next run is a fresh process.
            rec._conn.close()
            rec = new_recorder(4242 + run_no)
            clock.advance(rng.uniform(600, 1200))
        else:
            last_end = clock.t
            clock.t = max(start + 900, clock.t) + rng.uniform(0, 60)
        last_start = start
        run_no += 1

    if args.state == 'idle':
        # Runs outlast the 15 minute timer, so the next one starts within the
        # timer's 1 minute randomized delay of the previous one finishing.
        sim_now = last_end + 35
    else:
        # A few changes early in the current run, so its counters show some.
        mutable = [e for e in all_entries[:int(0.6 * len(all_entries))]
                   if '*' not in e and parse_image(e)[3] in MUTABLE_TAGS]
        picks = rng.sample(mutable, 3)
        forced = {sim.full(picks[0], parse_image(picks[0])[3]): ('built', None),
                  sim.full(picks[1], parse_image(picks[1])[3]): ('built', None),
                  sim.full(picks[2], parse_image(picks[2])[3]): ('relinked', None)}
        cleanup = args.state == 'cleanup'
        result, _ = sim.run(rec, clock, list(all_entries), forced=forced,
                            stop_at=None if cleanup else target_image, recent_failing=True,
                            stop_in_cleanup=cleanup)
        with rec.batch():
            if cleanup:
                # The publish at the end of the run, committing the removals.
                clock.advance(140)
                for stage, seconds in (('starting', 2.1), ('processing', 38.4), ('uploading', 4.2)):
                    rec.publish_stage(stage)
                    clock.advance(seconds)
                rec.publish_stage('committing')
                rec.publish_progress(4600, clock.t + 3, force=True)
                sim_now = clock.t + 75
            else:
                # Start the current image.
                rec.image_start(target_image)
                rec.attempt(1)
                rec.phase('manifest')
                clock.advance(0.6)
                rec.phase_done()
                clock.advance(0.2)
            if args.state in ('running', 'stuck'):
                # Left mid-build.
                rec.info(image_hash='%064x' % rng.getrandbits(256), compressed_bytes=9123456789)
                rec.phase('build')
                sim_now = clock.t + (1102 if args.state == 'running' else 2 * 3600 + 1300)
            elif args.state == 'publish':
                # Already in CVMFS under another tag: only the link changes, and the publish is in
                # a long, quiet garbage collection.
                rec.info(image_hash='%064x' % rng.getrandbits(256), compressed_bytes=1268417531)
                rec.note('relinked')
                rec.phase('publish')
                for stage, seconds in (('starting', 1.8), ('processing', 0.9), ('uploading', 0.4),
                                       ('committing', 6.3), ('finishing_uploads', 0.5),
                                       ('exporting_manifest', 1.2), ('removing_tags', 48.0),
                                       ('tagging', 2.6), ('flushing', 0.7), ('signing', 1.1)):
                    rec.publish_stage(stage)
                    clock.advance(seconds)
                rec.publish_stage('gc')
                rec.publish_progress(0, clock.t + 0.4, force=True)
                sim_now = clock.t + 11 * 60 + 23
            elif args.state in GC_STATES:
                # A new build whose publish, after about an hour, started the daily collection.
                rec.info(image_hash='%064x' % rng.getrandbits(256), compressed_bytes=961994466)
                rec.phase('build')
                clock.advance(97)
                rec.phase_done()
                rec.info(items_total=64547)
                rec.phase('move')
                clock.advance(6)
                rec.phase_done()
                rec.note('relinked')
                rec.note('built')
                rec.phase('publish')
                for stage, seconds in (('starting', 1.8), ('processing', 3112.3), ('uploading', 669.8),
                                       ('committing', 1.0), ('finishing_uploads', 0.0),
                                       ('exporting_manifest', 0.1), ('removing_tags', 0.1),
                                       ('tagging', 0.1), ('flushing', 0.1), ('signing', 0.2)):
                    rec.publish_stage(stage)
                    if stage == 'processing':
                        rec.publish_progress(64500, clock.t + seconds - 1, force=True)
                    clock.advance(seconds)
                last = [g['seconds'] for g in sync_status.gc_history(rec._conn, 1)]
                rec.publish_stage('gc')
                if args.state == 'gc-old':
                    elapsed = 3 * 3600 + 27 * 60
                elif args.state == 'gc-sweeping':
                    clock.advance(1.6)
                    rec.publish_stage('gc_marking')
                    clock.advance(2 * 3600 + 51 * 60)
                    rec.publish_stage('gc_sweeping')
                    elapsed = 22 * 60
                else:
                    clock.advance(1.6)
                    rec.publish_stage('gc_marking')
                    if args.state in ('gc-stuck', 'gc-io') and last:
                        elapsed = 2 * last[0] + 40 * 60
                    elif args.state == 'gc-first':
                        elapsed = 3 * 3600 + 27 * 60
                    else:
                        elapsed = 80 * 60
                rec.publish_progress(64500, clock.t, force=True)
                if args.state == 'gc-io':
                    # cvmfs_server prints nothing while marking, but reads catalogs all the time.
                    marked_at, moved = clock.t, 0
                    for _ in range(int(elapsed // 60)):
                        clock.advance(60)
                        moved += int(rng.uniform(150e6, 230e6))
                        rec.publish_progress(64500, marked_at, force=True, io_bytes=moved)
                    sim_now = clock.t + 20
                else:
                    sim_now = clock.t + elapsed
            elif args.state in PROGRESS_STATES:
                # A big build whose publish has been processing changes for over 2 hours.
                rec.info(image_hash='%064x' % rng.getrandbits(256), compressed_bytes=7340212331)
                rec.phase('build')
                clock.advance(2290)
                rec.phase_done()
                rec.info(items_total=10230)
                rec.note('relinked')
                rec.note('built')
                rec.phase('publish')
                rec.publish_stage('starting')
                clock.advance(2.1)
                rec.publish_stage('processing')
                items = 0.0
                minutes = 130 if args.state == 'slow' else 112
                for _ in range(minutes * 2):
                    clock.advance(30)
                    items += rng.uniform(25, 47)        # about 72 a minute
                    rec.publish_progress(int(items) // 100 * 100, clock.t - rng.uniform(0, 4), force=True)
                sim_now = clock.t + (20 if args.state == 'slow' else 40 * 60)
            elif args.state == 'build-publish':
                # A new build, now publishing: about a quarter of its items processed.
                rec.info(image_hash='%064x' % rng.getrandbits(256), compressed_bytes=3870211433)
                rec.phase('build')
                clock.advance(1612)
                rec.phase_done()
                rec.info(items_total=48217)
                rec.note('relinked')
                rec.note('built')
                rec.phase('publish')
                rec.publish_stage('starting')
                clock.advance(2.4)
                rec.publish_stage('processing')
                clock.advance(95)
                rec.publish_progress(12300, clock.t - 1.5, force=True)
                sim_now = clock.t + 20
        run_no += 1
    if rec._conn is not None:
        rec._conn.commit()

    conn = sync_status.connect(args.db)
    sync_status.prune(conn, now=sim_now)
    offset = time.time() - sim_now
    shift_timestamps(conn, offset)
    if args.gc_dir:
        # The last successful collection: the simulated one, else (gc-first) about 1.4 days ago.
        last_gc = sim.last_gc + offset if sim.last_gc else time.time() - 1.4 * DAY
        write_gc_files(args.gc_dir, last_gc)
    set_demo_now(conn, time.time())
    add_demo_extras(conn, time.time())
    conn.execute('VACUUM')
    conn.close()
    print("Simulated %d runs in %.0fs; current image %s" % (run_no, time.time() - real_start,
                                                            sync_status.short_image(target_image)))


if __name__ == '__main__':
    main()
