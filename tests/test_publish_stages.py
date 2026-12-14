"""The publish stages: the output parser, the publish wrapper, the recorder, the schema migration
and the snapshot fields.  Only the standard library is needed (the sync's own tests that use
these are in test_sync_status.py)."""
import io
import json
import os
import random
import re
import shutil
import signal
import sqlite3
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

# What `cvmfs_server publish` prints for a new image: stage lines, then one dot per 100 changed
# items with no newline, a newline, and the rest.  From cvmfs_server_publish.sh, swissknife_sync.cc
# and sync_mediator.cc.
SAMPLE = (
    b"Using auto tag 'generic-2026-12-13T10:02:11Z'\n"
    b"Swissknife Sync: Processing changes...\n"
    + b'.' * 123 + b"\n"
    b"Waiting for upload of files before committing...\n"
    b"Processing hardlinks...\n"
    b"Committing file catalogs...\n"
    b"Swissknife Sync: Wait for all uploads to finish\n"
    b"Swissknife Sync: Exporting repository manifest\n"
    b"Removing outdated automatically generated tags for singularity.opensciencegrid.org...\n"
    b"Tagging singularity.opensciencegrid.org\n"
    b"Flushing file system buffers\n"
    b"Signing new manifest\n"
    b"Remounting newly created repository revision\n"
)
SAMPLE_STAGES = ['processing', 'uploading', 'hardlinks', 'committing', 'finishing_uploads',
                 'exporting_manifest', 'removing_tags', 'tagging', 'flushing', 'signing', 'remounting']


def feed_in_chunks(parser, data, sizes):
    entered = []
    pos = 0
    for size in sizes:
        if pos >= len(data):
            break
        entered += parser.feed(data[pos:pos + size])
        pos += size
    if pos < len(data):
        entered += parser.feed(data[pos:])
    return entered + parser.close()


class ParserTest(unittest.TestCase):
    def test_sample_output_in_one_piece(self):
        parser = sync_status.PublishOutputParser(clock=lambda: 42.0)
        self.assertEqual(parser.stage, 'starting')
        self.assertEqual(parser.feed(SAMPLE) + parser.close(), SAMPLE_STAGES)
        self.assertEqual(parser.dots, 123)
        self.assertEqual(parser.items_done, 12300)
        self.assertEqual(parser.last_output_at, 42.0)
        self.assertEqual(parser.stage, 'remounting')

    def test_any_chunking_gives_the_same_stages_and_dots(self):
        rng = random.Random(7)
        cases = [[1] * len(SAMPLE), [2, 3, 5, 7, 11, 13] * 200, [len(SAMPLE)]]
        cases += [[rng.randint(1, 40) for _ in range(len(SAMPLE))] for _ in range(20)]
        for sizes in cases:
            parser = sync_status.PublishOutputParser()
            self.assertEqual(feed_in_chunks(parser, SAMPLE, sizes), SAMPLE_STAGES, sizes[:8])
            self.assertEqual(parser.dots, 123)

    def test_lines_split_across_reads(self):
        parser = sync_status.PublishOutputParser()
        self.assertEqual(parser.feed(b'Swissknife Sync: Proc'), [])
        self.assertEqual(parser.stage, 'starting')
        self.assertEqual(parser.feed(b'essing changes...\n..'), ['processing'])
        self.assertEqual(parser.feed(b'..'), [])
        self.assertEqual(parser.items_done, 400)
        self.assertEqual(parser.feed(b'.\nWaiting for upload of files before comm'), [])
        self.assertEqual(parser.items_done, 500)
        self.assertEqual(parser.feed(b'itting...\n'), ['uploading'])

    def test_dots_count_only_while_processing_and_only_at_line_start(self):
        parser = sync_status.PublishOutputParser()
        parser.feed(b'Swissknife Sync: Processing changes...\n')    # the dots in the marker line
        self.assertEqual(parser.dots, 0)
        parser.feed(b'..\nsome text... with dots.\n...')
        self.assertEqual(parser.dots, 5)
        parser.feed(b'\nCommitting file catalogs...\n...\n')        # after processing: not counted
        self.assertEqual(parser.dots, 5)

    def test_dots_without_a_processing_line_mean_processing(self):
        # A release that words "Processing changes" differently still prints the dots.
        parser = sync_status.PublishOutputParser()
        self.assertEqual(parser.feed(b"Using auto tag 'x'\n.."), ['processing'])
        parser.feed(b'..\nWaiting for upload of files before committing...\n')
        self.assertEqual(parser.dots, 4)

    def test_dots_followed_by_a_marker_on_the_same_line(self):
        # A newline normally ends the dots; recognise the marker even without one.
        parser = sync_status.PublishOutputParser()
        parser.feed(b'Swissknife Sync: Processing changes...\n')
        self.assertEqual(parser.feed(b'....Waiting for upload of files before committing...\n'), ['uploading'])
        self.assertEqual(parser.dots, 4)

    def test_unknown_lines_change_nothing(self):
        parser = sync_status.PublishOutputParser()
        entered = parser.feed(b'Swissknife Sync: Processing changes...\n'
                              b'Swissknife Sync: Setting repository TTL to 240s\n'
                              b'[add] /library/debian:latest\n'
                              b'\xff\xfe not utf-8 at all\n'
                              b'\n\n   \n'
                              b'Some future cvmfs message\n')
        self.assertEqual(entered, ['processing'])
        self.assertEqual(parser.stage, 'processing')

    def test_repeated_marker_is_not_a_new_stage(self):
        parser = sync_status.PublishOutputParser()
        self.assertEqual(parser.feed(b"Using auto tag 'x'\n"), [])     # already 'starting'
        self.assertEqual(parser.feed(b'Committing file catalogs...\nSerialized committing of file catalogs...\n'),
                         ['committing'])

    def test_garbage_collection(self):
        parser = sync_status.PublishOutputParser()
        entered = parser.feed(b'Signing new manifest\nRunning automatic garbage collection\n')
        self.assertEqual(entered, ['signing', 'gc'])
        # GC prints its own lines (and can be silent for a long time); none of them is a marker.
        self.assertEqual(parser.feed(b'Garbage collecting... 1234 objects\nDone\n'), [])
        self.assertEqual(parser.feed(b'Forcing remount of already committed repository revision\n'),
                         ['remounting'])

    def test_failing_publish(self):
        # Errors go to stderr, which the wrapper does not read: stdout just stops.
        parser = sync_status.PublishOutputParser()
        parser.feed(b'Swissknife Sync: Processing changes...\n....')
        self.assertEqual(parser.close(), [])
        self.assertEqual(parser.stage, 'processing')
        self.assertEqual(parser.items_done, 400)

    def test_last_line_without_newline(self):
        parser = sync_status.PublishOutputParser()
        parser.feed(b'Signing new manifest\nRemounting newly created repository revision')
        self.assertEqual(parser.stage, 'signing')
        self.assertEqual(parser.close(), ['remounting'])

    def test_huge_line_is_bounded(self):
        parser = sync_status.PublishOutputParser()
        for _ in range(100):
            parser.feed(b'x' * 10000)
        self.assertLessEqual(len(parser._line), 4096)
        self.assertEqual(parser.feed(b'\nTagging repo\n'), ['tagging'])

    def test_output_of_older_releases(self):
        # CVMFS 2.9 to 2.11: no "Swissknife Sync: " prefix (added in 2.12), no "Processing file
        # bundles" (devel only), and the dots end with an empty log line instead of "\n".
        old = (b"Using auto tag 'generic-2024-03-01T10:02:11Z'\n"
               b"Processing changes...\n" + b'.' * 42 + b"\n"
               b"Waiting for upload of files before committing...\n"
               b"Processing hardlinks...\n"
               b"Committing file catalogs...\n"
               b"Wait for all uploads to finish\n"
               b"Exporting repository manifest\n"
               b"Tagging singularity.opensciencegrid.org\n"
               b"Flushing file system buffers\n"
               b"Signing new manifest\n"
               b"Running automatic garbage collection\n"
               b"Remounting newly created repository revision\n")
        parser = sync_status.PublishOutputParser()
        self.assertEqual(parser.feed(old) + parser.close(),
                         ['processing', 'uploading', 'hardlinks', 'committing', 'finishing_uploads',
                          'exporting_manifest', 'tagging', 'flushing', 'signing', 'gc', 'remounting'])
        self.assertEqual(parser.items_done, 4200)

    def test_loose_matching(self):
        cases = {
            b'Swissknife Sync: Processing changes...': 'processing',
            b'swissknife sync:   processing changes': 'processing',
            b'cvmfs_swissknife: Exporting repository manifest': 'exporting_manifest',
            b'[INFO] Signing new manifest': 'signing',
            b'  COMMITTING FILE CATALOGS...  ': 'committing',
            b'Committing file catalog': 'committing',
            b'Running garbage collection on singularity.opensciencegrid.org': 'gc',
            b'Removing outdated auto tags': 'removing_tags',
            b'Waiting for all uploads to finish': 'finishing_uploads',
            b'...Tagging singularity.opensciencegrid.org': 'tagging',
            b'Synchronization failed': None,
            b'Swissknife Sync: Setting repository TTL to 240s': None,
            b'': None,
        }
        for line, stage in cases.items():
            self.assertEqual(sync_status.publish_stage_of(line), stage, line)
        self.assertEqual(sync_status.publish_stage_of('Signing new manifest'), 'signing')

    def test_stage_names_are_known_and_ordered(self):
        names = [name for name, _ in sync_status.PUBLISH_STAGES]
        for _, stage in sync_status.PUBLISH_MARKERS:
            self.assertIn(stage, names)
        self.assertEqual(sorted(SAMPLE_STAGES, key=sync_status.PUBLISH_STAGE_ORDER.get), SAMPLE_STAGES)


FAKE_CVMFS_SERVER = r'''#!/bin/sh
# A stand-in for cvmfs_server: prints the stages of a publish slowly, in pieces.
printf "Using auto tag 'generic-2026-12-13T10:02:11Z'\n"
printf "Swissknife Sync: Proc"
sleep 0.05
printf "essing changes...\n"
for i in 1 2 3 4 5; do printf ".."; sleep 0.03; done
printf "\n\377 raw byte\n"
printf "Waiting for upload of files before committing...\nCommitting file catalogs...\n"
echo "a message on stderr" >&2
printf "Tagging singularity.opensciencegrid.org\nSigning new manifest\n"
if [ -n "$FAKE_GC" ]; then printf "Running automatic garbage collection\n"; sleep "$FAKE_GC"; fi
if [ "${FAKE_RC:-0}" != 0 ]; then echo "Synchronization failed" >&2; exit "$FAKE_RC"; fi
printf "Remounting newly created repository revision"
'''
FAKE_STAGES = ['starting', 'processing', 'uploading', 'committing', 'tagging', 'signing', 'remounting']


class BytesOut(object):
    """A stdout with a bytes layer, like sys.stdout."""

    def __init__(self):
        self.buffer = io.BytesIO()

    def flush(self):
        pass


class CallLog(object):
    """A recorder that only notes its publish calls."""

    def __init__(self):
        self.calls = []

    def publish_stage(self, name):
        self.calls.append(('stage', name))

    def publish_progress(self, items_done, last_output_at, force=False):
        self.calls.append(('progress', items_done))

    def publish_done(self):
        self.calls.append(('done',))

    def stages(self):
        return [c[1] for c in self.calls if c[0] == 'stage']


class FakeServer(object):
    def setUp(self):
        # The child's stderr is inherited: send this process's fd 2 to a file for the test.
        self.err_file = tempfile.TemporaryFile()
        sys.stderr.flush()
        self.saved_stderr = os.dup(2)
        os.dup2(self.err_file.fileno(), 2)
        self.bin = tempfile.mkdtemp(prefix='fake-cvmfs-')
        path = os.path.join(self.bin, 'cvmfs_server')
        with open(path, 'w') as fp:
            fp.write(FAKE_CVMFS_SERVER)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        self.env = mock.patch.dict(os.environ, {'PATH': self.bin + os.pathsep + os.environ.get('PATH', '')})
        self.env.start()
        self.argv = ['cvmfs_server', 'publish', 'singularity.opensciencegrid.org']

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.bin, ignore_errors=True)
        os.dup2(self.saved_stderr, 2)
        os.close(self.saved_stderr)
        self.err_file.close()

    def child_stderr(self):
        self.err_file.seek(0)
        return self.err_file.read()

    def expected_output(self, **env):
        """What the script prints when run directly: the bytes the wrapper must pass through."""
        import subprocess
        child_env = dict(os.environ, **env)
        return subprocess.Popen(self.argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=child_env).communicate()[0]


class WrapperTest(FakeServer, unittest.TestCase):
    def setUp(self):
        FakeServer.setUp(self)

    def tearDown(self):
        FakeServer.tearDown(self)

    def test_output_passes_through_byte_for_byte(self):
        out = BytesOut()
        log = CallLog()
        self.assertEqual(sync_status.run_publish(self.argv, log, out=out, poll_seconds=0.05), 0)
        self.assertEqual(out.buffer.getvalue(), self.expected_output())
        self.assertIn(b'\xff raw byte', out.buffer.getvalue())
        self.assertFalse(out.buffer.getvalue().endswith(b'\n'))     # nothing added
        # stderr is not read: it goes where it went before.
        self.assertNotIn(b'stderr', out.buffer.getvalue())
        self.assertIn(b'a message on stderr', self.child_stderr())

    def test_recorder_calls(self):
        log = CallLog()
        sync_status.run_publish(self.argv, log, out=BytesOut(), poll_seconds=0.05)
        self.assertEqual(log.stages(), FAKE_STAGES)
        self.assertEqual(log.calls[-1], ('done',))
        self.assertEqual(log.calls[0], ('stage', 'starting'))
        self.assertIn(('progress', 1000), log.calls)       # ten dots

    def test_failure_returns_the_os_system_status(self):
        with mock.patch.dict(os.environ, {'FAKE_RC': '1'}):
            log = CallLog()
            rc = sync_status.run_publish(self.argv, log, out=BytesOut(), poll_seconds=0.05)
        self.assertEqual(rc, 1 << 8)
        self.assertEqual(rc, os.system('FAKE_RC=1 cvmfs_server publish x >/dev/null 2>&1'))
        self.assertEqual(log.stages(), FAKE_STAGES[:-1])
        self.assertEqual(log.calls[-1], ('done',))

    def test_missing_command(self):
        err = io.StringIO()
        with mock.patch.object(sys, 'stderr', err):
            rc = sync_status.run_publish(['no-such-cvmfs-server-command'], CallLog(), out=BytesOut())
        self.assertEqual(rc, 127 << 8)
        self.assertIn('no-such-cvmfs-server-command', err.getvalue())

    def test_quiet_stage_still_reports_progress(self):
        with mock.patch.dict(os.environ, {'FAKE_GC': '0.4'}):
            log = CallLog()
            sync_status.run_publish(self.argv, log, out=BytesOut(), poll_seconds=0.05)
        self.assertIn('gc', log.stages())
        after_gc = log.calls[log.calls.index(('stage', 'gc')) + 1:]
        self.assertGreaterEqual(sum(1 for c in after_gc if c[0] == 'progress'), 3)

    def test_a_failing_recorder_never_stops_the_output(self):
        class Broken(CallLog):
            def publish_stage(self, name):
                raise RuntimeError('broken recorder')
        out = BytesOut()
        self.assertEqual(sync_status.run_publish(self.argv, Broken(), out=out, poll_seconds=0.05), 0)
        self.assertEqual(out.buffer.getvalue(), self.expected_output())

    def test_a_failing_parser_never_stops_the_output(self):
        out = BytesOut()
        with mock.patch.object(sync_status.PublishOutputParser, 'feed', side_effect=ValueError('bug')):
            self.assertEqual(sync_status.run_publish(self.argv, CallLog(), out=out, poll_seconds=0.05), 0)
        self.assertEqual(out.buffer.getvalue(), self.expected_output())

    def test_broken_stdout_still_waits_for_the_child(self):
        class Closed(object):
            class buffer(object):
                @staticmethod
                def write(data):
                    raise BrokenPipeError()

                @staticmethod
                def flush():
                    pass
        log = CallLog()
        self.assertEqual(sync_status.run_publish(self.argv, log, out=Closed(), poll_seconds=0.05), 0)
        self.assertEqual(log.stages(), FAKE_STAGES)

    def test_text_stdout_without_a_bytes_layer(self):
        out = io.StringIO()
        self.assertEqual(sync_status.run_publish(self.argv, None, out=out), 0)
        self.assertEqual(out.getvalue(), self.expected_output().decode('utf-8', 'replace'))

    def test_exception_while_following_still_waits_for_the_child(self):
        with mock.patch.dict(os.environ, {'FAKE_GC': '0.3'}):
            out = BytesOut()
            with mock.patch.object(sync_status.select, 'select', side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    sync_status.run_publish(self.argv, CallLog(), out=out)
        # Everything the child printed was drained and passed through before the wrapper returned.
        self.assertTrue(out.buffer.getvalue().endswith(b'Remounting newly created repository revision'))

    def test_a_signal_waits_until_the_child_has_exited(self):
        if threading.current_thread() is not threading.main_thread():
            self.skipTest('signals need the main thread')
        received = []
        previous = signal.signal(signal.SIGHUP, lambda signum, frame: received.append(time.monotonic()))
        try:
            with mock.patch.dict(os.environ, {'FAKE_GC': '0.5'}):
                timer = threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGHUP))
                timer.start()
                out = BytesOut()
                rc = sync_status.run_publish(self.argv, CallLog(), out=out, poll_seconds=0.05)
                returned = time.monotonic()
                timer.join()
        finally:
            signal.signal(signal.SIGHUP, previous)
        self.assertEqual(rc, 0)
        self.assertTrue(out.buffer.getvalue().endswith(b'revision'))
        self.assertEqual(len(received), 1)              # delivered once, after the child exited
        self.assertLessEqual(received[0], returned)
        self.assertIs(signal.getsignal(signal.SIGHUP), previous)

    def test_real_recorder_end_to_end(self):
        tmp = tempfile.mkdtemp()
        try:
            db = os.path.join(tmp, 'status.sqlite')
            rec = sync_status.StatusRecorder(db, host='h', pid=1, boot_id='b', log=lambda m: None)
            rec.start_run('list', ['a'])
            rec.entry(0)
            rec.image_start(HUB + '/library/a:latest')
            rec.attempt(1)
            rec.note('relinked')
            rec.phase('publish')
            self.assertEqual(sync_status.run_publish(self.argv, rec, out=BytesOut(), poll_seconds=0.05), 0)
            rec.phase_done()
            conn = sync_status.connect(db, readonly=True)
            stages = [r[0] for r in conn.execute('SELECT stage FROM publish_stages ORDER BY id')]
            self.assertEqual(stages, FAKE_STAGES)
            row = conn.execute('SELECT pub_stage, pub_items_done FROM image_runs').fetchone()
            self.assertEqual(tuple(row), (None, None))
            conn.close()
            rec.image_end(0)
            rec.finish_run(0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# The schema of the code before publish stages: the current schema without its new table (the
# added columns are not in SCHEMA, migrate() adds them).
V1_SCHEMA = re.sub(r'-- One row per finished stage.*?CREATE INDEX IF NOT EXISTS publish_stages_run[^;]*;',
                   '', sync_status.SCHEMA, flags=re.S)


class RecorderStagesTest(Base):
    def make_v1_database(self):
        conn = sqlite3.connect(self.db)
        conn.executescript(V1_SCHEMA)
        conn.execute("INSERT INTO meta VALUES ('schema_version', '1')")
        conn.commit()
        return conn

    def test_v1_schema_is_really_v1(self):
        self.assertIn('CREATE TABLE IF NOT EXISTS image_runs', V1_SCHEMA)
        self.assertNotIn('publish_stages', V1_SCHEMA)

    def test_migration_of_a_database_from_the_previous_code(self):
        # A database the previous code wrote: two completed runs.
        old = self.make_v1_database()
        old.close()
        with mock.patch.object(sync_status, 'migrate', lambda conn: []), \
                mock.patch.object(sync_status, 'SCHEMA', V1_SCHEMA):
            self.first_run()
        before = self.rows("SELECT * FROM image_runs ORDER BY id")
        self.assertNotIn('phases_ran', before[0])

        # The new code connects: columns are added, rows are kept, the next run uses them.
        rec = self.recorder()
        rec.start_run('list', ['ubuntu:latest'])
        self.assertTrue(rec._v2)
        after = self.rows("SELECT * FROM image_runs ORDER BY id")
        self.assertEqual(len(after), len(before))
        for old_row, new_row in zip(before, after):
            self.assertEqual(old_row, {k: new_row[k] for k in old_row})
            self.assertIsNone(new_row['phases_ran'])
        self.assertEqual(self.rows("SELECT value FROM meta WHERE key = 'schema_version'")[0]['value'], str(sync_status.SCHEMA_VERSION))
        rec.entry(0)
        self.image(rec, HUB + '/library/ubuntu:latest', 'relinked', publish=3)
        rec.finish_run(0)
        last = self.rows("SELECT * FROM image_runs ORDER BY id DESC LIMIT 1")[0]
        self.assertEqual(last['phases_ran'], 'manifest,publish')

        # Migrating again changes nothing.
        conn = sync_status.connect(self.db)
        self.assertEqual(sync_status.migrate(conn), [])
        conn.close()

    def test_failed_migration_leaves_the_recorder_working_without_the_new_fields(self):
        self.make_v1_database().close()
        with mock.patch.object(sync_status, 'migrate', side_effect=sqlite3.OperationalError('database is locked')), \
                mock.patch.object(sync_status, 'SCHEMA', V1_SCHEMA), \
                mock.patch.object(sys, 'stderr', io.StringIO()):
            rec = self.recorder()
            rec.start_run('list', ['ubuntu:latest'])
            self.assertFalse(rec._v2)
            rec.entry(0)
            rec.image_start(HUB + '/library/ubuntu:latest')
            rec.attempt(1)
            rec.phase('manifest')
            rec.note('relinked')
            rec.phase('publish')
            rec.publish_stage('starting')
            rec.publish_progress(100, self.clock(), force=True)
            rec.publish_done()
            rec.count_items(self.tmp)
            rec.image_end(0)
            rec.finish_run(0)
        self.assertEqual(self.logs, [])     # no recorder errors
        self.assertEqual(self.rows("SELECT outcome FROM image_runs")[0]['outcome'], 'relinked')

    def test_reading_a_database_from_the_previous_code(self):
        # The exporter (new code) reads a database the previous sync is still writing: no new
        # columns, no publish_stages table.  The snapshot has none of the new fields.
        self.make_v1_database().close()
        with mock.patch.object(sync_status, 'migrate', lambda conn: []), \
                mock.patch.object(sync_status, 'SCHEMA', V1_SCHEMA):
            self.first_run()
            rec = self.recorder()
            rec.start_run('list', ['ubuntu:latest'])
            rec.entry(0)
            rec.image_start(HUB + '/library/ubuntu:latest')
            rec.attempt(1)
            rec.phase('manifest')
            self.clock.tick(1)
            rec.phase_done()
            rec.note('relinked')
            rec.phase('publish')
            self.clock.tick(30)
        snap = self.snapshot()
        cur = snap['current']
        self.assertEqual(cur['phase'], 'publish')
        for key in ('phases_ran', 'path', 'publish', 'items_total'):
            self.assertNotIn(key, cur)
        self.assertNotIn('publish_stages_7d', snap['stats'])
        json.dumps(snap)
        conn = sync_status.connect(self.db, readonly=True)
        try:
            sync_status.build_entries(conn, now=self.clock())
        finally:
            conn.close()
        # prune() runs on it too.
        conn = sqlite3.connect(self.db)
        sync_status.prune(conn, now=self.clock())
        conn.close()

    def test_migrated_database_written_by_the_previous_sync(self):
        # The exporter added the columns while the previous sync kept running: they stay NULL.
        # NULL phases_ran must not be read as "nothing ran".
        self.make_v1_database().close()
        conn = sqlite3.connect(self.db)
        sync_status.migrate(conn)
        conn.close()
        rec = self.recorder()
        rec.start_run('list', ['ubuntu:latest'])
        rec._v2 = False     # the previous sync does not write the new columns
        rec.entry(0)
        rec.image_start(HUB + '/library/ubuntu:latest')
        rec.attempt(1)
        rec.phase('manifest')
        rec.phase_done()
        rec.phase('publish')
        cur = self.snapshot()['current']
        self.assertNotIn('phases_ran', cur)
        self.assertNotIn('path', cur)
        self.assertNotIn('publish', cur)

    def start_image(self, image=HUB + '/library/gcc:latest'):
        rec = self.recorder()
        rec.start_run('list', ['gcc:latest', 'ubuntu:latest'])
        rec.entry(0)
        rec.image_start(image)
        rec.attempt(1)
        rec.phase('manifest')
        self.clock.tick(1)
        rec.phase_done()
        return rec

    def test_relink_path_and_publish_stages_while_running(self):
        rec = self.start_image()
        rec.info(image_hash='sha256:abc')
        rec.note('relinked')
        cur = self.snapshot()['current']
        self.assertEqual(cur['path'], 'relink')                 # known before the image ends
        self.assertEqual(cur['phases_ran'], ['manifest'])
        rec.phase('publish')
        rec.publish_stage('starting')
        self.clock.tick(2)
        rec.publish_stage('processing')
        self.clock.tick(1)
        rec.publish_stage('committing')
        rec.publish_progress(0, self.clock(), force=True)
        self.clock.tick(40)
        rec.publish_stage('gc')
        self.clock.tick(600)
        snap = self.snapshot()
        cur = snap['current']
        self.assertEqual(cur['phases_ran'], ['manifest', 'publish'])
        self.assertEqual(cur['path'], 'relink')
        pub = cur['publish']
        self.assertEqual(pub['stage'], 'gc')
        self.assertEqual(pub['stage_started_at'], sync_status._iso(self.clock() - 600))
        self.assertEqual(pub['last_output_at'], sync_status._iso(self.clock() - 640))
        self.assertEqual(pub['items_done'], 0)
        self.assertNotIn('items_total', pub)
        self.assertEqual(pub['stages'], [{'name': 'starting', 'seconds': 2.0},
                                         {'name': 'processing', 'seconds': 1.0},
                                         {'name': 'committing', 'seconds': 40.0}])
        # Silence alone raises no alarm below the usual threshold.
        self.assertFalse(cur['possibly_stuck'])

        rec.publish_done()
        rec.phase_done()
        rec.image_end(0)
        row = self.rows("SELECT * FROM image_runs WHERE image LIKE '%gcc%'")[0]
        self.assertEqual(row['outcome'], 'relinked')
        self.assertEqual(row['phases_ran'], 'manifest,publish')
        self.assertIsNone(row['outcome_hint'])
        self.assertIsNone(row['pub_stage'])
        self.assertEqual(len(self.rows("SELECT * FROM publish_stages")), 4)

    def test_build_path_with_items(self):
        rec = self.start_image()
        rec.phase('build')
        self.assertEqual(self.snapshot()['current']['path'], 'build')
        self.clock.tick(500)
        rec.phase_done()
        tree = os.path.join(self.tmp, 'sandbox')
        os.makedirs(os.path.join(tree, 'usr', 'bin'))
        for name in ('a', 'b', 'c'):
            open(os.path.join(tree, 'usr', 'bin', name), 'w').close()
        os.symlink('usr/bin', os.path.join(tree, 'bin'))
        self.assertEqual(rec.count_items(tree), 7)     # tree, usr, usr/bin, 3 files, 1 symlink
        rec.note('relinked')
        rec.note('built')
        rec.phase('publish')
        rec.publish_stage('starting')
        self.clock.tick(1)
        rec.publish_stage('processing')
        self.clock.tick(5)
        rec.publish_progress(300, self.clock(), force=True)
        cur = self.snapshot()['current']
        self.assertEqual(cur['phases_ran'], ['manifest', 'build', 'publish'])
        self.assertEqual(cur['path'], 'build')
        self.assertEqual(cur['items_total'], 7)
        self.assertEqual(cur['publish']['items_done'], 300)
        self.assertEqual(cur['publish']['items_total'], 7)

    def test_unchanged_path(self):
        rec = self.start_image()
        rec.note('unchanged')
        self.assertEqual(self.snapshot()['current']['path'], 'unchanged')
        rec.image_end(0)
        row = self.rows("SELECT * FROM image_runs WHERE image LIKE '%gcc%'")[0]
        self.assertIsNone(row['phases_ran'])     # not kept for unchanged checks

    def test_new_attempt_starts_over(self):
        rec = self.start_image()
        rec.phase('build')
        rec.info(items_total=10)
        rec.phase('publish')
        rec.publish_stage('starting')
        rec.attempt(2)
        rec.phase('manifest')
        cur = self.snapshot()['current']
        self.assertEqual(cur['phases_ran'], ['manifest'])
        self.assertNotIn('path', cur)
        self.assertNotIn('items_total', cur)
        self.assertNotIn('publish', cur)
        self.assertEqual([r['stage'] for r in self.rows("SELECT stage FROM publish_stages")], ['starting'])

    def test_progress_is_throttled(self):
        rec = self.start_image()
        rec.phase('publish')
        rec.publish_stage('processing')

        def stored():
            return self.rows("SELECT pub_items_done FROM image_runs WHERE finished_at IS NULL")[0]['pub_items_done']
        rec.publish_progress(100, self.clock())
        self.assertEqual(stored(), 100)
        self.clock.tick(1)
        rec.publish_progress(200, self.clock())
        self.assertEqual(stored(), 100)                 # too soon
        self.clock.tick(sync_status.PUBLISH_PROGRESS_SECONDS)
        rec.publish_progress(300, self.clock())
        self.assertEqual(stored(), 300)
        rec.publish_progress(400, self.clock(), force=True)
        self.assertEqual(stored(), 400)

    def test_cleanup_publish_is_recorded_on_the_run(self):
        rec = self.recorder()
        rec.start_run('list', ['a'])
        rec.entry(0)
        self.image(rec, HUB + '/library/a:latest', 'unchanged')
        rec.run_phase('cleanup')
        self.clock.tick(100)
        rec.publish_stage('starting')
        self.clock.tick(3)
        rec.publish_stage('processing')
        rec.publish_progress(4600, self.clock(), force=True)
        self.clock.tick(20)
        rec.publish_stage('committing')
        self.clock.tick(10)
        cur = self.snapshot()['current']
        self.assertEqual(cur['activity'], 'cleanup')
        self.assertEqual(cur['publish']['stage'], 'committing')
        self.assertEqual(cur['publish']['items_done'], 4600)
        self.assertEqual([s['name'] for s in cur['publish']['stages']], ['starting', 'processing'])
        rec.publish_done()
        self.assertNotIn('publish', self.snapshot()['current'])
        rec.finish_run(0)
        rows = self.rows("SELECT * FROM publish_stages")
        self.assertTrue(all(r['image_run_id'] is None for r in rows))
        stats = self.snapshot()['stats']['publish_stages_7d']
        self.assertEqual(stats['image'], [])
        self.assertEqual([s['stage'] for s in stats['cleanup']], ['starting', 'processing', 'committing'])

    def test_unfinished_cleanup_publish_is_closed_by_finish_run(self):
        rec = self.recorder()
        rec.start_run('list', ['a'])
        rec.run_phase('cleanup')
        rec.publish_stage('starting')
        self.clock.tick(5)
        rec.finish_run(None)
        self.assertEqual([(r['stage'], r['seconds']) for r in self.rows("SELECT * FROM publish_stages")],
                         [('starting', 5.0)])
        self.assertIsNone(self.rows("SELECT pub_stage FROM runs")[0]['pub_stage'])

    def test_stage_statistics_and_pruning(self):
        rec = self.recorder()
        rec.start_run('list', ['a', 'b'])
        for i, image in enumerate(('a', 'b')):
            rec.entry(i)
            rec.image_start(HUB + '/library/%s:latest' % image)
            rec.attempt(1)
            rec.note('relinked')
            rec.phase('publish')
            for stage, seconds in (('committing', 10 * (i + 1)), ('gc', 100 * (i + 1))):
                rec.publish_stage(stage)
                self.clock.tick(seconds)
            rec.publish_done()
            rec.phase_done()
            rec.image_end(0)
        rec.finish_run(0)
        stats = self.snapshot()['stats']['publish_stages_7d']
        self.assertEqual([(s['stage'], s['n'], s['p50_s'], s['max_s'], s['total_s']) for s in stats['image']],
                         [('committing', 2, 10.0, 20.0, 30.0), ('gc', 2, 100.0, 200.0, 300.0)])
        # Gone from the statistics after 7 days, from the database after 30.
        self.clock.tick(8 * sync_status.DAY)
        self.assertNotIn('publish_stages_7d', self.snapshot()['stats'])
        conn = sync_status.connect(self.db)
        self.assertEqual(sync_status.prune(conn, now=self.clock())['publish_stages'], 0)
        self.assertEqual(sync_status.prune(conn, now=self.clock() + 30 * sync_status.DAY)['publish_stages'], 4)
        conn.close()

    def test_recorder_errors_in_publish_methods_never_raise(self):
        rec = self.start_image()
        rec.phase('publish')
        rec._conn.close()
        rec.publish_stage('starting')
        rec.publish_progress(1, 2.0, force=True)
        rec.publish_done()
        rec.note('relinked')
        rec.count_items(self.tmp)
        self.assertEqual(rec.outcome_hint(), 'relinked')
        self.assertTrue(self.logs)

    def test_null_recorder(self):
        null = sync_status.NullRecorder()
        self.assertFalse(null.enabled)
        self.assertIsNone(null.outcome_hint())
        self.assertIsNone(null.count_items('/'))
        self.assertIsNone(null.publish_stage('starting'))
        self.assertTrue(self.recorder().enabled)


class HelperTest(unittest.TestCase):
    def test_platform_digest(self):
        index = {'schemaVersion': 2, 'manifests': [
            {'digest': 'sha256:arm', 'platform': {'os': 'linux', 'architecture': 'arm64'}},
            {'digest': 'sha256:amd', 'platform': {'os': 'linux', 'architecture': 'amd64'}},
            {'digest': 'sha256:att', 'platform': {'os': 'unknown', 'architecture': 'unknown'}}]}
        self.assertEqual(sync_status.platform_digest(index), 'sha256:amd')
        self.assertIsNone(sync_status.platform_digest({'manifests': [index['manifests'][0]]}))
        self.assertIsNone(sync_status.platform_digest({'layers': []}))
        self.assertIsNone(sync_status.platform_digest(None))
        self.assertIsNone(sync_status.platform_digest({'manifests': 'garbage'}))
        self.assertIsNone(sync_status.manifest_size(index))

    def test_count_tree(self):
        tmp = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(tmp, 'a', 'b'))
            open(os.path.join(tmp, 'a', 'f'), 'w').close()
            os.symlink('/', os.path.join(tmp, 'root-link'))     # not followed
            self.assertEqual(sync_status.count_tree(tmp), 5)
            self.assertIsNone(sync_status.count_tree(os.path.join(tmp, 'missing')))
            self.assertIsNone(sync_status.count_tree(os.path.join(tmp, 'root-link')))
            ticks = iter(range(100))
            self.assertIsNone(sync_status.count_tree(tmp, time_limit=0.5, clock=lambda: next(ticks)))
        finally:
            shutil.rmtree(tmp)


class SyncPublishTest(FakeServer, Base):
    """The sync's publish_txn() with a fake cvmfs_server on PATH."""

    @classmethod
    def setUpClass(cls):
        try:
            import requests, furl, sqlitedict  # noqa: F401
        except ImportError as exc:
            raise unittest.SkipTest('sync dependencies missing: %s' % exc)
        cls.sync = load_script('cvmfs_singularity_sync_publish', 'cvmfs-singularity-sync')

    def setUp(self):
        Base.setUp(self)
        FakeServer.setUp(self)

    def tearDown(self):
        FakeServer.tearDown(self)
        Base.tearDown(self)

    def publish(self, status):
        out = io.TextIOWrapper(io.BytesIO(), encoding='utf-8')
        with mock.patch.object(self.sync, 'STATUS', status), mock.patch.object(self.sync, '_in_txn', True), \
                mock.patch.object(sys, 'stdout', out):
            print('before the publish')
            rc = self.sync.publish_txn(HUB + '/library/gcc:latest')
        out.flush()
        return rc, out.buffer.getvalue()

    def test_publish_txn_passes_output_and_records_stages(self):
        rec = self.recorder()
        rec.start_run('list', ['gcc:latest'])
        rec.entry(0)
        rec.image_start(HUB + '/library/gcc:latest')
        rec.attempt(1)
        rec.note('relinked')
        rc, output = self.publish(rec)
        self.assertEqual(rc, 0)
        # What was printed before comes first, then the child's bytes, then the summary line.
        self.assertTrue(output.startswith(b'before the publish\n' + self.expected_output()))
        self.assertIn(b'cvmfs_server publish image=registry.hub.docker.com/library/gcc:latest seconds=', output)
        self.assertTrue(output.endswith(b' rc=0\n'))
        self.assertEqual([r['stage'] for r in self.rows("SELECT stage FROM publish_stages ORDER BY id")],
                         FAKE_STAGES)
        self.assertIsNotNone(self.rows("SELECT publish_s FROM image_runs")[0]['publish_s'])

    def test_publish_txn_without_status_db_and_on_failure(self):
        with mock.patch.dict(os.environ, {'FAKE_RC': '2'}):
            rc, output = self.publish(sync_status.NullRecorder())
        self.assertEqual(rc, 2 << 8)
        self.assertTrue(output.endswith(b' rc=512\n'))
        self.assertFalse(os.path.exists(self.db))


if __name__ == '__main__':
    unittest.main()
