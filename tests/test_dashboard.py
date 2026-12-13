"""Static checks for status/index.html (no browser needed)."""
import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = os.path.join(ROOT, 'status', 'index.html')


def read_page():
    with open(PAGE, encoding='utf-8') as fp:
        return fp.read()


def script_of(html):
    return html[html.index('<script>') + len('<script>'):html.index('</script>')]


class DashboardPageTest(unittest.TestCase):
    def setUp(self):
        self.html = read_page()

    def test_script_parses(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node not installed')
        with tempfile.NamedTemporaryFile('w', suffix='.js', delete=False, encoding='utf-8') as fp:
            fp.write(script_of(self.html))
        try:
            result = subprocess.run([node, '--check', fp.name], capture_output=True, text=True)
        finally:
            os.unlink(fp.name)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_single_data_url_meta_tag_with_default(self):
        tags = re.findall(r'<meta\s[^>]*name="cvmfs-sync-status-url"[^>]*>', self.html)
        self.assertEqual(len(tags), 1)
        self.assertIn('content="status.json"', tags[0])
        self.assertIn("new URL((meta && meta.content) || 'status.json', location.href)", self.html)

    def test_no_html_injection_apis(self):
        for banned in ('innerHTML', 'outerHTML', 'insertAdjacentHTML', 'document.write'):
            self.assertNotIn(banned, self.html)

    def test_no_overlapping_polling(self):
        self.assertNotIn('setInterval(load', self.html)
        self.assertIn('setTimeout', self.html)
        self.assertIn('visibilitychange', self.html)

    def test_no_em_or_en_dashes(self):
        for ch, name in ((chr(0x2014), 'em dash'), (chr(0x2013), 'en dash')):
            self.assertNotIn(ch, self.html, name)

    def test_fetch_options(self):
        self.assertIn("cache: 'no-cache'", self.html)
        self.assertIn('AbortController', self.html)
        self.assertIn('FETCH_TIMEOUT_MS = 20000', self.html)

    def test_failure_kinds_have_messages(self):
        for kind in ('timeout', 'http', 'network', 'invalid'):
            self.assertIn("'" + kind + "'", self.html)
        for text in ('timed out', 'answered with HTTP', 'CORS rule', 'location.origin',
                     'not valid status data', 'Could not load the sync status',
                     'Retry now', 'Trying again in', 'Could not refresh the status'):
            self.assertIn(text, self.html)
        self.assertIn('role: \'alert\'', self.html)

    def test_loading_and_schema_states(self):
        self.assertIn('aria-busy="true"', self.html)
        self.assertIn('Loading sync status from', self.html)
        self.assertIn('prefers-reduced-motion', self.html)
        self.assertIn('SUPPORTED_SCHEMA = 1', self.html)
        self.assertIn('reload the page', self.html)
        self.assertIn("'Data from '", self.html)


if __name__ == '__main__':
    unittest.main()
