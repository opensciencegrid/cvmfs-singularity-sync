"""Automatic garbage collection on the status page: the GC phases in the publish output, the
history of completed collections, the repository's GC settings (server.conf and
.cvmfs_status.json), the "possibly stuck" rule during GC, and run_publish returning when
cvmfs_server exits while something it started still holds its stdout."""
import contextlib
import http.server
import io
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sync_status  # noqa: E402
from test_sync_status import Base, HUB, load_script  # noqa: E402
from test_publish_stages import BytesOut, CallLog, FakeServer, feed_in_chunks  # noqa: E402

HOUR = 3600

# What the sync printed on the production node (journal, CVMFS version unknown): the publish went
# into automatic GC and then printed nothing for hours while marking.
PRODUCTION_GC = (
    b"Signing new manifest\n"
    b"Running automatic garbage collection\n"
    b"  --> marking unreferenced objects [Sun, 13 Dec 2026 21:57:59 GMT]\n"
)
# The rest of a collection, as garbage_collector_impl.h and cvmfs_server_publish.sh print it.
GC_REST = (
    b"  --> sweeping unreferenced objects [Mon, 14 Dec 2026 02:41:07 GMT]\n"
    b"  --> done garbage collecting [Mon, 14 Dec 2026 03:20:44 GMT]\n"
    b"Remounting newly created repository revision\n"
)


class GcParserTest(unittest.TestCase):
    def test_production_output(self):
        parser = sync_status.PublishOutputParser()
        self.assertEqual(parser.feed(PRODUCTION_GC), ['signing', 'gc', 'gc_marking'])
        self.assertEqual(parser.stage, 'gc_marking')
        self.assertEqual(parser.feed(GC_REST), ['gc_sweeping', 'gc_finishing', 'remounting'])

    def test_any_chunking(self):
        data = PRODUCTION_GC + GC_REST
        for size in (1, 2, 3, 7, 64):
            parser = sync_status.PublishOutputParser()
            self.assertEqual(feed_in_chunks(parser, data, [size] * len(data)),
                             ['signing', 'gc', 'gc_marking', 'gc_sweeping', 'gc_finishing', 'remounting'])

    def test_partial_replica_pruning(self):
        self.assertEqual(sync_status.publish_stage_of(
            b'  --> pruning excluded subtrees [Mon, 14 Dec 2026 01:00:00 GMT]'), 'gc_pruning')

    def test_loose_matching(self):
        for line in ('--> marking unreferenced objects', '-> Marking unreferenced objects [x]',
                     '[INFO]   --> marking unreferenced objects [x]', '\t-->sweeping unreferenced objects'):
            self.assertIn(sync_status.publish_stage_of(line), ('gc_marking', 'gc_sweeping'), line)
        # Other lines GC can print are not markers.
        for line in ('Preserving data objects in latest revision', 'marking unreferenced objects',
                     '--> something else', 'Garbage collection failed (6)'):
            self.assertIsNone(sync_status.publish_stage_of(line), line)

    def test_gc_stage_helpers(self):
        names = [name for name, _ in sync_status.PUBLISH_STAGES]
        for stage in sync_status.GC_STAGES:
            self.assertIn(stage, names)
            self.assertTrue(sync_status.is_gc_stage(stage))
        for stage in ('signing', 'remounting', 'starting', None, ''):
            self.assertFalse(sync_status.is_gc_stage(stage))
        # In publish order: after signing, before remounting.
        order = sync_status.PUBLISH_STAGE_ORDER
        self.assertTrue(order['signing'] < order['gc'] < order['gc_marking'] < order['gc_pruning']
                        < order['gc_sweeping'] < order['gc_finishing'] < order['remounting'])


class GcRecorderTest(Base):
    def start_image(self, image=HUB + '/htc/almalinux:10', rec=None):
        rec = rec or self.recorder()
        if rec.run_id is None:
            rec.start_run('list', ['htc/almalinux:10', 'gcc:latest'])
        rec.entry(0)
        rec.image_start(image)
        rec.attempt(1)
        rec.phase('manifest')
        self.clock.tick(1)
        rec.phase_done()
        rec.note('built')
        rec.phase('publish')
        return rec

    def publish(self, rec, gc=None, remount=True, before=60):
        """One publish: a minute of stages, then GC stages [(name, seconds)], then remounting."""
        rec.publish_stage('starting')
        self.clock.tick(1)
        rec.publish_stage('processing')
        self.clock.tick(before)
        rec.publish_stage('signing')
        self.clock.tick(0.2)
        for name, seconds in gc or ():
            rec.publish_stage(name)
            self.clock.tick(seconds)
        if remount:
            rec.publish_stage('remounting')
            self.clock.tick(0.5)
        rec.publish_done()

    def finish_image(self, rec, ok=True):
        rec.phase_done()
        rec.image_end(0 if ok else 1, None if ok else 'publish failed')

    def history(self):
        conn = sync_status.connect(self.db, readonly=True)
        try:
            return sync_status.gc_history(conn)
        finally:
            conn.close()

    def test_completed_collection_with_phases(self):
        rec = self.start_image()
        gc = [('gc', 1.5), ('gc_marking', 3 * HOUR), ('gc_sweeping', 40 * 60), ('gc_finishing', 2)]
        self.publish(rec, gc)
        self.finish_image(rec)
        rec.finish_run(0)
        history = self.history()
        self.assertEqual(len(history), 1)
        self.assertAlmostEqual(history[0]['seconds'], 1.5 + 3 * HOUR + 40 * 60 + 2)
        self.assertEqual([name for name, _ in history[0]['phases']], [n for n, _ in gc])
        snap = self.snapshot()
        self.assertEqual(snap['gc']['last_duration_s'], round(1.5 + 3 * HOUR + 40 * 60 + 2))
        self.assertEqual(snap['gc']['last_phases'][1], {'name': 'gc_marking', 'seconds': 3 * HOUR})
        self.assertEqual(snap['gc']['last_completed_at'], sync_status._iso(self.clock() - 0.5))
        self.assertFalse(snap['gc']['running'])
        # The statistics keep one row per GC phase.
        stages = [r['stage'] for r in snap['stats']['publish_stages_7d']['image']]
        self.assertEqual(stages[-5:], ['gc', 'gc_marking', 'gc_sweeping', 'gc_finishing', 'remounting'])

    def test_collection_recorded_by_older_code_counts(self):
        # A sync that runs older code only knows the stage gc.
        rec = self.start_image()
        self.publish(rec, [('gc', 4 * HOUR)])
        self.finish_image(rec)
        self.assertEqual([h['seconds'] for h in self.history()], [4 * HOUR])

    def test_failed_or_killed_collection_does_not_count(self):
        rec = self.start_image()
        # CVMFS aborts the publish when GC fails: no remounting.
        self.publish(rec, [('gc', 1), ('gc_marking', HOUR)], remount=False)
        self.finish_image(rec, ok=False)
        # A restart kills the next one: the run ends with the image still in GC.
        self.start_image(HUB + '/library/gcc:latest', rec)
        rec.publish_stage('starting')
        rec.publish_stage('gc')
        self.clock.tick(5 * HOUR)
        rec.finish_run(None)
        self.assertEqual(self.history(), [])
        self.assertNotIn('last_duration_s', self.snapshot().get('gc') or {})

    def test_newest_first_and_cleanup_publishes(self):
        rec = self.start_image()
        self.publish(rec, [('gc', 1), ('gc_marking', 2 * HOUR), ('gc_sweeping', 600)])
        self.finish_image(rec)
        self.clock.tick(DAY_S)
        rec.run_phase('cleanup')
        self.publish(rec, [('gc', 1), ('gc_marking', 3 * HOUR)])     # the publish at the end of a run
        rec.finish_run(0)
        history = self.history()
        self.assertEqual([round(h['seconds']) for h in history], [3 * HOUR + 1, 2 * HOUR + 601])
        snap = self.snapshot()
        self.assertEqual([r['duration_s'] for r in snap['gc']['recent']], [3 * HOUR + 1, 2 * HOUR + 601])

    def test_keeps_only_the_latest(self):
        rec = self.start_image()
        for i in range(sync_status.GC_HISTORY_KEEP + 2):
            self.publish(rec, [('gc', 1), ('gc_marking', 100 + i)])
        self.finish_image(rec)
        history = self.history()
        self.assertEqual(len(history), sync_status.GC_HISTORY_KEEP)
        self.assertEqual(history[0]['phases'][1][1], 100 + sync_status.GC_HISTORY_KEEP + 1)

    def test_running_collection_and_stuck_rule_with_history(self):
        rec = self.start_image()
        self.publish(rec, [('gc', 1), ('gc_marking', 3 * HOUR - 1)])        # 3 hours on record
        self.finish_image(rec)
        rec = self.start_image(HUB + '/library/gcc:latest', rec)
        rec.publish_stage('starting')
        self.clock.tick(HOUR)                       # an hour of publish before GC: not counted
        rec.publish_stage('signing')
        rec.publish_stage('gc')
        gc_start = self.clock()
        self.clock.tick(2)
        rec.publish_stage('gc_marking')
        self.clock.tick(5 * HOUR)
        snap = self.snapshot()
        cur = snap['current']
        self.assertEqual(cur['publish']['gc_started_at'], sync_status._iso(gc_start))
        self.assertEqual(cur['stuck_basis'], 'gc')
        self.assertEqual(cur['stuck_threshold_s'], 6 * HOUR)               # twice the last one
        self.assertFalse(cur['possibly_stuck'])                             # the old rule would say yes
        self.assertNotIn('possibly_stuck', snap['sync'])
        self.assertEqual(snap['gc']['running'], True)
        self.assertEqual(snap['gc']['started_at'], sync_status._iso(gc_start))
        self.assertEqual(snap['gc']['stage'], 'gc_marking')
        self.assertEqual(snap['gc']['threshold_s'], 6 * HOUR)
        self.clock.tick(HOUR)                       # 6 h 0 m 2 s since GC began
        snap = self.snapshot()
        self.assertTrue(snap['current']['possibly_stuck'])
        self.assertTrue(snap['sync']['possibly_stuck'])

    def test_short_history_keeps_the_two_hour_floor(self):
        rec = self.start_image()
        self.publish(rec, [('gc', 1), ('gc_marking', 10 * 60)])
        self.finish_image(rec)
        rec = self.start_image(HUB + '/library/gcc:latest', rec)
        rec.publish_stage('gc')
        self.clock.tick(HOUR)
        cur = self.snapshot()['current']
        self.assertEqual(cur['stuck_threshold_s'], sync_status.STUCK_MIN_SECONDS)
        self.assertFalse(cur['possibly_stuck'])

    def test_no_history_uses_the_generous_floor(self):
        # The production case: an hour of publish, then 3 h 27 m of marking, nothing on record.
        rec = self.start_image()
        rec.publish_stage('processing')
        self.clock.tick(3780)
        rec.publish_stage('gc')
        self.clock.tick(0.2)
        rec.publish_stage('gc_marking')
        self.clock.tick(3 * HOUR + 27 * 60)
        cur = self.snapshot()['current']
        self.assertEqual(cur['stuck_threshold_s'], sync_status.GC_STUCK_NO_HISTORY_SECONDS)
        self.assertFalse(cur['possibly_stuck'])
        self.clock.tick(sync_status.GC_STUCK_NO_HISTORY_SECONDS)
        self.assertTrue(self.snapshot()['current']['possibly_stuck'])

    def test_running_collection_from_older_code(self):
        # The running sync still has the old parser: one gc stage, measured all the same.
        rec = self.start_image()
        rec.publish_stage('signing')
        rec.publish_stage('gc')
        self.clock.tick(3 * HOUR)
        cur = self.snapshot()['current']
        self.assertEqual(cur['publish']['stage'], 'gc')
        self.assertEqual(cur['stuck_basis'], 'gc')
        self.assertFalse(cur['possibly_stuck'])

    def test_other_stages_keep_the_old_rule(self):
        rec = self.start_image()
        rec.publish_stage('processing')
        self.clock.tick(2 * HOUR + 1)
        cur = self.snapshot()['current']
        self.assertNotIn('stuck_basis', cur)
        self.assertNotIn('gc_started_at', cur['publish'])
        self.assertTrue(cur['possibly_stuck'])
        self.assertEqual(cur['stuck_threshold_s'], sync_status.STUCK_MIN_SECONDS)

    def test_gc_of_an_earlier_failed_publish_is_not_the_current_one(self):
        rec = self.start_image()
        self.publish(rec, [('gc', 1), ('gc_marking', 600)], remount=False)
        rec.publish_stage('starting')       # the retry
        self.clock.tick(5)
        rec.publish_stage('gc')
        gc_start = self.clock()
        self.clock.tick(10)
        cur = self.snapshot()['current']
        self.assertEqual(cur['publish']['gc_started_at'], sync_status._iso(gc_start))

    def test_database_without_publish_stages(self):
        # A database from before publish stages existed (schema 1): no gc, no error.
        import sqlite3
        from test_publish_stages import V1_SCHEMA
        conn = sqlite3.connect(self.db)
        conn.executescript(V1_SCHEMA)
        conn.commit()
        conn.close()
        conn = sync_status.connect(self.db, readonly=True)
        try:
            self.assertEqual(sync_status.gc_history(conn), [])
            snap = sync_status.build_snapshot(conn, now=self.clock(), check_liveness=False)
        finally:
            conn.close()
        self.assertNotIn('gc', snap)


DAY_S = 86400

SERVER_CONF = '''\
# Created by cvmfs_server.
CVMFS_REPOSITORY_NAME=singularity.opensciencegrid.org
CVMFS_UPSTREAM_STORAGE=local,/srv/cvmfs/singularity.opensciencegrid.org/data/txn,/srv/cvmfs/singularity.opensciencegrid.org
CVMFS_STRATUM0=http://localhost/cvmfs/singularity.opensciencegrid.org
export CVMFS_AUTO_GC=true
CVMFS_AUTO_GC_TIMESPAN="2 days ago"
CVMFS_GARBAGE_COLLECTION=true   # a comment
BROKEN LINE
CVMFS_EMPTY=
CVMFS_SINGLE='it''s'
'''
LOCAL_STATUS = '/srv/cvmfs/singularity.opensciencegrid.org/.cvmfs_status.json'
REMOTE_STATUS = 'http://localhost/cvmfs/singularity.opensciencegrid.org/.cvmfs_status.json'
LAST_GC = 'Sat Dec 12 12:13:19 UTC 2026'
LAST_GC_EPOCH = 1797077599


class FakeFiles(object):
    """read_file and fetch for read_gc_config: a dict of path or URL to bytes or an exception."""

    def __init__(self, files):
        self.files = files
        self.calls = []

    def _get(self, key):
        self.calls.append(key)
        value = self.files.get(key)
        if value is None:
            raise IOError(2, 'No such file or directory')
        if isinstance(value, BaseException):
            raise value
        return value.encode() if isinstance(value, str) else value

    def read_file(self, path):
        return self._get(path)

    def fetch(self, url, timeout):
        self.timeout = timeout
        return self._get(url)


def read(files, **kwargs):
    fake = FakeFiles(files)
    out = sync_status.read_gc_config('singularity.opensciencegrid.org', read_file=fake.read_file,
                                     fetch=fake.fetch, **kwargs)
    return out, fake


CONF_PATH = '/etc/cvmfs/repositories.d/singularity.opensciencegrid.org/server.conf'


class GcConfigTest(unittest.TestCase):
    def test_parse_server_conf(self):
        conf = sync_status.parse_server_conf(SERVER_CONF)
        self.assertEqual(conf['CVMFS_AUTO_GC'], 'true')
        self.assertEqual(conf['CVMFS_AUTO_GC_TIMESPAN'], '2 days ago')
        self.assertEqual(conf['CVMFS_GARBAGE_COLLECTION'], 'true')
        self.assertEqual(conf['CVMFS_EMPTY'], '')
        self.assertEqual(conf['CVMFS_SINGLE'], 'it')
        self.assertNotIn('BROKEN LINE', conf)
        self.assertNotIn('BROKEN', conf)

    def test_parse_date_utc(self):
        self.assertEqual(sync_status.parse_date_utc(LAST_GC), LAST_GC_EPOCH)
        self.assertEqual(sync_status._iso(LAST_GC_EPOCH), '2026-12-12T12:13:19Z')
        self.assertEqual(sync_status.parse_date_utc('Sat Dec  5 01:02:03 UTC 2026'),
                         sync_status.parse_date_utc('Sat Dec 05 01:02:03 UTC 2026'))
        for text in ('', None, 'sam. 12 déc. 2026 12:13:19 UTC', 'Sat Foo 12 12:13:19 UTC 2026',
                     'Sat Dec 12 12:13:19 CET 2026', 'Sat Dec 32 12:13:19 UTC 2026', '2026-12-12'):
            self.assertIsNone(sync_status.parse_date_utc(text), text)

    def test_lapse_seconds(self):
        self.assertEqual(sync_status.lapse_seconds('1 day ago'), DAY_S)
        self.assertEqual(sync_status.lapse_seconds('12 hours ago'), 12 * HOUR)
        self.assertEqual(sync_status.lapse_seconds(' 2 Weeks ago '), 14 * DAY_S)
        self.assertEqual(sync_status.lapse_seconds('90 minutes ago'), 5400)
        for text in ('1 month ago', 'yesterday', 'last week', '', None, '1 day'):
            self.assertIsNone(sync_status.lapse_seconds(text), text)

    def test_local_upstream_is_read_first(self):
        out, fake = read({CONF_PATH: SERVER_CONF, LOCAL_STATUS: '{"last_gc": "%s"}' % LAST_GC})
        self.assertEqual(fake.calls, [CONF_PATH, LOCAL_STATUS])
        self.assertEqual(out['last_gc'], LAST_GC_EPOCH)
        self.assertTrue(out['enabled'])
        self.assertEqual(out['lapse'], '1 day ago')
        self.assertTrue(out['lapse_default'])
        self.assertEqual(out['timespan'], '2 days ago')
        self.assertEqual(out['errors'], [])

    def test_http_when_the_local_file_fails(self):
        out, fake = read({CONF_PATH: SERVER_CONF, LOCAL_STATUS: PermissionError(13, 'Permission denied'),
                          REMOTE_STATUS: '{"last_gc": "%s"}' % LAST_GC})
        self.assertEqual(fake.calls, [CONF_PATH, LOCAL_STATUS, REMOTE_STATUS])
        self.assertEqual(fake.timeout, sync_status.GC_STATUS_TIMEOUT)
        self.assertEqual(out['last_gc'], LAST_GC_EPOCH)
        self.assertEqual(len(out['errors']), 1)

    def test_http_only_and_timeout(self):
        conf = 'CVMFS_STRATUM0=http://localhost/cvmfs/singularity.opensciencegrid.org/\nCVMFS_AUTO_GC=true\n' \
               'CVMFS_AUTO_GC_LAPSE="12 hours ago"\n'
        out, fake = read({CONF_PATH: conf, REMOTE_STATUS: socket.timeout('timed out')})
        self.assertEqual(fake.calls, [CONF_PATH, REMOTE_STATUS])
        self.assertNotIn('last_gc', out)
        self.assertEqual(out['lapse'], '12 hours ago')
        self.assertFalse(out['lapse_default'])
        self.assertIn('timed out', out['errors'][0])

    def test_failures_never_raise(self):
        cases = [
            {},                                                         # no server.conf
            {CONF_PATH: b'\xff\xfe\x00 not text'},
            {CONF_PATH: SERVER_CONF, LOCAL_STATUS: 'not json', REMOTE_STATUS: '[1, 2]'},
            {CONF_PATH: SERVER_CONF, LOCAL_STATUS: '{"last_gc": 12}'},
            {CONF_PATH: 'CVMFS_AUTO_GC=true\n'},                        # nowhere to read last_gc
            {CONF_PATH: SERVER_CONF, LOCAL_STATUS: MemoryError()},
        ]
        for files in cases:
            out, _ = read(files)
            self.assertNotIn('last_gc', out, files)
            self.assertIsInstance(out['errors'], list)
        out, _ = read({})
        self.assertNotIn('enabled', out)
        self.assertIn('server.conf', out['errors'][0])

    def test_unparsed_last_gc_is_passed_through(self):
        out, _ = read({CONF_PATH: SERVER_CONF, LOCAL_STATUS: '{"last_gc": "sam. 12 déc. 2026 12:13:19 UTC"}'})
        self.assertEqual(out['last_gc_raw'], 'sam. 12 déc. 2026 12:13:19 UTC')
        gc = sync_status._gc_summary([], out, None, LAST_GC_EPOCH + HOUR)
        self.assertEqual(gc['last_finished_raw'], 'sam. 12 déc. 2026 12:13:19 UTC')
        self.assertNotIn('next_due_at', gc)

    def test_disabled(self):
        out, _ = read({CONF_PATH: SERVER_CONF.replace('CVMFS_AUTO_GC=true', 'CVMFS_AUTO_GC=false'),
                       LOCAL_STATUS: '{"last_gc": "%s"}' % LAST_GC})
        self.assertFalse(out['enabled'])
        gc = sync_status._gc_summary([], out, None, LAST_GC_EPOCH)
        self.assertFalse(gc['enabled'])
        self.assertNotIn('next_due_at', gc)
        self.assertEqual(gc['last_finished_at'], '2026-12-12T12:13:19Z')

    def test_summary_next_due(self):
        out, _ = read({CONF_PATH: SERVER_CONF, LOCAL_STATUS: '{"last_gc": "%s"}' % LAST_GC})
        gc = sync_status._gc_summary([], out, None, LAST_GC_EPOCH + HOUR)
        self.assertEqual(gc['next_due_at'], '2026-12-13T12:13:19Z')
        self.assertEqual(gc['lapse_s'], DAY_S)
        self.assertTrue(gc['enabled'])
        self.assertFalse(gc['running'])
        # A lapse with no fixed length: no due time, the text is still there.
        out['lapse'] = '1 month ago'
        gc = sync_status._gc_summary([], out, None, LAST_GC_EPOCH + HOUR)
        self.assertNotIn('next_due_at', gc)
        self.assertEqual(gc['lapse'], '1 month ago')
        # Never collected: due on the next publish.
        out, _ = read({CONF_PATH: SERVER_CONF, LOCAL_STATUS: '{}'})
        self.assertTrue(sync_status._gc_summary([], out, None, 0)['never_run'])
        self.assertIsNone(sync_status._gc_summary([], None, None, 0))

    def test_real_files_and_http(self):
        tmp = tempfile.mkdtemp(prefix='gc-conf-')
        try:
            with open(os.path.join(tmp, '.cvmfs_status.json'), 'w') as fp:
                fp.write('{"last_gc": "%s"}' % LAST_GC)
            conf = os.path.join(tmp, 'server.conf')
            with open(conf, 'w') as fp:
                fp.write('CVMFS_AUTO_GC=true\nCVMFS_UPSTREAM_STORAGE=local,%s/txn,%s\n' % (tmp, tmp))
            out = sync_status.read_gc_config('x', server_conf=conf)
            self.assertEqual(out['last_gc'], LAST_GC_EPOCH)
        finally:
            import shutil
            shutil.rmtree(tmp)

    def test_http_server_that_hangs_times_out(self):
        class Slow(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.endswith('/slow/.cvmfs_status.json'):
                    time.sleep(2)
                body = ('{"last_gc": "%s"}' % LAST_GC).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(('127.0.0.1', 0), Slow)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = 'http://127.0.0.1:%d' % server.server_address[1]
        tmp = tempfile.mkdtemp(prefix='gc-conf-')
        try:
            conf = os.path.join(tmp, 'server.conf')
            with mock.patch.dict(os.environ, {'no_proxy': '*', 'NO_PROXY': '*'}):
                with open(conf, 'w') as fp:
                    fp.write('CVMFS_AUTO_GC=true\nCVMFS_STRATUM0=%s/fast\n' % base)
                self.assertEqual(sync_status.read_gc_config('x', server_conf=conf)['last_gc'], LAST_GC_EPOCH)
                with open(conf, 'w') as fp:
                    fp.write('CVMFS_AUTO_GC=true\nCVMFS_STRATUM0=%s/slow\n' % base)
                started = time.monotonic()
                out = sync_status.read_gc_config('x', server_conf=conf, timeout=0.3)
                self.assertLess(time.monotonic() - started, 1.5)
            self.assertNotIn('last_gc', out)
            self.assertTrue(out['errors'])
        finally:
            server.shutdown()
            server.server_close()
            import shutil
            shutil.rmtree(tmp)


class GcCliTest(Base):
    @classmethod
    def setUpClass(cls):
        cls.cli = load_script('cvmfs_sync_status', 'cvmfs-sync-status')

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.cli.main(['--db', self.db, '--no-liveness'] + list(args))
        return rc, out.getvalue()

    def make_run(self):
        rec = self.recorder()
        rec.start_run('list', ['ubuntu:latest'])
        rec.entry(0)
        self.image(rec, HUB + '/library/ubuntu:latest', 'unchanged')
        rec.finish_run(0)

    def write_conf(self):
        with open(os.path.join(self.tmp, '.cvmfs_status.json'), 'w') as fp:
            fp.write('{"last_gc": "%s"}' % LAST_GC)
        conf = os.path.join(self.tmp, 'server.conf')
        with open(conf, 'w') as fp:
            fp.write('CVMFS_AUTO_GC=true\nCVMFS_UPSTREAM_STORAGE=local,%s/txn,%s\n' % (self.tmp, self.tmp))
        return conf

    def test_export_includes_gc(self):
        self.make_run()
        out_dir = os.path.join(self.tmp, 'public')
        rc, _ = self.run_cli('--server-conf', self.write_conf(), 'export', '--out', out_dir, '--no-prune')
        self.assertEqual(rc, 0)
        with open(os.path.join(out_dir, 'status.json')) as fp:
            snap = json.load(fp)
        self.assertEqual(snap['gc']['last_finished_at'], '2026-12-12T12:13:19Z')
        self.assertEqual(snap['gc']['next_due_at'], '2026-12-13T12:13:19Z')
        self.assertNotIn('errors', snap['gc'])          # read problems stay off the public file

    def test_show_has_a_gc_line(self):
        self.make_run()
        rc, out = self.run_cli('--server-conf', self.write_conf(), 'show')
        self.assertEqual(rc, 0)
        self.assertIn('GC        last finished', out)
        self.assertIn('every 1 day', out)

    def test_a_broken_reader_never_breaks_the_export(self):
        self.make_run()
        out_dir = os.path.join(self.tmp, 'public')
        with mock.patch.object(sync_status, 'read_gc_config', side_effect=RuntimeError('boom')):
            with contextlib.redirect_stderr(io.StringIO()):
                rc, _ = self.run_cli('export', '--out', out_dir, '--no-prune')
        self.assertEqual(rc, 0)
        with open(os.path.join(out_dir, 'status.json')) as fp:
            self.assertNotIn('gc', json.load(fp))

    def test_no_gc_info(self):
        self.make_run()
        with mock.patch.object(sync_status, 'read_gc_config') as reader:
            rc, out = self.run_cli('--no-gc-info', 'json')
        reader.assert_not_called()
        self.assertNotIn('gc', json.loads(out))


# cvmfs_server exits while a process it started keeps its stdout open.
LINGERING_CVMFS_SERVER = r'''#!/bin/sh
printf "Signing new manifest\n"
sleep 30 &
printf "Remounting newly created repository revision\n"
exit "${FAKE_RC:-0}"
'''


class LingeringChildTest(FakeServer, unittest.TestCase):
    def setUp(self):
        FakeServer.setUp(self)
        path = os.path.join(self.bin, 'cvmfs_server')
        with open(path, 'w') as fp:
            fp.write(LINGERING_CVMFS_SERVER)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)

    def tearDown(self):
        os.system('pkill -f "^sleep 30$" >/dev/null 2>&1')
        FakeServer.tearDown(self)

    def run_it(self, poll_seconds):
        out = BytesOut()
        log = CallLog()
        started = time.monotonic()
        rc = sync_status.run_publish(self.argv, log, out=out, poll_seconds=poll_seconds)
        return rc, time.monotonic() - started, out, log

    def test_returns_when_cvmfs_server_exits(self):
        rc, took, out, log = self.run_it(0.2)
        self.assertEqual(rc, 0)
        self.assertLess(took, 5)
        self.assertEqual(out.buffer.getvalue(),
                         b"Signing new manifest\nRemounting newly created repository revision\n")
        self.assertEqual(log.stages(), ['starting', 'signing', 'remounting'])
        self.assertEqual(log.calls[-1], ('done',))

    def test_exit_status_is_kept(self):
        with mock.patch.dict(os.environ, {'FAKE_RC': '3'}):
            rc, took, _, _ = self.run_it(0.2)
        self.assertEqual(rc, 3 << 8)
        self.assertLess(took, 5)

    def test_default_poll_interval_still_returns(self):
        rc, took, _, _ = self.run_it(5.0)
        self.assertEqual(rc, 0)
        self.assertLess(took, 12)


# Every stage line in one write, then exit at once: the whole output can still be in the pipe when
# the wrapper sees the child has exited.
QUICK_CVMFS_SERVER = r'''#!/bin/sh
printf "Using auto tag 'x'\nProcessing changes...\nCommitting file catalogs...\nTagging x\nSigning new manifest\nRunning automatic garbage collection\n  --> marking unreferenced objects [x]\n  --> sweeping unreferenced objects [x]\n  --> done garbage collecting [x]\nRemounting newly created repository revision\n"
'''
QUICK_STAGES = ['starting', 'processing', 'committing', 'tagging', 'signing', 'gc', 'gc_marking',
                'gc_sweeping', 'gc_finishing', 'remounting']


class OutputAfterExitTest(FakeServer, unittest.TestCase):
    """Stages printed just before cvmfs_server exits are recorded, even when the wrapper only reads
    them after it has seen the exit."""

    def setUp(self):
        FakeServer.setUp(self)
        path = os.path.join(self.bin, 'cvmfs_server')
        with open(path, 'w') as fp:
            fp.write(QUICK_CVMFS_SERVER)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)

    def test_stages_left_in_the_pipe_after_exit_are_reported(self):
        real_select = sync_status.select.select
        for _ in range(10):
            calls = [0]

            def late_select(r, w, x, timeout=None):
                # The first wait comes back empty, after the child has printed everything and
                # exited: the wrapper sees the exit with all of the output still in the pipe.
                calls[0] += 1
                if calls[0] == 1:
                    time.sleep(0.3)
                    return [], [], []
                return real_select(r, w, x, timeout)

            log = CallLog()
            out = BytesOut()
            with mock.patch.object(sync_status.select, 'select', side_effect=late_select):
                rc = sync_status.run_publish(self.argv, log, out=out, poll_seconds=0.05)
            self.assertEqual(rc, 0)
            self.assertTrue(out.buffer.getvalue().endswith(b'Remounting newly created repository revision\n'))
            self.assertEqual(log.stages(), QUICK_STAGES)
            self.assertEqual(log.calls[-1], ('done',))

    def test_real_recorder_gets_the_collection(self):
        # The same through the recorder: the GC history depends on seeing remounting after GC.
        base = Base('run')
        base.setUp()
        try:
            rec = base.recorder()
            rec.start_run('list', ['x:latest'])
            rec.entry(0)
            rec.image_start(HUB + '/library/x:latest')
            rec.attempt(1)
            rec.phase('publish')
            real_select = sync_status.select.select
            calls = [0]

            def late_select(r, w, x, timeout=None):
                calls[0] += 1
                if calls[0] == 1:
                    time.sleep(0.3)
                    return [], [], []
                return real_select(r, w, x, timeout)

            with mock.patch.object(sync_status.select, 'select', side_effect=late_select):
                self.assertEqual(sync_status.run_publish(self.argv, rec, out=BytesOut(), poll_seconds=0.05), 0)
            rec.phase_done()
            rec.image_end(0)
            rec.finish_run(0)
            stages = [r['stage'] for r in base.rows("SELECT stage FROM publish_stages ORDER BY started_at, id")]
            self.assertEqual(stages, QUICK_STAGES)
            conn = sync_status.connect(base.db, readonly=True)
            try:
                self.assertEqual(len(sync_status.gc_history(conn)), 1)
            finally:
                conn.close()
        finally:
            base.tearDown()


if __name__ == '__main__':
    unittest.main()
