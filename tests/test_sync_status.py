"""
Tests for status recording (sync_status.py), the cvmfs-sync-status CLI and
exporter, and the recorder hooks in cvmfs-singularity-sync.

    python3 -m unittest discover -s tests -v

The sync integration test needs requests, furl and sqlitedict; the S3 test
needs boto3 and moto.  Each is skipped when its dependencies are missing.
"""

import contextlib
import gzip
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import sync_status  # noqa: E402

T0 = 1700000000.0
HUB = 'registry.hub.docker.com'


def load_script(name, filename):
    loader = importlib.machinery.SourceFileLoader(name, os.path.join(ROOT, filename))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class Clock(object):
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t

    def tick(self, seconds):
        self.t += seconds


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='sync-status-test-')
        self.db = os.path.join(self.tmp, 'status.sqlite')
        self.clock = Clock()
        self.logs = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def recorder(self, **kwargs):
        args = dict(clock=self.clock, host='test-host', pid=1234, boot_id='boot', log=self.logs.append)
        args.update(kwargs)
        return sync_status.StatusRecorder(self.db, **args)

    def image(self, rec, image, outcome, manifest=1.0, build=None, publish=None, attempts=1, error=None,
              size=None):
        """Replay one image the way the sync's retry loop drives the recorder."""
        rec.image_start(image)
        for attempt in range(1, attempts + 1):
            rec.attempt(attempt)
            rec.phase('manifest')
            self.clock.tick(manifest)
            rec.phase_done()
            if outcome == 'failed' or attempt < attempts:
                continue
            rec.info(image_hash='sha256:%s' % image, compressed_bytes=size)
            if build is not None:
                rec.phase('build')
                self.clock.tick(build)
                rec.phase_done()
            rec.note(outcome)
            if publish is not None:
                rec.phase('publish')
                self.clock.tick(publish)
                rec.phase_done()
        rec.image_end(1 if outcome == 'failed' else 0, error if outcome == 'failed' else None)

    def snapshot(self, **kwargs):
        conn = sync_status.connect(self.db, readonly=True)
        try:
            kwargs.setdefault('now', self.clock())
            kwargs.setdefault('check_liveness', False)
            return sync_status.build_snapshot(conn, **kwargs)
        finally:
            conn.close()

    def rows(self, sql, *params):
        conn = sync_status.connect(self.db, readonly=True)
        try:
            return [dict(r) for r in conn.execute(sql, params)]
        finally:
            conn.close()

    def first_run(self):
        """Run 1: one build, one unchanged, one relink, one failure."""
        rec = self.recorder()
        rec.start_run('https://example.org/docker_images.txt',
                      ['ubuntu:latest', 'org/tool:*', 'ghcr.io/org/app:v1'])
        rec.entry(0)
        self.image(rec, HUB + '/library/ubuntu:latest', 'built', build=100, publish=20, size=5000)
        rec.entry(1)
        rec.expanded(HUB + '/org/tool:*', ['1.0', '2.0'])
        self.image(rec, HUB + '/org/tool:1.0', 'unchanged')
        self.image(rec, HUB + '/org/tool:2.0', 'relinked', publish=5)
        rec.entry(2)
        self.image(rec, 'ghcr.io/org/app:v1', 'failed', attempts=3,
                   error=RuntimeError('401 Unauthorized for url: https://ghcr.io/token?scope=x&token=SECRET'))
        rec.run_phase('cleanup')
        self.clock.tick(30)
        rec.finish_run(1)
        return rec


class RecorderTest(Base):
    def test_run_lifecycle_and_outcomes(self):
        self.first_run()
        run = self.rows("SELECT * FROM runs")[0]
        self.assertEqual(run['state'], 'completed')
        self.assertEqual(run['exit_code'], 1)
        self.assertEqual((run['n_checked'], run['n_built'], run['n_relinked'], run['n_unchanged'], run['n_failed']),
                         (4, 1, 1, 1, 1))
        self.assertEqual(run['entries_total'], 3)
        self.assertAlmostEqual(run['finished_at'] - run['cleanup_started_at'], 30)

        images = {r['image']: r for r in self.rows("SELECT * FROM image_runs")}
        built = images[HUB + '/library/ubuntu:latest']
        self.assertEqual(built['outcome'], 'built')
        self.assertEqual((built['manifest_s'], built['build_s'], built['publish_s']), (1.0, 100.0, 20.0))
        self.assertEqual(built['compressed_bytes'], 5000)
        self.assertAlmostEqual(built['finished_at'] - built['started_at'], 121.0)

        unchanged = images[HUB + '/org/tool:1.0']
        self.assertEqual(unchanged['outcome'], 'unchanged')
        self.assertIsNone(unchanged['image_hash'])  # dropped to keep the database small

        failed = images['ghcr.io/org/app:v1']
        self.assertEqual((failed['outcome'], failed['attempts']), ('failed', 3))
        self.assertAlmostEqual(failed['manifest_s'], 3.0)  # accumulated across attempts
        self.assertNotIn('SECRET', failed['error'])
        self.assertTrue(failed['error'].startswith('RuntimeError: 401 Unauthorized'))

        entries = self.rows("SELECT * FROM run_entries ORDER BY idx")
        self.assertEqual(entries[1]['n_tags'], 2)
        self.assertIsNone(entries[1]['tags'])  # tag lists are dropped when the run ends
        self.assertTrue(all(e['finished_at'] is not None for e in entries))
        self.assertEqual(self.logs, [])

    def test_snapshot_while_running(self):
        self.first_run()
        self.clock.tick(600)
        rec = self.recorder()
        rec.start_run('https://example.org/docker_images.txt',
                      ['ubuntu:latest', 'org/tool:*', 'ghcr.io/org/app:v1'])
        rec.entry(0)
        rec.image_start(HUB + '/library/ubuntu:latest')
        rec.attempt(1)
        rec.phase('manifest')
        self.clock.tick(1)
        rec.phase_done()
        rec.info(compressed_bytes=9000)
        rec.phase('build')
        self.clock.tick(50)

        snap = self.snapshot()
        sync = snap['sync']
        self.assertEqual(sync['state'], 'running')
        self.assertEqual(sync['run_id'], 2)
        self.assertEqual(sync['source'], 'https://example.org/docker_images.txt')
        self.assertEqual(sync['progress']['entry'], 1)
        self.assertEqual(sync['progress']['entries_total'], 3)
        cur = snap['current']
        self.assertEqual(cur['image'], HUB + '/library/ubuntu:latest')
        self.assertEqual(cur['phase'], 'build')
        self.assertEqual(cur['compressed_bytes'], 9000)
        self.assertEqual(cur['previous_build']['build_s'], 100.0)
        self.assertEqual(cur['previous_build']['basis'], 'image')
        self.assertFalse(cur['possibly_stuck'])
        self.assertEqual(snap['next'][0], {'entry': 'org/tool:*', 'kind': 'wildcard', 'last_tag_count': 2})
        self.assertEqual(snap['next'][1], {'entry': 'ghcr.io/org/app:v1', 'kind': 'entry'})
        # ETA = remaining entries + cleanup from run 1, less nothing for entry 0 (already past it).
        self.assertGreater(sync['eta_s'], 30)
        self.assertEqual(snap['runs'][0]['state'], 'running')
        json.dumps(snap)  # must be serialisable

        self.clock.tick(3 * 3600)
        self.assertTrue(self.snapshot()['current']['possibly_stuck'])

    def test_wildcard_next_lists_remaining_tags(self):
        rec = self.recorder()
        rec.start_run('list', ['org/tool:*', 'debian:stable'])
        rec.entry(0)
        rec.expanded(HUB + '/org/tool:*', ['a', 'b', 'c'])
        self.image(rec, HUB + '/org/tool:a', 'unchanged')
        rec.image_start(HUB + '/org/tool:b')
        snap = self.snapshot()
        self.assertEqual((snap['current']['tag_index'], snap['current']['tag_count']), (2, 3))
        self.assertEqual([n.get('image') or n.get('entry') for n in snap['next']],
                         [HUB + '/org/tool:c', 'debian:stable'])

    def test_next_summarises_long_tag_lists(self):
        rec = self.recorder()
        rec.start_run('list', ['org/tool:*', 'debian:stable'])
        rec.entry(0)
        rec.expanded(HUB + '/org/tool:*', ['t%d' % i for i in range(20)])
        rec.image_start(HUB + '/org/tool:t0')
        nxt = self.snapshot()['next']
        self.assertEqual([n['kind'] for n in nxt], ['tag'] * 5 + ['more_tags', 'entry'])
        self.assertEqual(nxt[5]['count'], 14)

    def test_idle_snapshot_estimates_next_run(self):
        self.first_run()
        snap = self.snapshot(timer_interval=900)
        self.assertEqual(snap['sync']['state'], 'idle')
        self.assertEqual(snap['sync']['last_run']['state'], 'completed')
        last = snap['runs'][0]
        # The run took less than 15 minutes, so the next one starts 15 minutes after the last start.
        self.assertEqual(snap['sync']['next_run_at'], sync_status._iso(T0 + 900))
        self.assertIsNone(snap['current'])
        self.assertEqual(last['built'], 1)

    def test_killed_run_is_marked_aborted_by_next_run(self):
        rec = self.recorder()
        rec.start_run('list', ['ubuntu:latest'])
        rec.entry(0)
        rec.image_start(HUB + '/library/ubuntu:latest')
        rec.phase('build')
        self.clock.tick(100)
        # The process dies; a new one starts later.
        self.clock.tick(500)
        self.recorder(pid=999).start_run('list', ['ubuntu:latest'])
        runs = self.rows("SELECT * FROM runs ORDER BY run_id")
        self.assertEqual([r['state'] for r in runs], ['aborted', 'running'])
        self.assertAlmostEqual(runs[0]['finished_at'], T0)  # last known activity, not "now"
        row = self.rows("SELECT * FROM image_runs")[0]
        self.assertEqual(row['outcome'], 'aborted')

    def test_dead_process_reported_as_aborted(self):
        proc = subprocess.Popen([sys.executable, '-c', 'pass'])
        proc.wait()
        rec = self.recorder(host=socket.gethostname(), pid=proc.pid, boot_id=sync_status._read_boot_id())
        rec.start_run('list', ['ubuntu:latest'])
        snap = self.snapshot(check_liveness=True)
        self.assertEqual(snap['sync']['state'], 'aborted')
        self.assertEqual(snap['runs'][0]['state'], 'aborted')

    def test_abnormal_end_is_recorded_as_error(self):
        rec = self.recorder()
        rec.start_run('list', ['ubuntu:latest'])
        rec.entry(0)
        rec.image_start(HUB + '/library/ubuntu:latest')
        rec.finish_run(None)
        run = self.rows("SELECT * FROM runs")[0]
        self.assertEqual(run['state'], 'error')
        self.assertEqual(self.rows("SELECT outcome FROM image_runs")[0]['outcome'], 'failed')

    def test_unwritable_database_never_raises(self):
        rec = sync_status.StatusRecorder('/nonexistent/dir/status.sqlite', clock=self.clock, log=self.logs.append)
        self.assertIsNone(rec.start_run('list', ['ubuntu:latest']))
        rec.entry(0)
        rec.image_start('x')
        rec.phase('build')
        rec.image_end(0)
        rec.finish_run(0)
        self.assertEqual(len(self.logs), 1)

    def test_errors_mid_run_never_raise_and_disable_recorder(self):
        rec = self.recorder()
        rec.start_run('list', ['ubuntu:latest'])
        rec._conn.close()
        for _ in range(sync_status.MAX_RECORDER_ERRORS + 5):
            rec.entry(0)
            rec.image_start('x')
        self.assertTrue(rec._disabled)
        self.assertEqual(len(self.logs), 2)  # first error, then "disabled"

    def test_null_recorder(self):
        rec = sync_status.NullRecorder()
        rec.start_run('list', [])
        rec.phase('build')
        rec.note('built')
        with rec.batch():
            rec.finish_run(0)

    def test_failing_streak_and_recovery(self):
        entries = ['org/a:1', 'org/b:1']
        for run, (a, b) in enumerate([('unchanged', 'failed'), ('failed', 'failed'), ('failed', 'unchanged')]):
            rec = self.recorder()
            rec.start_run('list', entries)
            rec.entry(0)
            self.image(rec, HUB + '/org/a:1', a, error='boom %d' % run)
            rec.entry(1)
            self.image(rec, HUB + '/org/b:1', b, error='bang')
            rec.finish_run(1)
            self.clock.tick(1000)
        failing = self.snapshot()['failing']
        self.assertEqual([f['image'] for f in failing], [HUB + '/org/a:1'])
        self.assertEqual(failing[0]['consecutive_failures'], 2)
        self.assertEqual(failing[0]['last_error'], 'boom 2')
        self.assertIsNotNone(failing[0]['last_success_at'])

    def _fail_run(self, entries, outcomes):
        rec = self.recorder()
        rec.start_run('list', entries)
        for i, entry in enumerate(entries):
            rec.entry(i)
            self.image(rec, HUB + '/' + entry, outcomes[entry], error='err ' + entry)
        rec.finish_run(1)
        self.clock.tick(1000)

    def test_failing_newest_first_never_succeeded_last_and_limit_keeps_newest(self):
        names = ['org/img%02d:1' % i for i in range(6)]
        # img00..img01 never succeed; img02..img05 succeed once, then start failing one run apart.
        self._fail_run(names, {n: ('failed' if i < 2 else 'unchanged') for i, n in enumerate(names)})
        for i in (2, 3, 4, 5):
            self._fail_run(names, {n: ('failed' if (j < 2 or j <= i) else 'unchanged') for j, n in enumerate(names)})
        snap = self.snapshot(failing_limit=20)
        order = [f['image'].split('/')[-1] for f in snap['failing']]
        # Failing since: img05 newest ... img02 oldest, then the never-succeeded img01, img00 (newest first).
        self.assertEqual(order, ['img05:1', 'img04:1', 'img03:1', 'img02:1', 'img01:1', 'img00:1'])
        self.assertEqual(snap['failing_total'], 6)
        self.assertTrue(all(f['last_success_at'] for f in snap['failing'][:4]))
        self.assertTrue(all(not f['last_success_at'] for f in snap['failing'][4:]))
        # With a limit the newest failures survive and the never-succeeded group is cut first.
        cut = self.snapshot(failing_limit=3)
        self.assertEqual([f['image'].split('/')[-1] for f in cut['failing']], ['img05:1', 'img04:1', 'img03:1'])
        self.assertEqual(cut['failing_total'], 6)

    def test_new_failure_of_new_image_is_not_cut_by_the_limit(self):
        old = ['org/old%02d:1' % i for i in range(21)]
        fresh = 'org/brandnew:1'
        # 21 images succeed once, then keep failing for two runs (so they have a past success).
        self._fail_run(old, {n: 'unchanged' for n in old})
        for _ in range(2):
            self._fail_run(old, {n: 'failed' for n in old})
        # A newly listed image fails its first check in the latest run.
        both = old + [fresh]
        self._fail_run(both, {n: 'failed' for n in both})
        snap = self.snapshot(failing_limit=20)
        self.assertEqual(snap['runs'][0]['new_failures'], 1)
        self.assertEqual(snap['failing_total'], 22)
        self.assertEqual(len(snap['failing']), 20)
        self.assertEqual(snap['failing'][0]['image'], HUB + '/' + fresh)
        self.assertIsNone(snap['failing'][0]['last_success_at'])
        self.assertEqual(snap['failing'][0]['consecutive_failures'], 1)

    def test_idle_next_is_first_entries_of_latest_run(self):
        self.first_run()
        snap = self.snapshot(next_limit=2)
        self.assertEqual(snap['sync']['state'], 'idle')
        self.assertEqual(snap['next_basis'], 'last_run')
        self.assertEqual(snap['next'], [{'entry': 'ubuntu:latest', 'kind': 'entry'},
                                        {'entry': 'org/tool:*', 'kind': 'wildcard', 'last_tag_count': 2}])
        self.assertEqual(snap['next_remaining_entries'], 3)
        json.dumps(snap)

    def test_running_next_has_no_basis(self):
        self.first_run()
        rec = self.recorder()
        rec.start_run('list', ['ubuntu:latest', 'debian:stable'])
        rec.entry(0)
        rec.image_start(HUB + '/library/ubuntu:latest')
        snap = self.snapshot()
        self.assertNotIn('next_basis', snap)
        self.assertEqual(snap['next'], [{'entry': 'debian:stable', 'kind': 'entry'}])

    def test_tag_listing_failure_streak_resets(self):
        glob = HUB + '/org/tool:*'
        for listing_works in (False, True, False):
            rec = self.recorder()
            rec.start_run('list', ['org/tool:*'])
            rec.entry(0)
            if listing_works:
                rec.expanded(glob, ['1.0'])
                self.image(rec, HUB + '/org/tool:1.0', 'unchanged')
            else:
                rec.expand_failed(glob, 'ConnectionError: timed out')
            rec.finish_run(0)
            self.clock.tick(1000)
        failing = self.snapshot()['failing']
        self.assertEqual(len(failing), 1)
        self.assertEqual((failing[0]['image'], failing[0]['outcome'], failing[0]['consecutive_failures']),
                         (glob, 'expand_failed', 1))
        self.assertNotIn('expanded', [r['outcome'] for r in self.snapshot()['recent']])

    def test_new_entries_time_to_publish(self):
        rec = self.recorder()
        rec.start_run('list', ['ubuntu:latest'])
        rec.entry(0)
        self.image(rec, HUB + '/library/ubuntu:latest', 'unchanged')
        rec.finish_run(0)
        self.clock.tick(1000)
        rec = self.recorder()
        rec.start_run('list', ['ubuntu:latest', 'org/new:1'])
        rec.entry(0)
        self.image(rec, HUB + '/library/ubuntu:latest', 'unchanged')
        rec.entry(1)
        self.image(rec, HUB + '/org/new:1', 'built', build=60)
        rec.finish_run(0)
        new = self.snapshot()['stats']['new_entries']
        self.assertEqual([n['entry'] for n in new], ['org/new:1'])  # ubuntu was there when tracking began
        self.assertAlmostEqual(new[0]['time_to_publish_s'], 63, delta=1)

    def test_prune_keeps_changes_and_latest_success(self):
        self.first_run()
        self.clock.tick(10 * 86400)
        conn = sync_status.connect(self.db)
        deleted = sync_status.prune(conn, now=self.clock())
        conn.close()
        self.assertEqual(deleted['unchanged'], 0)  # each remaining row is its image's latest result
        self.assertEqual(len(self.rows("SELECT * FROM image_runs")), 5)  # 4 checks + wildcard marker
        self.assertEqual(len(self.rows("SELECT * FROM run_entries")), 0)
        self.assertEqual(len(self.rows("SELECT * FROM runs")), 1)

        rec = self.recorder()
        rec.start_run('list', ['org/tool:1.0'])
        rec.entry(0)
        self.image(rec, HUB + '/org/tool:1.0', 'unchanged')
        rec.finish_run(0)
        self.clock.tick(10 * 86400)
        conn = sync_status.connect(self.db)
        deleted = sync_status.prune(conn, now=self.clock())
        conn.close()
        self.assertEqual(deleted['unchanged'], 1)  # the older of the two unchanged rows

    def test_window_stats(self):
        self.first_run()
        w = self.snapshot()['stats']['windows']['24h']
        self.assertEqual((w['runs'], w['built'], w['relinked'], w['checks'], w['failing_images']), (1, 1, 1, 4, 1))
        self.assertEqual(w['build_s']['p50'], 100)
        daily = self.snapshot()['stats']['daily']
        self.assertEqual(len(daily), 30)
        self.assertEqual(daily[-1]['built'], 1)


HOUR = 3600
# A full automatic garbage collection inside a publish: 3h 42m 7s in all.
GC = [('gc', 2), ('gc_marking', 3 * HOUR), ('gc_sweeping', 40 * 60), ('gc_finishing', 125)]


class SlowestPublishesTest(Base):
    """stats.slowest_publishes_7d: the slowest publishes of the last 7 days, ranked by the image's
    own publish time, without the garbage collection that CVMFS ran inside some of them."""

    def publish(self, rec, image, outcome, stages, build=None, size=None, items=None):
        """One image whose publish goes through `stages` [(name, seconds)], as the sync drives it."""
        rec.image_start(image)
        rec.attempt(1)
        rec.phase('manifest')
        self.clock.tick(1)
        rec.phase_done()
        rec.info(image_hash='sha256:%s' % image, compressed_bytes=size, items_total=items)
        if build is not None:
            rec.phase('build')
            self.clock.tick(build)
            rec.phase_done()
        rec.note(outcome)
        rec.phase('publish')
        for name, seconds in stages:
            rec.publish_stage(name)
            self.clock.tick(seconds)
        rec.publish_done()
        rec.phase_done()
        rec.image_end(0)

    def slowest(self):
        return self.snapshot()['stats']['slowest_publishes_7d']

    def test_ranked_without_garbage_collection(self):
        rec = self.recorder()
        rec.start_run('list', ['a:1', 'b:1'])
        rec.entry(0)
        self.publish(rec, HUB + '/org/a:1', 'built', [('processing', 600), ('signing', 1)], build=50,
                     size=9000, items=64547)
        rec.entry(1)
        # Longer in all, but most of it was garbage collection.
        self.publish(rec, HUB + '/org/b:1', 'built', [('processing', 300)] + GC + [('remounting', 2)], build=40)
        rec.finish_run(0)
        rows = self.slowest()
        self.assertEqual([r['image'] for r in rows], [HUB + '/org/a:1', HUB + '/org/b:1'])
        a, b = rows
        self.assertEqual(a, {'image': HUB + '/org/a:1', 'outcome': 'built', 'publish_s': 601,
                             'finished_at': sync_status._iso(self.clock() - 300 - sum(s for _, s in GC) - 2 - 41),
                             'compressed_bytes': 9000, 'items_total': 64547})
        self.assertEqual(b['publish_s'], 302)                       # processing and remounting
        self.assertEqual(b['gc_s'], sum(s for _, s in GC))
        self.assertEqual(b['outcome'], 'built')

    def test_gc_s_only_when_there_was_garbage_collection(self):
        rec = self.recorder()
        rec.start_run('list', ['a:1'])
        rec.entry(0)
        self.publish(rec, HUB + '/org/a:1', 'built', [('processing', 60)], build=5)
        self.publish(rec, HUB + '/org/old:1', 'built', [('processing', 30), ('gc', 1200)], build=5)
        rec.finish_run(0)
        rows = {r['image']: r for r in self.slowest()}
        self.assertNotIn('gc_s', rows[HUB + '/org/a:1'])
        self.assertEqual(rows[HUB + '/org/old:1']['gc_s'], 1200)   # older code: one gc stage for all of it
        self.assertEqual(rows[HUB + '/org/old:1']['publish_s'], 30)
        # Unknown size and item count are left out rather than sent as null.
        self.assertNotIn('compressed_bytes', rows[HUB + '/org/a:1'])
        self.assertNotIn('items_total', rows[HUB + '/org/a:1'])

    def test_relinks_are_included_and_the_cleanup_publish_is_not(self):
        rec = self.recorder()
        rec.start_run('list', ['a:1', 'b:1'])
        rec.entry(0)
        self.publish(rec, HUB + '/org/a:1', 'built', [('processing', 100)], build=900, size=10)
        rec.entry(1)
        self.publish(rec, HUB + '/org/b:latest', 'relinked', [('processing', 400)], size=20)
        self.image(rec, HUB + '/org/c:1', 'unchanged')
        rec.run_phase('cleanup')
        rec.publish_stage('committing')                              # the publish at the end of the run
        self.clock.tick(5000)
        rec.publish_done()
        rec.finish_run(0)
        rows = self.slowest()
        self.assertEqual([(r['image'], r['outcome'], r['publish_s']) for r in rows],
                         [(HUB + '/org/b:latest', 'relinked', 400), (HUB + '/org/a:1', 'built', 100)])
        self.assertEqual(rows[0]['compressed_bytes'], 20)

    def test_window_and_limit(self):
        rec = self.recorder()
        rec.start_run('list', ['a:1'])
        rec.entry(0)
        self.publish(rec, HUB + '/org/old:1', 'built', [('processing', 9000)], build=1)
        self.clock.tick(7 * 86400)
        for n in range(7):
            relink = n % 2 == 1
            self.publish(rec, HUB + '/org/n:%d' % n, 'relinked' if relink else 'built', [('processing', 10 * (n + 1))],
                         build=None if relink else 1)
        rec.finish_run(0)
        rows = self.slowest()
        self.assertEqual([r['image'] for r in rows], [HUB + '/org/n:%d' % n for n in (6, 5, 4, 3, 2)])
        self.assertEqual([r['publish_s'] for r in rows], [70, 60, 50, 40, 30])

    def test_database_without_publish_stages(self):
        # A database from before publish stages and item counts (schema 1): publish_s as it is.
        import sqlite3
        from test_publish_stages import V1_SCHEMA
        conn = sqlite3.connect(self.db)
        conn.executescript(V1_SCHEMA)
        conn.commit()
        conn.close()
        with mock.patch.object(sync_status, 'migrate', lambda conn: []), \
                mock.patch.object(sync_status, 'SCHEMA', V1_SCHEMA):
            self.first_run()
        rows = self.slowest()
        self.assertEqual(rows, [
            {'image': HUB + '/library/ubuntu:latest', 'outcome': 'built', 'publish_s': 20,
             'finished_at': rows[0]['finished_at'], 'compressed_bytes': 5000},
            {'image': HUB + '/org/tool:2.0', 'outcome': 'relinked', 'publish_s': 5,
             'finished_at': rows[1]['finished_at']},
        ])

    def test_slowest_builds_is_unchanged(self):
        # Pages from before this change read stats.slowest_builds_7d: same rows, same fields.
        rec = self.recorder()
        rec.start_run('list', ['a:1'])
        rec.entry(0)
        self.publish(rec, HUB + '/org/a:1', 'built', [('processing', 10)], build=100, size=7)
        self.publish(rec, HUB + '/org/b:1', 'built', [('processing', 5000)] + GC, build=300)
        self.publish(rec, HUB + '/org/c:1', 'relinked', [('processing', 9000)])
        rec.finish_run(0)
        builds = self.snapshot()['stats']['slowest_builds_7d']
        self.assertEqual([(r['image'], r['build_s']) for r in builds], [(HUB + '/org/b:1', 300), (HUB + '/org/a:1', 100)])
        self.assertEqual(set(builds[0]), {'image', 'build_s', 'finished_at', 'compressed_bytes'})
        self.assertIsNone(builds[0]['compressed_bytes'])
        self.assertEqual(builds[1]['compressed_bytes'], 7)


class EntriesTest(Base):
    def entries(self, **kwargs):
        conn = sync_status.connect(self.db, readonly=True)
        try:
            return sync_status.build_entries(conn, now=self.clock(), **kwargs)
        finally:
            conn.close()

    def test_empty_database(self):
        conn = sync_status.connect(self.db)
        conn.close()
        doc = self.entries()
        self.assertEqual(doc['schema'], sync_status.ENTRIES_SCHEMA)
        self.assertEqual(doc['entries'], [])
        self.assertTrue(doc['generated_at'].endswith('Z'))

    def test_one_record_per_entry_in_list_order(self):
        self.first_run()
        doc = self.entries()
        self.assertEqual(doc['schema'], 1)
        self.assertEqual([(e['n'], e['e'], e['w']) for e in doc['entries']],
                         [(1, 'ubuntu:latest', False), (2, 'org/tool:*', True), (3, 'ghcr.io/org/app:v1', False)])
        ubuntu, tool, app = doc['entries']
        self.assertEqual(len(ubuntu['t']), 1)
        item = ubuntu['t'][0]
        self.assertEqual(item['i'], HUB + '/library/ubuntu:latest')
        self.assertEqual(item['p'], '/cvmfs/singularity.opensciencegrid.org/library/ubuntu:latest')
        self.assertEqual(item['o'], 'built')
        self.assertEqual(item['c'], sync_status._iso(T0 + 1 + 100 + 20))  # manifest 1 + build + publish
        self.assertEqual(item['u'], item['c'])
        self.assertNotIn('f', item)
        self.assertNotIn('x', item)

    def test_wildcard_tags_listed_with_outcome_and_publication(self):
        self.first_run()
        tool = self.entries()['entries'][1]
        self.assertEqual([(t['i'], t['o']) for t in tool['t']],
                         [(HUB + '/org/tool:1.0', 'unchanged'), (HUB + '/org/tool:2.0', 'relinked')])
        self.assertNotIn('u', tool['t'][0])      # never built or linked on record
        self.assertIn('u', tool['t'][1])         # linked
        self.assertEqual(tool['t'][1]['p'], '/cvmfs/singularity.opensciencegrid.org/org/tool:2.0')

    def test_registry_and_nested_repository_paths(self):
        self.assertEqual(sync_status.cvmfs_path('ghcr.io/org/sub/app:v1', 'repo.example'),
                         '/cvmfs/repo.example/org/sub/app:v1')
        self.assertEqual(sync_status.cvmfs_path(HUB + '/library/ubuntu:latest', 'r'), '/cvmfs/r/library/ubuntu:latest')
        self.first_run()
        app = self.entries(repository='other.repo')['entries'][2]['t'][0]
        self.assertEqual(app['p'], '/cvmfs/other.repo/org/app:v1')

    def test_failing_image_has_start_and_error_only_while_failing(self):
        entries = ['org/a:1', 'org/b:1']
        for a, b in (('unchanged', 'unchanged'), ('failed', 'unchanged'), ('failed', 'failed')):
            rec = self.recorder()
            rec.start_run('list', entries)
            rec.entry(0)
            self.image(rec, HUB + '/org/a:1', a, error='RuntimeError: boom')
            rec.entry(1)
            self.image(rec, HUB + '/org/b:1', b, error='ConnectionError: down')
            rec.finish_run(1)
            self.clock.tick(1000)
        a, b = [e['t'][0] for e in self.entries()['entries']]
        self.assertEqual((a['o'], a['x']), ('failed', 'RuntimeError: boom'))
        self.assertEqual((b['o'], b['x']), ('failed', 'ConnectionError: down'))
        # a started failing one run before b.
        self.assertLess(a['f'], b['f'])
        # The snapshot agrees about who is failing and since when.
        failing = {f['image']: f['failing_since'] for f in self.snapshot()['failing']}
        self.assertEqual(failing, {HUB + '/org/a:1': a['f'], HUB + '/org/b:1': b['f']})
        # Recovery clears both fields.
        rec = self.recorder()
        rec.start_run('list', entries)
        rec.entry(0)
        self.image(rec, HUB + '/org/a:1', 'unchanged')
        rec.entry(1)
        self.image(rec, HUB + '/org/b:1', 'unchanged')
        rec.finish_run(0)
        for item in [e['t'][0] for e in self.entries()['entries']]:
            self.assertEqual(item['o'], 'unchanged')
            self.assertNotIn('f', item)
            self.assertNotIn('x', item)

    def test_tag_listing_failure_is_attached_to_its_wildcard(self):
        glob = HUB + '/org/tool:*'
        rec = self.recorder()
        rec.start_run('list', ['org/tool:*'])
        rec.entry(0)
        rec.expand_failed(glob, 'ConnectionError: Max retries exceeded')
        rec.finish_run(1)
        item = self.entries()['entries'][0]['t'][0]
        self.assertEqual((item['i'], item['o'], item['x']), (glob, 'expand_failed', 'ConnectionError: Max retries exceeded'))
        self.assertNotIn('p', item)  # a glob has no path
        # Once listing works again the marker row hides the failure and the tags show.
        self.clock.tick(1000)
        rec = self.recorder()
        rec.start_run('list', ['org/tool:*'])
        rec.entry(0)
        rec.expanded(glob, ['1.0'])
        self.image(rec, HUB + '/org/tool:1.0', 'unchanged')
        rec.finish_run(0)
        self.assertEqual([t['i'] for t in self.entries()['entries'][0]['t']], [HUB + '/org/tool:1.0'])

    def test_new_and_removed_entries(self):
        self.first_run()
        self.clock.tick(1000)
        rec = self.recorder()
        # org/app:v1 was removed from the list, org/new:1 was added and not checked yet.
        rec.start_run('list', ['ubuntu:latest', 'org/tool:*', 'org/new:1'])
        rec.entry(0)
        doc = self.entries()
        self.assertEqual([e['e'] for e in doc['entries']], ['ubuntu:latest', 'org/tool:*', 'org/new:1'])
        new = doc['entries'][2]
        self.assertEqual(new['t'], [{'i': HUB + '/org/new:1', 'p': '/cvmfs/singularity.opensciencegrid.org/org/new:1'}])
        images = [t['i'] for e in doc['entries'] for t in e['t']]
        self.assertNotIn('ghcr.io/org/app:v1', images)

    def test_aborted_check_is_ignored_and_json_serialisable(self):
        self.first_run()
        rec = self.recorder()
        rec.start_run('list', ['ubuntu:latest'])
        rec.entry(0)
        rec.image_start(HUB + '/library/ubuntu:latest')   # killed mid check
        self.clock.tick(60)
        rec = self.recorder()
        rec.start_run('list', ['ubuntu:latest'])          # marks the killed run aborted
        item = self.entries()['entries'][0]['t'][0]
        self.assertEqual(item['o'], 'built')              # the earlier real result, not 'aborted'
        json.dumps(self.entries())

    def test_realistic_size_and_speed(self):
        import time as _time
        entries = ['ns%d/img%d:%s' % (i % 40, i, '*' if i % 5 == 0 else 'latest') for i in range(588)]
        rec = self.recorder()
        with rec.batch():
            for run in range(3):
                rec.start_run('https://example.org/list', entries)
                for idx, entry in enumerate(entries):
                    rec.entry(idx)
                    base = HUB + '/' + entry.rsplit(':', 1)[0]
                    if entry.endswith('*'):
                        tags = ['v1.%d.%d' % (a, b) for a in range(3) for b in range(5)][:int(11 + idx % 5)]
                        rec.expanded(base + ':*', tags)
                        names = [base + ':' + t for t in tags]
                    else:
                        names = [base + ':latest']
                    for name in names:
                        self.image(rec, name, 'unchanged', manifest=0.01)
                rec.finish_run(0)
                self.clock.tick(900)
        started = _time.time()
        doc = self.entries()
        elapsed = _time.time() - started
        images = sum(len(e['t']) for e in doc['entries'])
        self.assertEqual(len(doc['entries']), 588)
        self.assertGreater(images, 1200)
        raw = json.dumps(doc, separators=(',', ':')).encode()
        self.assertLess(len(raw), 600 * 1024)
        self.assertLess(len(gzip.compress(raw)), 80 * 1024)
        self.assertLess(elapsed, 3.0)
        self.assertEqual([e['n'] for e in doc['entries']], list(range(1, 589)))


class RunCountsTest(Base):
    def run_with(self, failing, entries=None, listing_fails=False):
        entries = entries or ['org/a:1', 'org/b:1', 'org/c:1']
        rec = self.recorder()
        rec.start_run('list', entries)
        for i, entry in enumerate(entries):
            rec.entry(i)
            self.image(rec, HUB + '/' + entry, 'failed' if entry in failing else 'unchanged', error='boom')
        if listing_fails:
            rec.entry(0)
            rec.expand_failed(HUB + '/org/w:*', 'ConnectionError: Max retries exceeded')
        rec.finish_run(1 if failing else 0)
        self.clock.tick(1000)
        return rec

    def test_new_failures_per_run(self):
        self.run_with({'org/a:1'})                     # run 1: first run, nothing to compare with
        self.run_with({'org/a:1', 'org/b:1'})          # run 2: b is new
        self.run_with({'org/a:1', 'org/b:1'})          # run 3: nothing new
        self.run_with({'org/b:1', 'org/c:1'})          # run 4: c is new, a recovered
        runs = {r['run_id']: r for r in self.snapshot()['runs']}
        self.assertNotIn('new_failures', runs[1])
        self.assertEqual([runs[i]['new_failures'] for i in (2, 3, 4)], [1, 0, 1])
        self.assertEqual([runs[i]['failed'] for i in (2, 3, 4)], [2, 2, 2])

    def test_running_run_compares_with_last_completed(self):
        self.run_with({'org/a:1'})
        rec = self.recorder()
        rec.start_run('list', ['org/a:1', 'org/b:1'])
        rec.entry(0)
        self.image(rec, HUB + '/org/a:1', 'failed', error='boom')
        rec.entry(1)
        self.image(rec, HUB + '/org/b:1', 'failed', error='boom')
        runs = self.snapshot()['runs']
        self.assertEqual((runs[0]['state'], runs[0]['new_failures']), ('running', 1))

    def test_aborted_and_dry_runs_have_no_new_failures(self):
        self.run_with({'org/a:1'})
        rec = self.recorder()
        rec.start_run('list', ['org/a:1'], dry_run=True)
        rec.entry(0)
        self.image(rec, HUB + '/org/a:1', 'failed', error='boom')
        rec.finish_run(1)
        rec = self.recorder()
        rec.start_run('list', ['org/a:1'])
        rec.entry(0)
        self.image(rec, HUB + '/org/a:1', 'failed', error='boom')
        self.clock.tick(5)
        rec = self.recorder()
        rec.start_run('list', ['org/a:1'])   # run 3 was killed
        runs = {r['run_id']: r for r in self.snapshot()['runs']}
        self.assertNotIn('new_failures', runs[2])
        self.assertEqual(runs[3]['state'], 'aborted')
        self.assertNotIn('new_failures', runs[3])

    def test_expand_failed_counts_are_reported(self):
        self.run_with({'org/a:1'}, listing_fails=True)
        self.run_with({'org/a:1'})
        snap = self.snapshot()
        runs = {r['run_id']: r for r in snap['runs']}
        self.assertEqual(runs[1]['failed'], 2)
        self.assertEqual(runs[1]['expand_failed'], 1)
        self.assertNotIn('expand_failed', runs[2])
        rec = self.recorder()
        rec.start_run('list', ['org/w:*'])
        rec.entry(0)
        rec.expand_failed(HUB + '/org/w:*', 'ConnectionError: x')
        progress = self.snapshot()['sync']['progress']
        self.assertEqual((progress['failed'], progress['expand_failed']), (1, 1))

    def test_new_entry_position_in_list(self):
        self.run_with(set(), ['ubuntu:latest'])
        self.run_with(set(), ['ubuntu:latest', 'org/x:1', 'org/new:1'])
        new = self.snapshot()['stats']['new_entries']
        self.assertEqual({n['entry']: n['position'] for n in new}, {'org/x:1': 2, 'org/new:1': 3})


class HelperTest(unittest.TestCase):
    def test_sanitize_error(self):
        s = sync_status.sanitize_error
        self.assertEqual(s(ValueError('bad\nsecond line')), 'ValueError: bad')
        self.assertEqual(s('GET https://user:pw@host/x?token=abc failed'), 'GET https://host/x?... failed')
        self.assertEqual(s('password=hunter2 rest'), 'password=<redacted> rest')
        self.assertNotIn('abcdefghijklmnop', s('Authorization: Bearer abcdefghijklmnop'))
        self.assertNotIn('abcdefghijklmnop', s('header Bearer abcdefghijklmnop'))
        self.assertEqual(len(s('x' * 500)), 200)
        self.assertIsNone(s(None))
        self.assertEqual(s(KeyError()), 'KeyError')

    def test_image_names(self):
        self.assertEqual(sync_status.normalize_image('ubuntu'), HUB + '/library/ubuntu:latest')
        self.assertEqual(sync_status.normalize_image('org/img:1'), HUB + '/org/img:1')
        self.assertEqual(sync_status.normalize_image('ghcr.io/org/img'), 'ghcr.io/org/img:latest')
        self.assertEqual(sync_status.short_image(HUB + '/library/ubuntu:latest'), 'ubuntu:latest')
        self.assertEqual(sync_status.short_image('ghcr.io/org/img:1'), 'ghcr.io/org/img:1')

    def test_manifest_size(self):
        self.assertEqual(sync_status.manifest_size({'layers': [{'size': 3}, {'size': 4}]}), 7)
        self.assertIsNone(sync_status.manifest_size({'manifests': []}))
        self.assertIsNone(sync_status.manifest_size(None))


class DashboardTest(unittest.TestCase):
    def test_dashboard_script_parses(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node not installed')
        with open(os.path.join(ROOT, 'status', 'index.html')) as fp:
            html = fp.read()
        script = html[html.index('<script>') + len('<script>'):html.index('</script>')]
        with tempfile.NamedTemporaryFile('w', suffix='.js', delete=False) as fp:
            fp.write(script)
        try:
            result = subprocess.run([node, '--check', fp.name], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        finally:
            os.unlink(fp.name)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_dashboard_never_uses_innerhtml(self):
        with open(os.path.join(ROOT, 'status', 'index.html')) as fp:
            self.assertNotIn('innerHTML', fp.read())


class FakeHub(object):
    """Stands in for dockerhub.DockerHub: serves manifests from a dict."""
    manifests = {}

    def __init__(self, url=None, namespace=None, repo=None, **kwargs):
        self.registry = url.split('://', 1)[-1]

    def manifest(self, user, repository, tag, head=False):
        key = '%s/%s/%s:%s' % (self.registry, user, repository, tag)
        if key not in self.manifests:
            raise RuntimeError('404 Client Error: Not Found for url: https://%s/v2/%s/%s/manifests/%s'
                               % (self.registry, user, repository, tag))
        manifest = self.manifests[key]
        if head:
            return mock.Mock(headers={'docker-content-digest': 'sha256:' + json.dumps(manifest, sort_keys=True)})
        return manifest


class SyncIntegrationTest(Base):
    """Drive the real cvmfs-singularity-sync with registry and singularity stubbed out."""

    @classmethod
    def setUpClass(cls):
        try:
            import requests, furl, sqlitedict  # noqa: F401
        except ImportError as exc:
            raise unittest.SkipTest('sync dependencies missing: %s' % exc)
        cls.sync = load_script('cvmfs_singularity_sync', 'cvmfs-singularity-sync')

    def setUp(self):
        super(SyncIntegrationTest, self).setUp()
        self.rootfs = os.path.join(self.tmp, 'rootfs')
        os.makedirs(self.rootfs)
        self.listfile = os.path.join(self.tmp, 'docker_images.txt')
        self.tags = {'org/tool': ['1.0', '2.0']}
        FakeHub.manifests = {
            HUB + '/library/ubuntu:latest': {'schemaVersion': 2, 'layers': [{'digest': 'sha256:u1', 'size': 100}]},
            HUB + '/org/tool:1.0': {'schemaVersion': 2, 'layers': [{'digest': 'sha256:t1', 'size': 50}]},
            # Same content as 1.0: published by linking to the existing image.
            HUB + '/org/tool:2.0': {'schemaVersion': 2, 'layers': [{'digest': 'sha256:t1', 'size': 50}]},
        }
        with open(self.listfile, 'w') as fp:
            fp.write('# test list\nubuntu:latest\n\norg/tool:*\norg/broken:1.0\n')

    def fake_get_tags(self, namespace, repo, registry=None, auth=None):
        key = '%s/%s' % (namespace, repo)
        if key not in self.tags:
            raise RuntimeError('tag listing failed')
        return self.tags[key]

    @staticmethod
    def fake_singularity(cmd, env=None):
        os.makedirs(cmd[-2])
        return subprocess.CompletedProcess(cmd, 0)

    def run_sync(self):
        argv = ['cvmfs-singularity-sync', '--images-file', self.listfile, '--rootfs', self.rootfs,
                '--status-db', self.db, '--no-token']
        with mock.patch.object(sys, 'argv', argv), \
                mock.patch.object(self.sync.dockerhub, 'DockerHub', FakeHub), \
                mock.patch.object(self.sync, 'get_tags', self.fake_get_tags), \
                mock.patch.object(self.sync.subprocess, 'run', self.fake_singularity), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return self.sync.run()

    def outcomes(self, run_id):
        return {r['image']: r['outcome'] for r in
                self.rows("SELECT image, outcome FROM image_runs WHERE run_id = ? AND outcome != 'expanded'",
                          run_id)}

    def test_outcomes_across_runs(self):
        self.assertEqual(self.run_sync(), 1)  # org/broken fails
        self.assertEqual(self.outcomes(1), {
            HUB + '/library/ubuntu:latest': 'built',
            HUB + '/org/tool:1.0': 'built',
            HUB + '/org/tool:2.0': 'relinked',
            HUB + '/org/broken:1.0': 'failed',
        })
        broken = self.rows("SELECT * FROM image_runs WHERE image = ?", HUB + '/org/broken:1.0')[0]
        self.assertEqual(broken['attempts'], 3)
        self.assertIn('404 Client Error', broken['error'])
        built = self.rows("SELECT * FROM image_runs WHERE image = ?", HUB + '/library/ubuntu:latest')[0]
        self.assertEqual(built['compressed_bytes'], 100)
        self.assertIsNotNone(built['build_s'])

        self.run_sync()
        self.assertEqual(set(self.outcomes(2).values()), {'unchanged', 'failed'})

        FakeHub.manifests[HUB + '/library/ubuntu:latest'] = {
            'schemaVersion': 2, 'layers': [{'digest': 'sha256:u2', 'size': 120}]}
        del self.tags['org/tool']
        self.run_sync()
        outcomes = self.outcomes(3)
        self.assertEqual(outcomes[HUB + '/library/ubuntu:latest'], 'built')
        self.assertEqual(outcomes[HUB + '/org/tool:*'], 'expand_failed')

        runs = self.rows("SELECT * FROM runs ORDER BY run_id")
        self.assertEqual([r['state'] for r in runs], ['completed'] * 3)
        self.assertTrue(all(r['cleanup_started_at'] for r in runs))
        snap = self.snapshot(now=runs[-1]['finished_at'])
        by_image = {f['image']: f for f in snap['failing']}
        self.assertEqual(by_image[HUB + '/org/broken:1.0']['consecutive_failures'], 3)
        self.assertEqual(snap['failing'][-1]['image'], HUB + '/org/broken:1.0')  # never succeeded: last

    def test_multi_platform_size_and_item_count(self):
        # tool:1.0 and tool:2.0 are the same OCI index: built once, then relinked.
        index = {'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.index.v1+json', 'manifests': [
            {'digest': 'sha256:arm', 'platform': {'os': 'linux', 'architecture': 'arm64'}},
            {'digest': 'sha256:amd', 'platform': {'os': 'linux', 'architecture': 'amd64'}}]}
        FakeHub.manifests[HUB + '/org/tool:1.0'] = index
        FakeHub.manifests[HUB + '/org/tool:2.0'] = index
        FakeHub.manifests[HUB + '/org/tool:sha256:amd'] = {
            'schemaVersion': 2, 'layers': [{'digest': 'sha256:l1', 'size': 700}, {'digest': 'sha256:l2', 'size': 77}]}
        requested = []
        real_manifest = FakeHub.manifest

        def counting(hub, user, repository, tag, head=False):
            requested.append((tag, head))
            return real_manifest(hub, user, repository, tag, head=head)

        def singularity_with_files(cmd, env=None):
            os.makedirs(os.path.join(cmd[-2], 'etc'))
            open(os.path.join(cmd[-2], 'etc', 'hostname'), 'w').close()
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch.object(FakeHub, 'manifest', counting), \
                mock.patch.object(self, 'fake_singularity', singularity_with_files):
            self.run_sync()
        rows = {r['image']: r for r in self.rows("SELECT * FROM image_runs WHERE run_id = 1")}
        built, relinked = rows[HUB + '/org/tool:1.0'], rows[HUB + '/org/tool:2.0']
        self.assertEqual((built['outcome'], relinked['outcome']), ('built', 'relinked'))
        self.assertEqual(built['compressed_bytes'], 777)
        self.assertEqual(relinked['compressed_bytes'], 777)
        # The image is still identified by the index's own digest: its path in CVMFS is unchanged.
        digest = 'sha256:' + json.dumps(index, sort_keys=True)
        self.assertEqual(built['image_hash'], digest)
        self.assertEqual(os.readlink(os.path.join(self.rootfs, 'org', 'tool:1.0')),
                         os.readlink(os.path.join(self.rootfs, 'org', 'tool:2.0')))
        # Sandbox entries: the root, etc, etc/hostname and the srv and cvmfs the sync adds.
        self.assertEqual(built['items_total'], 5)
        self.assertEqual(built['phases_ran'], 'manifest,build')
        self.assertEqual(relinked['phases_ran'], 'manifest')
        self.assertEqual(requested.count(('sha256:amd', False)), 2)

        # Unchanged the second time: no extra request.
        requested[:] = []
        with mock.patch.object(FakeHub, 'manifest', counting):
            self.run_sync()
        self.assertNotIn(('sha256:amd', False), requested)

    def test_without_status_db_no_extra_work(self):
        index = {'schemaVersion': 2, 'manifests': [
            {'digest': 'sha256:amd', 'platform': {'os': 'linux', 'architecture': 'amd64'}}]}
        FakeHub.manifests[HUB + '/org/tool:1.0'] = index
        requested = []
        real_manifest = FakeHub.manifest

        def counting(hub, user, repository, tag, head=False):
            requested.append(tag)
            return real_manifest(hub, user, repository, tag, head=head)
        argv = ['cvmfs-singularity-sync', '--images-file', self.listfile, '--rootfs', self.rootfs, '--no-token']
        with mock.patch.object(sys, 'argv', argv), \
                mock.patch.object(self.sync.dockerhub, 'DockerHub', FakeHub), \
                mock.patch.object(FakeHub, 'manifest', counting), \
                mock.patch.object(self.sync, 'get_tags', self.fake_get_tags), \
                mock.patch.object(self.sync.subprocess, 'run', self.fake_singularity), \
                mock.patch.object(self.sync, 'STATUS', sync_status.NullRecorder()), \
                mock.patch.object(sync_status, 'count_tree', side_effect=AssertionError('counted')), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.sync.run(), 1)
        self.assertNotIn('sha256:amd', requested)

    def test_without_status_db_nothing_is_written(self):
        argv = ['cvmfs-singularity-sync', '--images-file', self.listfile, '--rootfs', self.rootfs, '--no-token']
        with mock.patch.object(sys, 'argv', argv), \
                mock.patch.object(self.sync.dockerhub, 'DockerHub', FakeHub), \
                mock.patch.object(self.sync, 'get_tags', self.fake_get_tags), \
                mock.patch.object(self.sync.subprocess, 'run', self.fake_singularity), \
                mock.patch.object(self.sync, 'STATUS', sync_status.NullRecorder()), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.sync.run(), 1)
        self.assertFalse(os.path.exists(self.db))


class CliTest(Base):
    @classmethod
    def setUpClass(cls):
        cls.cli = load_script('cvmfs_sync_status', 'cvmfs-sync-status')

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.cli.main(['--db', self.db, '--no-liveness'] + list(args))
        return rc, out.getvalue()

    def test_read_commands(self):
        self.first_run()
        rc, out = self.run_cli('show')
        self.assertEqual(rc, 0)
        self.assertIn('IDLE', out)
        self.assertIn('ubuntu:latest', out)
        rc, out = self.run_cli('json')
        self.assertEqual(json.loads(out)['schema'], sync_status.SNAPSHOT_SCHEMA)
        rc, out = self.run_cli('recent', '--all')
        self.assertIn('unchanged', out)
        rc, out = self.run_cli('runs')
        self.assertIn('#1', out)
        rc, out = self.run_cli('image', 'ubuntu')
        self.assertIn('built', out)

    def test_export_local_only(self):
        self.first_run()
        out = os.path.join(self.tmp, 'public')
        rc, _ = self.run_cli('export', '--out', out, '--no-prune')
        self.assertEqual(rc, 0)
        with open(os.path.join(out, 'status.json')) as fp:
            self.assertEqual(json.load(fp)['sync']['state'], 'idle')
        self.assertTrue(os.path.exists(os.path.join(out, 'index.html')))

    def test_export_to_s3(self):
        try:
            import boto3
            from moto import mock_aws
        except ImportError as exc:
            self.skipTest('boto3/moto missing: %s' % exc)
        self.first_run()
        out = os.path.join(self.tmp, 'public')
        env = {'AWS_ACCESS_KEY_ID': 'test', 'AWS_SECRET_ACCESS_KEY': 'test', 'AWS_DEFAULT_REGION': 'us-east-1'}
        with mock.patch.dict(os.environ, env), mock_aws():
            s3 = boto3.client('s3', region_name='us-east-1')
            s3.create_bucket(Bucket='status')
            rc, _ = self.run_cli('export', '--out', out, '--s3-bucket', 'status', '--s3-prefix', '/sync/',
                                 '--no-prune')
            self.assertEqual(rc, 0)
            obj = s3.get_object(Bucket='status', Key='sync/status.json')
            self.assertEqual(obj['ContentType'], 'application/json; charset=utf-8')
            self.assertEqual(obj['CacheControl'], 'no-cache, max-age=0')
            self.assertEqual(obj['ContentEncoding'], 'gzip')
            self.assertEqual(json.loads(gzip.decompress(obj['Body'].read()))['schema'], sync_status.SNAPSHOT_SCHEMA)
            index = s3.get_object(Bucket='status', Key='sync/index.html')
            self.assertTrue(index['ContentType'].startswith('text/html'))

            # The dashboard is only re-uploaded when it changes.
            s3.delete_object(Bucket='status', Key='sync/index.html')
            self.run_cli('export', '--out', out, '--s3-bucket', 'status', '--s3-prefix', 'sync', '--no-prune')
            keys = [o['Key'] for o in s3.list_objects_v2(Bucket='status')['Contents']]
            self.assertEqual(keys, ['sync/entries.json', 'sync/status.json'])

    def test_export_reports_s3_failure(self):
        try:
            import boto3  # noqa: F401
            from moto import mock_aws
        except ImportError as exc:
            self.skipTest('boto3/moto missing: %s' % exc)
        self.first_run()
        out = os.path.join(self.tmp, 'public')
        env = {'AWS_ACCESS_KEY_ID': 'test', 'AWS_SECRET_ACCESS_KEY': 'test', 'AWS_DEFAULT_REGION': 'us-east-1'}
        err = io.StringIO()
        with mock.patch.dict(os.environ, env), mock_aws(), contextlib.redirect_stderr(err):
            rc, _ = self.run_cli('export', '--out', out, '--s3-bucket', 'no-such-bucket', '--no-prune')
        self.assertEqual(rc, 1)
        self.assertIn('S3 upload', err.getvalue())
        self.assertTrue(os.path.exists(os.path.join(out, 'status.json')))  # local copy still written

    def s3_export(self, *args, extra_env=None):
        """Run export against a mock bucket; returns (rc, s3 client, local status.json bytes, stderr)."""
        import boto3
        from moto import mock_aws
        self.first_run()
        out = os.path.join(self.tmp, 'public')
        env = {'AWS_ACCESS_KEY_ID': 'test', 'AWS_SECRET_ACCESS_KEY': 'test', 'AWS_DEFAULT_REGION': 'us-east-1'}
        env.update(extra_env or {})
        err = io.StringIO()
        with mock.patch.dict(os.environ, env), mock_aws(), contextlib.redirect_stderr(err):
            s3 = boto3.client('s3', region_name='us-east-1')
            s3.create_bucket(Bucket='status')
            rc, _ = self.run_cli('export', '--out', out, '--s3-bucket', 'status', '--no-prune', *args)
            with open(os.path.join(out, 'status.json'), 'rb') as fp:
                local = fp.read()
            keys = [o['Key'] for o in s3.list_objects_v2(Bucket='status').get('Contents', [])]
            objs = {k: s3.get_object(Bucket='status', Key=k) for k in keys}
            objs = {k: (o.get('ContentEncoding'), o['Body'].read()) for k, o in objs.items()}
        return rc, objs, local, err.getvalue()

    def require_s3_libs(self):
        try:
            import boto3  # noqa: F401
            from moto import mock_aws  # noqa: F401
        except ImportError as exc:
            self.skipTest('boto3/moto missing: %s' % exc)

    def test_gzip_bytes(self):
        # Needs no S3 libraries, so it also runs on the sync node (Python 3.6).
        data = b'{"schema": 1}\n' * 100
        out = self.cli.gzip_bytes(data)
        self.assertEqual(gzip.decompress(out), data)
        self.assertEqual(out, self.cli.gzip_bytes(data))  # same bytes, so the same ETag
        self.assertEqual(out[4:8], b'\0\0\0\0')           # the header's mtime field

    def test_export_gzip_by_default(self):
        self.require_s3_libs()
        rc, objs, local, _ = self.s3_export()
        self.assertEqual(rc, 0)
        encoding, body = objs['status.json']
        self.assertEqual(encoding, 'gzip')
        self.assertEqual(gzip.decompress(body), local)
        self.assertIn('index.html', objs)

    def test_export_puts_entries_json_before_status_json(self):
        self.require_s3_libs()
        real_put = self.cli.s3_put
        keys = []

        def recording_put(client, bucket, key, *args, **kwargs):
            keys.append(key)
            return real_put(client, bucket, key, *args, **kwargs)

        with mock.patch.object(self.cli, 's3_put', side_effect=recording_put):
            rc, objs, _, _ = self.s3_export()
        self.assertEqual(rc, 0)
        self.assertEqual(keys[:2], ['entries.json', 'status.json'])
        self.assertLess(keys.index('entries.json'), keys.index('status.json'))

    def test_failed_entries_upload_still_uploads_status_json_and_exits_1(self):
        self.require_s3_libs()
        real_put = self.cli.s3_put
        keys = []

        def failing_put(client, bucket, key, *args, **kwargs):
            keys.append(key)
            if key == 'entries.json':
                raise RuntimeError('boom')
            return real_put(client, bucket, key, *args, **kwargs)

        with mock.patch.object(self.cli, 's3_put', side_effect=failing_put):
            rc, objs, local, err = self.s3_export()
        self.assertEqual(rc, 1)
        self.assertEqual(keys[:2], ['entries.json', 'status.json'])
        self.assertNotIn('entries.json', objs)
        self.assertIn('status.json', objs)
        self.assertIn('index.html', objs)
        # entries_url stays: the previous entries.json may still be in the bucket.
        self.assertEqual(json.loads(gzip.decompress(objs['status.json'][1]))['entries_url'], 'entries.json')
        self.assertIn('entries.json', err)
        self.assertIn('failed', err)

    def test_export_writes_and_uploads_entries_json(self):
        self.require_s3_libs()
        # A clock that moves 1000 s on every reading: the two files only agree if the exporter
        # reads the clock once for both.
        ticks = iter(range(int(time.time()), 10 ** 12, 1000))
        with mock.patch.object(self.cli.time, 'time', side_effect=lambda: next(ticks)):
            rc, objs, local, _ = self.s3_export()
        self.assertEqual(rc, 0)
        status = json.loads(local)
        self.assertEqual(status['entries_url'], 'entries.json')
        with open(os.path.join(self.tmp, 'public', 'entries.json'), 'rb') as fp:
            local_entries = fp.read()
        encoding, body = objs['entries.json']
        self.assertEqual(encoding, 'gzip')                      # same treatment as status.json
        self.assertEqual(gzip.decompress(body), local_entries)
        doc = json.loads(local_entries)
        self.assertEqual((doc['schema'], [e['e'] for e in doc['entries']]),
                         (1, ['ubuntu:latest', 'org/tool:*', 'ghcr.io/org/app:v1']))
        self.assertEqual(doc['generated_at'], status['generated_at'])
        # Both files are uploaded with the same headers.
        import boto3
        from moto import mock_aws
        env = {'AWS_ACCESS_KEY_ID': 'test', 'AWS_SECRET_ACCESS_KEY': 'test', 'AWS_DEFAULT_REGION': 'us-east-1'}
        with mock.patch.dict(os.environ, env), mock_aws():
            s3 = boto3.client('s3', region_name='us-east-1')
            s3.create_bucket(Bucket='status')
            self.run_cli('export', '--out', os.path.join(self.tmp, 'public'), '--s3-bucket', 'status',
                         '--s3-prefix', 'p', '--no-prune')
            a = s3.head_object(Bucket='status', Key='p/status.json')
            b = s3.head_object(Bucket='status', Key='p/entries.json')
            for field in ('ContentType', 'CacheControl', 'ContentEncoding'):
                self.assertEqual(a[field], b[field], field)

    def test_export_entries_json_uncompressed_with_no_gzip(self):
        self.require_s3_libs()
        rc, objs, local, _ = self.s3_export('--no-gzip')
        encoding, body = objs['entries.json']
        self.assertIsNone(encoding)
        with open(os.path.join(self.tmp, 'public', 'entries.json'), 'rb') as fp:
            self.assertEqual(body, fp.read())

    def test_export_local_only_writes_entries_json(self):
        self.first_run()
        out = os.path.join(self.tmp, 'public')
        rc, _ = self.run_cli('export', '--out', out, '--no-prune')
        self.assertEqual(rc, 0)
        with open(os.path.join(out, 'status.json')) as fp:
            self.assertEqual(json.load(fp)['entries_url'], 'entries.json')
        with open(os.path.join(out, 'entries.json')) as fp:
            self.assertEqual(len(json.load(fp)['entries']), 3)
        # The plain snapshot (json command, build_snapshot) never carries the pointer.
        self.assertNotIn('entries_url', json.loads(self.run_cli('json')[1]))

    def test_export_without_entries_json_omits_the_pointer(self):
        self.first_run()
        out = os.path.join(self.tmp, 'public')
        os.makedirs(out)
        with open(os.path.join(out, 'entries.json'), 'w') as fp:
            fp.write('{}')                                    # a stale file from an earlier export
        err = io.StringIO()
        with mock.patch.object(sync_status, 'build_entries', side_effect=RuntimeError('boom')), \
                contextlib.redirect_stderr(err):
            rc, _ = self.run_cli('export', '--out', out, '--no-prune')
        self.assertEqual(rc, 1)
        self.assertIn('entries.json', err.getvalue())
        with open(os.path.join(out, 'status.json')) as fp:
            status = json.load(fp)
        self.assertNotIn('entries_url', status)               # the page must not look for the file
        self.assertEqual(status['sync']['state'], 'idle')      # status.json is still exported
        self.assertFalse(os.path.exists(os.path.join(out, 'entries.json')))

    def test_export_no_gzip(self):
        self.require_s3_libs()
        for args, extra in ((('--no-gzip',), None), ((), {'STATUS_S3_GZIP': '0'}),
                            ((), {'STATUS_S3_GZIP': ' Off '})):
            with self.subTest(args=args, extra=extra):
                self.tearDown()
                self.setUp()
                rc, objs, local, _ = self.s3_export(*args, extra_env=extra)
                self.assertEqual(rc, 0)
                encoding, body = objs['status.json']
                self.assertIsNone(encoding)
                self.assertEqual(body, local)

    def test_export_gzip_flag_overrides_env(self):
        self.require_s3_libs()
        rc, objs, local, _ = self.s3_export('--gzip', extra_env={'STATUS_S3_GZIP': 'no'})
        self.assertEqual(objs['status.json'][0], 'gzip')

    def test_export_no_dashboard_upload(self):
        self.require_s3_libs()
        for args, extra in ((('--no-dashboard-upload',), None), ((), {'STATUS_S3_UPLOAD_DASHBOARD': 'false'})):
            with self.subTest(args=args, extra=extra):
                self.tearDown()
                self.setUp()
                rc, objs, local, _ = self.s3_export(*args, extra_env=extra)
                self.assertEqual(rc, 0)
                self.assertEqual(sorted(objs), ['entries.json', 'status.json'])
                self.assertTrue(os.path.exists(os.path.join(self.tmp, 'public', 'index.html')))
                self.assertFalse(os.path.exists(os.path.join(self.tmp, 'public', '.index.html.uploaded')))

    def test_export_bad_boolean_env(self):
        self.first_run()
        for name in ('STATUS_S3_GZIP', 'STATUS_S3_UPLOAD_DASHBOARD'):
            with self.subTest(name=name):
                err = io.StringIO()
                with mock.patch.dict(os.environ, {name: 'maybe'}), contextlib.redirect_stderr(err):
                    rc, _ = self.run_cli('export', '--out', os.path.join(self.tmp, 'public'))
                self.assertEqual(rc, 2)
                self.assertIn(name, err.getvalue())
                self.assertIn("'maybe'", err.getvalue())

    def test_bad_boolean_env_does_not_break_other_commands(self):
        self.first_run()
        env = {'STATUS_S3_GZIP': 'maybe', 'STATUS_S3_UPLOAD_DASHBOARD': 'perhaps'}
        with mock.patch.dict(os.environ, env):
            for args in (('show',), ('json',), ('recent',), ('runs',), ()):
                with self.subTest(args=args):
                    rc, out = self.run_cli(*args)
                    self.assertEqual(rc, 0)
                    self.assertTrue(out)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
                self.cli.main(['--help'])
            self.assertEqual(cm.exception.code, 0)

    def test_export_flags_override_bad_env(self):
        self.first_run()
        out_dir = os.path.join(self.tmp, 'public')
        env = {'STATUS_S3_GZIP': 'maybe', 'STATUS_S3_UPLOAD_DASHBOARD': 'maybe'}
        with mock.patch.dict(os.environ, env):
            rc, _ = self.run_cli('export', '--out', out_dir, '--no-prune', '--gzip', '--no-dashboard-upload')
        self.assertEqual(rc, 0)

    def test_export_dashboard_marker_removed_when_upload_disabled(self):
        self.require_s3_libs()
        import boto3
        from moto import mock_aws
        self.first_run()
        out = os.path.join(self.tmp, 'public')
        marker = os.path.join(out, '.index.html.uploaded')
        env = {'AWS_ACCESS_KEY_ID': 'test', 'AWS_SECRET_ACCESS_KEY': 'test', 'AWS_DEFAULT_REGION': 'us-east-1'}
        with mock.patch.dict(os.environ, env), mock_aws():
            s3 = boto3.client('s3', region_name='us-east-1')
            s3.create_bucket(Bucket='status')
            base = ('export', '--out', out, '--s3-bucket', 'status', '--no-prune')
            self.assertEqual(self.run_cli(*base)[0], 0)
            self.assertTrue(os.path.exists(marker))
            s3.delete_object(Bucket='status', Key='index.html')
            self.assertEqual(self.run_cli(*base, '--no-dashboard-upload')[0], 0)
            self.assertFalse(os.path.exists(marker))
            # Switching back publishes the page again.
            self.assertEqual(self.run_cli(*base)[0], 0)
            keys = [o['Key'] for o in s3.list_objects_v2(Bucket='status')['Contents']]
            self.assertIn('index.html', keys)

    def test_cors_file(self):
        with open(os.path.join(ROOT, 'status-s3-cors.json')) as fp:
            rules = json.load(fp)['CORSRules']
        self.assertTrue(any('GET' in r['AllowedMethods']
                            and 'https://osg-htc.org' in r['AllowedOrigins'] for r in rules))

    def test_export_prunes_once_a_day(self):
        self.first_run()
        out = os.path.join(self.tmp, 'public')
        rc, text = self.run_cli('export', '--out', out)
        self.assertIn('Pruned', text)
        rc, text = self.run_cli('export', '--out', out)
        self.assertNotIn('Pruned', text)


if __name__ == '__main__':
    unittest.main()
