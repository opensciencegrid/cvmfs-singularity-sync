"""The dashboard rendered in a real browser for the progress states: slow but moving, quiet and
stuck, GC moving by its I/O, and data from an older exporter.  Needs Node with Playwright and a
Chromium it can launch; skipped otherwise (CI runs the static and node tests only)."""
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sync_status  # noqa: E402
from test_sync_status import HUB  # noqa: E402

PAGE = os.path.join(ROOT, 'status', 'index.html')
MINUTE = 60

# Loads the page for each case and reports what a reader sees.
PROBE = r"""
const { chromium } = require('playwright');
(async () => {
  const [base, casesJson] = process.argv.slice(2);
  const cases = JSON.parse(casesJson);
  const browser = await chromium.launch();
  const out = {};
  for (const [name, motion] of cases) {
    const ctx = await browser.newContext({ reducedMotion: motion });
    const page = await ctx.newPage();
    const errors = [];
    page.on('pageerror', e => errors.push(String(e)));
    await page.route('**/chart.umd.min.js', r => r.abort());
    await page.goto(base + '/' + name + '/index.html');
    await page.waitForSelector('[data-row="top"]', { timeout: 15000 });
    await page.waitForTimeout(300);
    out[name + '/' + motion] = await page.evaluate(() => {
      const q = sel => document.querySelector(sel);
      const fill = q('.pub .meter > div');
      const chip = q('.io-chip');
      return {
        pill: (q('#state-pill .pill-label') || {}).textContent || null,
        attention: (q('[data-row="attention"]') || {}).textContent || '',
        info: !!q('.alert.info'),
        rate: (q('.pub-rate') || {}).textContent || null,
        io: (q('.pub-io') || {}).textContent || null,
        fillMoving: fill ? fill.dataset.moving || null : null,
        fillAnimation: fill ? getComputedStyle(fill).animationName : null,
        chipMoving: chip ? chip.dataset.moving || null : null,
        chipAnimation: chip ? getComputedStyle(chip).animationName : null,
        live: document.querySelectorAll('.pub [aria-live]').length,
      };
    });
    out[name + '/' + motion].errors = errors;
    await ctx.close();
  }
  await browser.close();
  console.log(JSON.stringify(out));
})().catch(e => { console.error(e); process.exit(1); });
"""


def playwright_node():
    node = shutil.which('node')
    if not node:
        return None
    ok = subprocess.run([node, '-e', "require('playwright')"], stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL).returncode == 0
    return node if ok else None


class Clock(object):
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def tick(self, seconds):
        self.t += seconds


def strip_new_fields(snap):
    """What an exporter from before this change wrote: no rate, and the time rule alone."""
    cur = snap.get('current') or {}
    if cur.get('slow'):
        cur['possibly_stuck'] = True
        snap['sync']['possibly_stuck'] = True
    for key in ('slow', 'quiet_s'):
        cur.pop(key, None)
    pub = cur.get('publish') or {}
    for key in ('recent', 'last_movement_at'):
        pub.pop(key, None)
    snap['sync'].pop('slow', None)
    return snap


@unittest.skipUnless(playwright_node(), 'node with playwright is not installed')
class DashboardRenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = playwright_node()
        cls.tmp = tempfile.mkdtemp(prefix='render-')
        cases = {
            'slow': cls.make('slow'),
            'quiet': cls.make('quiet'),
            'gcio': cls.make('gcio'),
            'old': strip_new_fields(cls.make('slow')),
            'oldquiet': strip_new_fields(cls.make('quiet')),
        }
        for name, snap in cases.items():
            os.mkdir(os.path.join(cls.tmp, name))
            shutil.copy(PAGE, os.path.join(cls.tmp, name, 'index.html'))
            with open(os.path.join(cls.tmp, name, 'status.json'), 'w') as fp:
                json.dump(snap, fp)
        root = cls.tmp

        class Handler(http.server.SimpleHTTPRequestHandler):
            def translate_path(self, path):
                return os.path.join(root, path.split('?')[0].lstrip('/'))

            def log_message(self, *args):
                pass
        cls.server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        base = 'http://127.0.0.1:%d' % cls.server.server_address[1]
        probe = os.path.join(cls.tmp, 'probe.js')
        with open(probe, 'w') as fp:
            fp.write(PROBE)
        runs = [[name, 'no-preference'] for name in cases] + [['slow', 'reduce'], ['gcio', 'reduce']]
        res = subprocess.run([cls.node, probe, base, json.dumps(runs)], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, universal_newlines=True, timeout=180)
        if res.returncode != 0:
            cls.server.shutdown()
            raise unittest.SkipTest('browser could not run: ' + res.stderr[-300:])
        cls.seen = json.loads(res.stdout)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def make(cls, kind):
        """A snapshot from the real recorder, ending at the real current time."""
        db = os.path.join(cls.tmp, kind + '.sqlite')
        if os.path.exists(db):
            os.unlink(db)
        span = 16 * 3600 if kind == 'gcio' else 3 * 3600
        clock = Clock(time.time() - span)
        rec = sync_status.StatusRecorder(db, clock=clock, host='h', pid=1, boot_id='b', log=lambda m: None)
        rec.start_run('list', ['big/image:latest', 'ubuntu:latest'])
        rec.entry(0)
        rec.image_start(HUB + '/big/image:latest')
        rec.attempt(1)
        rec.note('built')
        rec.info(items_total=20000)
        rec.phase('publish')
        rec.publish_stage('starting')
        clock.tick(2)
        if kind == 'gcio':
            rec.publish_stage('gc')
            rec.publish_stage('gc_marking')
            rec.publish_progress(64500, clock(), force=True)
            marked, moved = clock(), 0
            while clock() < time.time() - 30:
                clock.tick(MINUTE)
                moved += 180 * 10 ** 6
                rec.publish_progress(64500, marked, force=True, io_bytes=moved)
        else:
            rec.publish_stage('processing')
            items = 0
            stop = time.time() - (40 * MINUTE if kind == 'quiet' else 30)
            while clock() < stop:
                clock.tick(30)
                items += 36
                rec.publish_progress(items // 100 * 100, clock(), force=True)
        conn = sync_status.connect(db, readonly=True)
        try:
            return sync_status.build_snapshot(conn, now=time.time(), check_liveness=False)
        finally:
            conn.close()

    def look(self, name, motion='no-preference'):
        seen = self.seen[name + '/' + motion]
        self.assertEqual(seen['errors'], [])
        self.assertEqual(seen['live'], 0)
        return seen

    def test_slow_but_moving(self):
        seen = self.look('slow')
        self.assertEqual(seen['pill'], 'Running · slower than usual')
        self.assertTrue(seen['info'])
        self.assertIn('Taking longer than usual but still moving: ', seen['attention'])
        self.assertIn('items in the last hour', seen['attention'])
        self.assertNotIn('Possibly stuck', seen['attention'])
        self.assertRegex(seen['rate'], r'^Processed [\d,]+ items in the last hour \(about 72 a minute\)')
        self.assertIn('left at this rate', seen['rate'])
        self.assertEqual(seen['fillMoving'], '1')
        self.assertEqual(seen['fillAnimation'], 'moving-stripe')

    def test_reduced_motion_keeps_the_bar_still(self):
        seen = self.look('slow', 'reduce')
        self.assertEqual(seen['fillMoving'], '1')
        self.assertEqual(seen['fillAnimation'], 'none')
        self.assertIn('Processed', seen['rate'])          # the text carries the meaning
        self.assertEqual(self.look('gcio', 'reduce')['chipAnimation'], 'none')

    def test_quiet_is_stuck(self):
        seen = self.look('quiet')
        self.assertEqual(seen['pill'], 'Possibly stuck')
        self.assertFalse(seen['info'])
        self.assertIn('Possibly stuck. ', seen['attention'])
        self.assertRegex(seen['attention'], r'No progress \(no output, items or I/O\) for [34]\dm')
        self.assertEqual(seen['fillMoving'], '0')
        self.assertEqual(seen['fillAnimation'], 'none')

    def test_gc_moving_by_io(self):
        seen = self.look('gcio')
        self.assertEqual(seen['pill'], 'Running · slower than usual')
        self.assertIn('Taking longer than usual but still moving: cvmfs_server read and wrote', seen['attention'])
        self.assertRegex(seen['io'], r'cvmfs_server read and wrote [12]\.\d\u00a0GB in the last 1\d min')
        self.assertEqual(seen['chipMoving'], '1')
        self.assertEqual(seen['chipAnimation'], 'moving-stripe')

    def test_old_data_renders_as_before(self):
        seen = self.look('old')
        self.assertEqual(seen['pill'], 'Possibly stuck')     # the old exporter's time rule
        self.assertNotIn('Taking longer than usual', seen['attention'])
        self.assertNotIn('No progress', seen['attention'])
        self.assertIsNone(seen['rate'])
        self.assertIsNone(seen['io'])
        self.assertFalse(seen['info'])
        self.assertEqual(seen['fillMoving'], '0')
        self.assertEqual(seen['fillAnimation'], 'none')
        old = self.look('oldquiet')
        self.assertEqual(old['pill'], 'Possibly stuck')
        self.assertNotIn('No progress', old['attention'])


if __name__ == '__main__':
    unittest.main()
