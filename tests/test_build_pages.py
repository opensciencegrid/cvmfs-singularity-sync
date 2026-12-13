import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'status'))
import build_pages  # noqa: E402

META = b'<meta name="cvmfs-sync-status-url" content="status.json">'
PAGE = (b'<!DOCTYPE html>\r\n<html><head>\n  <title>t</title>\n  ' + META +
        b'\n</head>\n<body>\xc3\xa9 \r\n<script>var a = "<meta";</script></body></html>\n')
URL = 'https://bucket.example.org/cvmfs-sync-status/status.json'


class BuildPagesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.src = os.path.join(self.tmp.name, 'index.html')
        self.out = os.path.join(self.tmp.name, 'site')

    def write(self, data):
        with open(self.src, 'wb') as f:
            f.write(data)

    def run_main(self, *args):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            rc = build_pages.main(['--source', self.src, '--out', self.out] + list(args))
        return rc, err.getvalue()

    def result(self):
        with open(os.path.join(self.out, 'index.html'), 'rb') as f:
            return f.read()

    def test_injects_url_and_leaves_rest_unchanged(self):
        self.write(PAGE)
        rc, _ = self.run_main('--data-url', URL)
        self.assertEqual(rc, 0)
        expected = PAGE.replace(META, b'<meta name="cvmfs-sync-status-url" content="' +
                                URL.encode() + b'">')
        self.assertEqual(self.result(), expected)

    def test_writes_nojekyll(self):
        self.write(PAGE)
        self.run_main('--data-url', URL)
        path = os.path.join(self.out, '.nojekyll')
        self.assertTrue(os.path.exists(path))
        self.assertEqual(os.path.getsize(path), 0)

    def test_escapes_quotes_and_ampersands(self):
        self.write(PAGE)
        rc, _ = self.run_main('--data-url', 'https://h.example/s.json?a=1&b="x"&c=<y>\'')
        self.assertEqual(rc, 0)
        out = self.result()
        self.assertIn(b'content="https://h.example/s.json?a=1&amp;b=&quot;x&quot;&amp;c=&lt;y&gt;&#x27;"', out)
        self.assertEqual(out.count(b'<meta name="cvmfs-sync-status-url"'), 1)

    def test_self_closing_tag_style_preserved(self):
        self.write(PAGE.replace(META, META[:-1] + b' />'))
        self.assertEqual(self.run_main('--data-url', URL)[0], 0)
        self.assertIn(b'content="' + URL.encode() + b'" />', self.result())

    def test_rejects_http_without_flag(self):
        self.write(PAGE)
        rc, err = self.run_main('--data-url', 'http://h.example/status.json')
        self.assertEqual(rc, 1)
        self.assertIn('https', err)
        self.assertFalse(os.path.exists(os.path.join(self.out, 'index.html')))

    def test_allow_http(self):
        self.write(PAGE)
        rc, _ = self.run_main('--data-url', 'http://127.0.0.1:5055/b/status.json', '--allow-http')
        self.assertEqual(rc, 0)
        self.assertIn(b'content="http://127.0.0.1:5055/b/status.json"', self.result())

    def test_allow_http_still_rejects_other_schemes(self):
        self.write(PAGE)
        for bad in ('javascript:alert(1)', 'ftp://h/x', 'file:///etc/passwd'):
            self.assertEqual(self.run_main('--data-url', bad, '--allow-http')[0], 1, bad)

    def test_rejects_relative_and_malformed_urls(self):
        self.write(PAGE)
        for bad in ('status.json', '/status.json', '//h.example/status.json', 'https://',
                    'https:///status.json', '', 'https://h.example/a b', 'https://h.example/\n'):
            self.assertEqual(self.run_main('--data-url', bad)[0], 1, repr(bad))

    def test_missing_meta_tag(self):
        self.write(b'<html><head></head></html>')
        rc, err = self.run_main('--data-url', URL)
        self.assertEqual(rc, 1)
        self.assertIn('found 0', err)

    def test_duplicate_meta_tag(self):
        self.write(PAGE.replace(b'</head>', META + b'</head>'))
        rc, err = self.run_main('--data-url', URL)
        self.assertEqual(rc, 1)
        self.assertIn('found 2', err)

    def test_other_meta_names_do_not_match(self):
        self.write(b'<head><meta name="cvmfs-sync-status-url-x" content="a">'
                   b'<meta name="other" content="b"></head>')
        self.assertEqual(self.run_main('--data-url', URL)[0], 1)

    def test_missing_source(self):
        rc, err = self.run_main('--data-url', URL)
        self.assertEqual(rc, 1)
        self.assertIn('cannot read', err)

    def test_cli_exit_status_and_stderr(self):
        self.write(b'<html></html>')
        p = subprocess.run([sys.executable, os.path.join(ROOT, 'status', 'build_pages.py'),
                            '--data-url', URL, '--source', self.src, '--out', self.out],
                           capture_output=True, text=True)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(p.stdout, '')
        self.assertIn('error', p.stderr)

    def test_real_page(self):
        real = os.path.join(ROOT, 'status', 'index.html')
        with open(real, 'rb') as f:
            page = f.read()
        if page.count(b'cvmfs-sync-status-url') == 0:
            self.skipTest('status/index.html does not contain the cvmfs-sync-status-url meta tag yet')
        self.src = real
        rc, err = self.run_main('--data-url', URL)
        self.assertEqual(rc, 0, err)
        out = self.result()
        self.assertIn(b'content="' + URL.encode() + b'"', out)
        self.assertEqual(len(out.splitlines()), len(page.splitlines()))


if __name__ == '__main__':
    unittest.main()
