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


def function_body(script, header):
    """Source text of the function whose declaration starts with header (brace matching)."""
    start = script.index(header)
    open_at = script.index('{', start)
    depth = 0
    for i in range(open_at, len(script)):
        if script[i] == '{':
            depth += 1
        elif script[i] == '}':
            depth -= 1
            if depth == 0:
                return script[open_at + 1:i]
    raise AssertionError('unbalanced braces after ' + header)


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
        script = script_of(self.html)
        self.assertNotIn('setInterval(load', self.html)
        self.assertIn('visibilitychange', self.html)
        # The only setInterval is the 1 second tick for the live clocks.
        self.assertEqual(re.findall(r'setInterval\(([^;]*)\)', script), ['tick, 1000'])
        # poll() starts with the in-flight guard.
        body = function_body(script, 'async function poll(force)')
        self.assertTrue(body.lstrip().startswith('if (inflight) return;'), body[:80])
        # Polling is a single setTimeout handle, cleared before it is rescheduled.
        timeouts = re.findall(r'(\w+)\s*=\s*setTimeout\(\s*\(\)\s*=>\s*poll\(', script)
        self.assertEqual(timeouts, ['pollTimer'])
        sched = function_body(script, 'function schedule(delay)')
        self.assertLess(sched.index('clearTimeout(pollTimer)'), sched.index('pollTimer = setTimeout('))
        # Every call that starts a poll is either the guarded poll() or the timer in schedule().
        for call in re.findall(r'\bpoll\([^)]*\)', script):
            self.assertIn(call, ('poll(true)', 'poll(false)', 'poll(force)'))
        self.assertEqual(len(re.findall(r'setTimeout\(\s*\(\)\s*=>\s*poll\(', script)), 1)

    def test_no_em_or_en_dashes(self):
        for ch, name in ((chr(0x2014), 'em dash'), (chr(0x2013), 'en dash')):
            self.assertNotIn(ch, self.html, name)

    def test_fetch_options(self):
        self.assertIn("cache: 'no-cache'", self.html)
        self.assertIn('AbortController', self.html)
        self.assertIn('FETCH_TIMEOUT_MS = 20000', self.html)

    def test_failure_kinds_have_messages(self):
        script = script_of(self.html)
        sentence = function_body(script, 'function failureSentence(f)')
        short = script[script.index('const FAILURE_SHORT'):script.index('function failureSentence')]
        for kind in ('timeout', 'http', 'network', 'render'):
            self.assertIn("case '" + kind + "'", sentence)
            self.assertIn(kind + ':', short)
        self.assertIn('default:', sentence)  # invalid
        self.assertIn('invalid:', short)
        for text in ('timed out', 'answered with HTTP', 'No readable response from', 'CORS rule', 'location.origin',
                     'not valid status data', 'this page could not display it', 'newer format'):
            self.assertIn(text, sentence)
        for text in ('Could not load the sync status', 'Retry now', 'Trying again in', 'Could not refresh the status'):
            self.assertIn(text, script)

    def test_error_card_live_region_excludes_countdown(self):
        script = script_of(self.html)
        self.assertEqual(script.count("role: 'alert'"), 1)
        card = function_body(script, 'function renderLoadError(f)')
        start = card.index("h('div', { role: 'alert' }")
        # Find the matching close of the live-region h('div', ...) call.
        depth, i = 0, card.index('(', start)
        for j in range(i, len(card)):
            depth += (card[j] == '(') - (card[j] == ')')
            if depth == 0:
                live = card[start:j + 1]
                break
        self.assertIn('Could not load the sync status', live)
        self.assertIn('load-error-text', live)
        for outside in ('retry-count', 'Retry now', 'DATA_URL.href'):
            self.assertNotIn(outside, live)
            self.assertIn(outside, card)
        # A changed failure kind updates the sentence in place.
        self.assertIn("getElementById('load-error-text')", card)
        self.assertNotIn('role', function_body(script, 'function updateRetry()'))

    def test_render_is_transactional(self):
        script = script_of(self.html)
        body = function_body(script, 'function render()')
        commit = body.index("getElementById('repo').textContent")
        before = body[:commit]
        for early in ("getElementById('repo')", "getElementById('state-pill')", 'document.title =',
                      "getElementById('app')", "getElementById('banners')"):
            self.assertNotIn(early, before)
        for late in ("getElementById('state-pill')", 'document.title =', "getElementById('app').replaceChildren",
                     'commitBanners('):
            self.assertIn(late, body[commit:])
        poll_body = function_body(script, 'async function poll(force)')
        self.assertIn('console.error(err)', poll_body)
        self.assertIn("new FetchFailure('render')", poll_body)

    def test_loading_and_schema_states(self):
        self.assertIn('aria-busy="true"', self.html)
        self.assertIn('Loading sync status from', self.html)
        self.assertIn('prefers-reduced-motion', self.html)
        self.assertIn('SUPPORTED_SCHEMA = 1', self.html)
        self.assertIn('reload the page', self.html)
        self.assertIn("'Data from '", self.html)


if __name__ == '__main__':
    unittest.main()
