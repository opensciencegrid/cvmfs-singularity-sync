"""Progress over time during a publish: the samples, the recent rate, the I/O of cvmfs_server and
its descendants (from /proc), and "possibly stuck" only when nothing moves (else "slow")."""
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sync_status  # noqa: E402
from test_sync_status import Base, HUB, T0  # noqa: E402
from test_publish_stages import BytesOut, FakeServer  # noqa: E402

HOUR = 3600
MINUTE = 60


class ProgressBase(Base):
    def start_publish(self, image=HUB + '/library/gcc:latest', rec=None):
        rec = rec or self.recorder()
        if rec.run_id is None:
            rec.start_run('list', ['gcc:latest', 'ubuntu:latest'])
        rec.entry(0)
        rec.image_start(image)
        rec.attempt(1)
        rec.phase('manifest')
        self.clock.tick(1)
        rec.phase_done()
        rec.note('built')
        rec.info(items_total=10000)
        rec.phase('publish')
        rec.publish_stage('starting')
        self.clock.tick(2)
        rec.publish_stage('processing')
        return rec

    def process(self, rec, minutes, per_minute, items=0, step=30, io_per_minute=None, io=0, output=True):
        """Report progress every `step` seconds for `minutes`, the way run_publish does."""
        for _ in range(int(minutes * MINUTE / step)):
            self.clock.tick(step)
            items += per_minute * step / MINUTE
            if io_per_minute is not None:
                io += io_per_minute * step / MINUTE
            last_output = self.clock() if output and per_minute else None
            kwargs = {'io_bytes': int(io)} if io_per_minute is not None else {}
            rec.publish_progress(int(items) // 100 * 100, last_output, **kwargs)
        return items, io

    def samples(self):
        return self.rows("SELECT * FROM publish_samples ORDER BY t, id")

    def publish(self):
        return self.snapshot()['current']['publish']


class SampleRecordingTest(ProgressBase):
    def test_samples_are_throttled_and_only_on_change(self):
        rec = self.start_publish()
        self.assertEqual([s['stage'] for s in self.samples()], ['starting', 'processing'])   # stage changes
        self.process(rec, 10, 600, step=5)
        times = [s['t'] for s in self.samples()][1:]
        self.assertLessEqual(len(times), 11)
        for a, b in zip(times, times[1:]):
            self.assertGreaterEqual(b - a, sync_status.PUBLISH_SAMPLE_SECONDS)
        count = len(self.samples())
        self.clock.tick(10 * MINUTE)            # nothing changes: no new samples
        rec.publish_progress(6000, T0, force=True)
        rec.publish_progress(6000, T0, force=True)
        self.assertLessEqual(len(self.samples()), count + 1)

    def test_long_publish_keeps_only_recent_samples(self):
        rec = self.start_publish()
        self.process(rec, 5 * 60, 30, step=MINUTE)
        oldest = self.samples()[0]['t']
        self.assertGreaterEqual(oldest, self.clock() - sync_status.KEEP_PUBLISH_SAMPLES_SECONDS - MINUTE)
        self.assertLessEqual(len(self.samples()), sync_status.KEEP_PUBLISH_SAMPLES_SECONDS / MINUTE + 2)

    def test_samples_go_when_the_publish_ends(self):
        rec = self.start_publish()
        self.process(rec, 5, 100)
        self.assertTrue(self.samples())
        rec.publish_done()
        self.assertEqual(self.samples(), [])
        row = self.rows("SELECT * FROM image_runs WHERE finished_at IS NULL")[0]
        for column in ('pub_items_changed_at', 'pub_io_bytes', 'pub_io_changed_at'):
            self.assertIsNone(row[column])

    def test_killed_run_leaves_samples_that_the_next_run_and_prune_remove(self):
        rec = self.start_publish()
        self.process(rec, 5, 100)
        rec._conn.close()           # killed: no publish_done, no finish_run
        rec = self.recorder(pid=999)
        rec.start_run('list', ['gcc:latest'])
        self.assertEqual(self.samples(), [])
        conn = sync_status.connect(self.db)
        try:
            conn.execute("INSERT INTO publish_samples (run_id, t) VALUES (1, ?)", (self.clock() - 2 * 86400,))
            conn.commit()
            self.assertEqual(sync_status.prune(conn, now=self.clock())['publish_samples'], 1)
        finally:
            conn.close()

    def test_cleanup_publish(self):
        rec = self.recorder()
        rec.start_run('list', ['gcc:latest'])
        rec.run_phase('cleanup')
        rec.publish_stage('processing')
        self.process(rec, 30, 60)
        recent = self.snapshot()['current']['publish']['recent']
        self.assertGreater(recent['items'], 0)
        self.assertTrue(all(s['image_run_id'] is None for s in self.samples()))


class RateTest(ProgressBase):
    def test_rate_over_the_last_hour_and_time_left(self):
        rec = self.start_publish()
        self.process(rec, 100, 72)                          # 7,200 items so far, 72 a minute
        recent = self.publish()['recent']
        self.assertAlmostEqual(recent['window_s'], HOUR, delta=sync_status.PUBLISH_SAMPLE_SECONDS)
        self.assertAlmostEqual(recent['items'], 72 * 60, delta=200)
        self.assertAlmostEqual(recent['items_per_min'], 72, delta=4)
        self.assertAlmostEqual(recent['eta_s'], (10000 - 7200) / 72 * 60, delta=120)
        self.assertEqual(recent['items_changed_at'], sync_status._iso(self.clock()))

    def test_no_time_left_once_the_count_stopped(self):
        rec = self.start_publish()
        self.process(rec, 60, 72)
        self.clock.tick(sync_status.STUCK_QUIET_SECONDS + MINUTE)
        recent = self.publish()['recent']
        self.assertGreater(recent['items'], 0)          # the rate over the hour is still shown
        self.assertNotIn('eta_s', recent)

    def test_short_window_since_the_stage_began(self):
        rec = self.start_publish()
        self.process(rec, 23, 100)
        recent = self.publish()['recent']
        self.assertAlmostEqual(recent['window_s'], 23 * MINUTE, delta=1)
        self.assertEqual(recent['items'], 2300)
        self.assertAlmostEqual(recent['items_per_min'], 100, delta=1)

    def test_too_short_for_a_rate(self):
        rec = self.start_publish()
        self.process(rec, 1, 100)
        recent = self.publish()['recent']
        self.assertNotIn('items_per_min', recent)
        self.assertNotIn('eta_s', recent)

    def test_rate_only_while_processing(self):
        rec = self.start_publish()
        self.process(rec, 10, 100)
        rec.publish_stage('committing')
        self.clock.tick(60)
        self.assertNotIn('items', self.publish().get('recent') or {})

    def test_no_samples(self):
        rec = self.start_publish()
        conn = sync_status.connect(self.db)
        conn.execute("DELETE FROM publish_samples")
        conn.commit()
        conn.close()
        self.clock.tick(60)
        self.assertNotIn('items', self.publish().get('recent') or {})

    def test_io_window(self):
        rec = self.start_publish()
        rec.publish_stage('gc')
        self.process(rec, 30, 0, io_per_minute=100e6)
        recent = self.publish()['recent']
        self.assertAlmostEqual(recent['io_window_s'], sync_status.PUBLISH_IO_WINDOW_SECONDS,
                               delta=sync_status.PUBLISH_SAMPLE_SECONDS)
        self.assertAlmostEqual(recent['io_bytes'], 1e9, delta=0.1e9)
        self.assertEqual(recent['io_changed_at'], sync_status._iso(self.clock()))


class StuckOrSlowTest(ProgressBase):
    def test_moving_past_the_threshold_is_slow(self):
        rec = self.start_publish()
        self.process(rec, 2 * 60 + 10, 50)
        snap = self.snapshot()
        cur = snap['current']
        self.assertFalse(cur['possibly_stuck'])
        self.assertEqual(cur['slow']['reason'], 'items')
        self.assertTrue(snap['sync']['slow'])
        self.assertNotIn('possibly_stuck', snap['sync'])
        self.assertEqual(cur['stuck_threshold_s'], sync_status.STUCK_MIN_SECONDS)

    def test_quiet_past_the_threshold_is_stuck(self):
        rec = self.start_publish()
        self.process(rec, 2 * 60, 50)
        self.clock.tick(sync_status.STUCK_QUIET_SECONDS + MINUTE)
        snap = self.snapshot()
        cur = snap['current']
        self.assertTrue(cur['possibly_stuck'])
        self.assertNotIn('slow', cur)
        self.assertAlmostEqual(cur['quiet_s'], sync_status.STUCK_QUIET_SECONDS + MINUTE, delta=31)
        self.assertTrue(snap['sync']['possibly_stuck'])
        self.assertNotIn('slow', snap['sync'])

    def test_quiet_but_under_the_threshold_is_neither(self):
        rec = self.start_publish()
        self.process(rec, 30, 50)
        self.clock.tick(40 * MINUTE)
        cur = self.snapshot()['current']
        self.assertFalse(cur['possibly_stuck'])
        self.assertNotIn('slow', cur)

    def test_no_signal_keeps_the_time_rule(self):
        rec = self.start_publish()          # stages only: no output, items or I/O recorded
        self.clock.tick(2 * HOUR + 1)
        cur = self.snapshot()['current']
        self.assertTrue(cur['possibly_stuck'])
        self.assertNotIn('quiet_s', cur)
        self.assertNotIn('slow', cur)

    def test_build_phase_keeps_the_time_rule(self):
        rec = self.recorder()
        rec.start_run('list', ['gcc:latest'])
        rec.entry(0)
        rec.image_start(HUB + '/library/gcc:latest')
        rec.attempt(1)
        rec.phase('build')
        self.clock.tick(2 * HOUR + 1)
        cur = self.snapshot()['current']
        self.assertTrue(cur['possibly_stuck'])
        self.assertNotIn('slow', cur)

    def test_gc_with_io_is_slow(self):
        rec = self.start_publish()
        rec.publish_stage('gc')
        rec.publish_stage('gc_marking')
        self.process(rec, 13 * 60, 0, step=MINUTE, io_per_minute=200e6)   # no output for 13 hours
        cur = self.snapshot()['current']
        self.assertEqual(cur['stuck_basis'], 'gc')
        self.assertFalse(cur['possibly_stuck'])
        self.assertEqual(cur['slow']['reason'], 'io')
        self.assertGreater(cur['publish']['recent']['io_bytes'], 1e9)

    def test_gc_without_io_is_stuck(self):
        rec = self.start_publish()
        rec.publish_progress(100, self.clock(), force=True)
        rec.publish_stage('gc')
        self.clock.tick(13 * HOUR)
        cur = self.snapshot()['current']
        self.assertTrue(cur['possibly_stuck'])
        self.assertGreater(cur['quiet_s'], 12 * HOUR)

    def test_gc_whose_io_stopped_is_stuck(self):
        rec = self.start_publish()
        rec.publish_stage('gc_marking')
        self.process(rec, 12 * 60, 0, step=MINUTE, io_per_minute=200e6)
        self.process(rec, 60, 0, step=MINUTE, io_per_minute=0, io=12 * 60 * 200e6)
        cur = self.snapshot()['current']
        self.assertTrue(cur['possibly_stuck'])
        self.assertEqual(cur['publish']['recent']['io_bytes'], 0)


class OldDatabaseTest(ProgressBase):
    def test_database_without_samples_table_or_new_columns(self):
        # A database the previous sync wrote: drop what this change adds.
        rec = self.start_publish()
        self.process(rec, 2 * 60 + 10, 50)
        rec._conn.commit()
        conn = sqlite3.connect(self.db)
        conn.execute("DROP TABLE publish_samples")
        conn.execute("UPDATE image_runs SET pub_items_changed_at = NULL, pub_io_bytes = NULL, "
                     "pub_io_changed_at = NULL")
        conn.commit()
        conn.close()
        cur = self.snapshot()['current']
        self.assertNotIn('recent', cur['publish'])
        # The previous sync still recorded the time of the last output: still moving.
        self.assertFalse(cur['possibly_stuck'])
        self.assertEqual(cur['slow']['reason'], 'output')

    def test_recorder_on_a_schema_2_database(self):
        # The migration adds the columns and the table to a database from the previous code.
        conn = sqlite3.connect(self.db)
        script = sync_status.SCHEMA.split('-- Progress of the publish in progress')[0]
        conn.executescript(script + sync_status.SCHEMA.split('CREATE INDEX IF NOT EXISTS publish_samples_pub '
                                                             'ON publish_samples(run_id, image_run_id, t);')[1])
        conn.commit()
        conn.close()
        rec = self.start_publish()
        self.assertTrue(rec._v2)
        self.process(rec, 5, 100)
        self.assertTrue(self.samples())


# A fake /proc: pid 100 is cvmfs_server; 101 its child, 102 a grandchild; 200 is unrelated.
def stat_line(pid, ppid, comm='x', start=1000):
    rest = ['S', str(ppid)] + ['0'] * 17 + [str(start)] + ['0'] * 10
    return '%d (%s) %s\n' % (pid, comm, ' '.join(rest))


class FakeProc(object):
    def __init__(self):
        self.root = tempfile.mkdtemp(prefix='fake-proc-')
        os.mkdir(os.path.join(self.root, 'self'))

    def set(self, pid, ppid, rchar, wchar, comm='x', start=1000):
        d = os.path.join(self.root, str(pid))
        if not os.path.isdir(d):
            os.mkdir(d)
        with open(os.path.join(d, 'stat'), 'w') as fp:
            fp.write(stat_line(pid, ppid, comm, start))
        with open(os.path.join(d, 'io'), 'w') as fp:
            fp.write('rchar: %d\nwchar: %d\nsyscr: 1\nsyscw: 1\nread_bytes: 4096\nwrite_bytes: 0\n'
                     'cancelled_write_bytes: 0\n' % (rchar, wchar))

    def remove(self, pid):
        shutil.rmtree(os.path.join(self.root, str(pid)))

    def close(self):
        shutil.rmtree(self.root, ignore_errors=True)


class ProcIOSamplerTest(unittest.TestCase):
    def setUp(self):
        self.proc = FakeProc()
        self.t = [0.0]
        self.sampler = sync_status.ProcIOSampler(100, root=self.proc.root, interval=60, clock=lambda: self.t[0])

    def tearDown(self):
        self.proc.close()

    def test_tree_is_summed_and_unrelated_processes_are_not(self):
        self.proc.set(1, 0, 10 ** 12, 0)
        self.proc.set(100, 1, 1000, 10)
        self.proc.set(101, 100, 5000, 0, comm='cvmfs_swissknife gc (x)')
        self.proc.set(102, 101, 41 * 10 ** 9, 7)
        self.proc.set(200, 1, 999999, 0)
        self.assertEqual(self.sampler.sample(), 1010 + 5000 + 41 * 10 ** 9 + 7)

    def test_total_never_drops_when_a_process_exits(self):
        self.proc.set(100, 1, 100, 0)
        self.proc.set(101, 100, 500, 0)
        self.assertEqual(self.sampler.sample(), 600)
        self.proc.set(101, 100, 900, 0)
        self.assertEqual(self.sampler.sample(), 1000)
        self.proc.remove(101)
        self.assertEqual(self.sampler.sample(), 1000)
        self.proc.set(103, 100, 50, 0)                       # a new child
        self.assertEqual(self.sampler.sample(), 1050)
        self.proc.set(101, 100, 7, 0, start=5000)            # pid reused: a new process
        self.assertEqual(self.sampler.sample(), 1057)

    def test_throttled(self):
        self.proc.set(100, 1, 100, 0)
        self.assertEqual(self.sampler.maybe_sample(), 100)
        self.proc.set(100, 1, 200, 0)
        self.t[0] = 30
        self.assertEqual(self.sampler.maybe_sample(), 100)
        self.t[0] = 61
        self.assertEqual(self.sampler.maybe_sample(), 200)

    def test_root_gone_keeps_the_total(self):
        self.proc.set(100, 1, 100, 0)
        self.assertEqual(self.sampler.sample(), 100)
        self.proc.remove(100)
        self.assertEqual(self.sampler.sample(), 100)
        self.assertTrue(self.sampler.enabled)

    def test_permission_error_turns_it_off(self):
        self.proc.set(100, 1, 100, 0)
        self.proc.set(101, 100, 100, 0)
        os.chmod(os.path.join(self.proc.root, '101', 'io'), 0)
        if os.access(os.path.join(self.proc.root, '101', 'io'), os.R_OK):
            # Running as root: simulate the error instead.
            from unittest import mock
            real_open = open

            def guarded(path, *args, **kwargs):
                if path.endswith(os.path.join('101', 'io')):
                    raise PermissionError(13, 'Permission denied')
                return real_open(path, *args, **kwargs)
            with mock.patch('builtins.open', guarded):
                self.assertIsNone(self.sampler.sample())
        else:
            self.assertIsNone(self.sampler.sample())
        self.assertFalse(self.sampler.enabled)
        self.assertIsNone(self.sampler.maybe_sample())

    def test_no_proc_turns_it_off(self):
        sampler = sync_status.ProcIOSampler(100, root=os.path.join(self.proc.root, 'missing'))
        self.assertIsNone(sampler.maybe_sample())
        self.assertFalse(sampler.enabled)

    def test_garbage_turns_it_off(self):
        self.proc.set(100, 1, 100, 0)
        with open(os.path.join(self.proc.root, '100', 'io'), 'w') as fp:
            fp.write('nothing useful\n')
        self.assertIsNone(self.sampler.sample())
        self.assertFalse(self.sampler.enabled)


class IOLog(object):
    """A recorder that takes I/O and notes what it gets."""
    enabled = True
    follows_io = True

    def __init__(self):
        self.io = []

    def publish_stage(self, name):
        pass

    def publish_progress(self, items_done, last_output_at, force=False, io_bytes=None):
        self.io.append(io_bytes)

    def publish_done(self):
        pass


class RunPublishIOTest(FakeServer, unittest.TestCase):
    def setUp(self):
        FakeServer.setUp(self)

    def tearDown(self):
        FakeServer.tearDown(self)

    def test_real_proc(self):
        if not os.path.exists('/proc/self/io'):
            self.skipTest('no /proc/<pid>/io here')
        log = IOLog()
        self.assertEqual(sync_status.run_publish(self.argv, log, out=BytesOut(), poll_seconds=0.05), 0)
        self.assertTrue(any(v for v in log.io if v), log.io)

    def test_no_proc_means_no_io(self):
        log = IOLog()
        missing = os.path.join(self.bin, 'no-proc')
        self.assertEqual(sync_status.run_publish(self.argv, log, out=BytesOut(), poll_seconds=0.05,
                                                 io_root=missing), 0)
        self.assertTrue(log.io)
        self.assertEqual(set(log.io), {None})

    def test_recorders_that_do_not_take_io_get_none(self):
        # The existing call signature: no io_bytes keyword (and the null recorder samples nothing).
        calls = []

        class Plain(object):
            def publish_stage(self, name):
                pass

            def publish_progress(self, items_done, last_output_at, force=False):
                calls.append(items_done)

            def publish_done(self):
                pass
        self.assertEqual(sync_status.run_publish(self.argv, Plain(), out=BytesOut(), poll_seconds=0.05), 0)
        self.assertTrue(calls)
        self.assertEqual(sync_status.run_publish(self.argv, sync_status.NullRecorder(), out=BytesOut(),
                                                 poll_seconds=0.05), 0)

    def test_real_recorder_stores_io(self):
        if not os.path.exists('/proc/self/io'):
            self.skipTest('no /proc/<pid>/io here')
        base = Base('run')
        base.setUp()
        try:
            import time as _time
            rec = sync_status.StatusRecorder(base.db, clock=_time.time, host='h', pid=1, boot_id='b')
            rec.start_run('list', ['x:latest'])
            rec.entry(0)
            rec.image_start(HUB + '/library/x:latest')
            rec.attempt(1)
            rec.phase('publish')
            stored = []
            real_done = rec.publish_done

            def done():
                # What the publish left in the database just before it ends.
                stored.extend(r['io_bytes'] for r in base.rows("SELECT io_bytes FROM publish_samples"))
                stored.append(base.rows("SELECT pub_io_bytes FROM image_runs")[0]['pub_io_bytes'])
                real_done()
            rec.publish_done = done
            self.assertEqual(sync_status.run_publish(self.argv, rec, out=BytesOut(), poll_seconds=0.05), 0)
            self.assertTrue(stored[-1], stored)                         # pub_io_bytes was written
            self.assertTrue(any(v for v in stored[:-1]), stored)        # and sampled
            self.assertEqual(base.rows("SELECT * FROM publish_samples"), [])   # gone afterwards
            rec.finish_run(0)
        finally:
            base.tearDown()


if __name__ == '__main__':
    unittest.main()
