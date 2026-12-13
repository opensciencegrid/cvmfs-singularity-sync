#!/usr/bin/env python3
"""Package the status dashboard for GitHub Pages.

Copies status/index.html to OUT/index.html with the content of the
<meta name="cvmfs-sync-status-url"> tag replaced by the (HTML-escaped) URL of
status.json, and writes an empty OUT/.nojekyll. Standard library only.
"""
import argparse
import html
import os
import re
import sys
from urllib.parse import urlsplit

META_RE = re.compile(
    rb'<meta\s+name="cvmfs-sync-status-url"\s+content="([^"]*)"(\s*/?)>', re.IGNORECASE)


class BuildError(Exception):
    pass


def check_url(url, allow_http=False):
    if not url or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        raise BuildError('data URL must be non-empty and contain no whitespace or control characters')
    parts = urlsplit(url)
    allowed = ('https', 'http') if allow_http else ('https',)
    if parts.scheme not in allowed:
        raise BuildError('data URL must be an absolute %s URL, got %r'
                         % (' or '.join(s + '://' for s in allowed), url))
    if not parts.netloc or not parts.hostname:
        raise BuildError('data URL has no host: %r' % url)


def inject(page, url):
    """Return page (bytes) with the meta tag content replaced by url."""
    matches = list(META_RE.finditer(page))
    if len(matches) != 1:
        raise BuildError('expected exactly one <meta name="cvmfs-sync-status-url" content="..."> '
                         'tag, found %d' % len(matches))
    m = matches[0]
    new = b'<meta name="cvmfs-sync-status-url" content="' + \
        html.escape(url, quote=True).encode('utf-8') + b'"' + m.group(2) + b'>'
    return page[:m.start()] + new + page[m.end():]


def build(data_url, source, out, allow_http=False):
    check_url(data_url, allow_http)
    try:
        with open(source, 'rb') as f:
            page = f.read()
    except OSError as e:
        raise BuildError('cannot read %s: %s' % (source, e))
    result = inject(page, data_url)
    try:
        os.makedirs(out, exist_ok=True)
        with open(os.path.join(out, 'index.html'), 'wb') as f:
            f.write(result)
        with open(os.path.join(out, '.nojekyll'), 'wb'):
            pass
    except OSError as e:
        raise BuildError('cannot write to %s: %s' % (out, e))


def main(argv=None):
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--data-url', required=True, help='absolute https URL of status.json')
    ap.add_argument('--source', default=os.path.join(here, 'index.html'),
                    help='page to package (default: index.html next to this script)')
    ap.add_argument('--out', default='_site', help='output directory (default: _site)')
    ap.add_argument('--allow-http', action='store_true',
                    help='accept an http:// URL (local testing only)')
    args = ap.parse_args(argv)
    try:
        build(args.data_url, args.source, args.out, args.allow_http)
    except BuildError as e:
        print('build_pages: error: %s' % e, file=sys.stderr)
        return 1
    print('wrote %s/index.html' % args.out)
    return 0


if __name__ == '__main__':
    sys.exit(main())
