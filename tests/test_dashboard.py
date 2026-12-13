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
                      "getElementById('app')", "getElementById('banners')", 'commitRows(', 'commitBanners('):
            self.assertNotIn(early, before)
        for late in ("getElementById('state-pill')", 'document.title =', 'commitRows(rows)', 'commitBanners('):
            self.assertIn(late, body[commit:])
        self.assertIn("getElementById('app')", function_body(script, 'function commitRows(rows)'))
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


def css_of(html):
    return html[html.index('<style>') + len('<style>'):html.index('</style>')]


def block(css, header):
    """Declarations of the CSS block that starts with header, as a dict."""
    start = css.index(header)
    open_at = css.index('{', start)
    end = css.index('\n  }', open_at) if header.startswith('@') else css.index('}', open_at)
    body = css[open_at + 1:end]
    return dict(d.strip().split(':', 1) for d in body.split(';') if ':' in d)


class DashboardAccessibilityTest(unittest.TestCase):
    def setUp(self):
        self.html = read_page()
        self.script = script_of(self.html)
        self.css = css_of(self.html)

    def test_progress_bar_has_name_and_value_text(self):
        body = function_body(self.script, 'function runCard(sync)')
        self.assertIn("role: 'progressbar'", body)
        self.assertIn("'aria-label': 'Run progress'", body)
        self.assertIn("'aria-valuetext': entryText", body)
        self.assertIn("'Entry ' + fmtNum(p.entry) + ' of ' + fmtNum(p.entries_total)", body)

    def test_banners_are_a_status_region_touched_only_on_change(self):
        self.assertRegex(self.html, r'<div id="banners" role="status"></div>')
        commit = function_body(self.script, 'function commitBanners(b)')
        self.assertTrue(commit.lstrip().startswith('if (b.key !== shownBanners)'), commit[:80])
        self.assertIn('replaceChildren(...b.nodes)', commit)
        # The stale text must not contain anything that changes every minute.
        build = function_body(self.script, 'function buildBanners()')
        stale = build[build.index('Status data is stale'):]
        self.assertNotIn('fmtAgo', stale)

    def test_chart_bars_are_one_tab_stop_with_names(self):
        wire = function_body(self.script, 'function wireBars(svg, key, hits, describe)')
        for text in ("'ArrowLeft'", "'ArrowRight'", "'Home'", "'End'", "setAttribute('tabindex', i === active ? '0' : '-1')"):
            self.assertIn(text, wire)
        rect = function_body(self.script, 'function hitRect(key, i, attrs, label)')
        self.assertIn("role: 'img'", rect)
        self.assertIn("'aria-label': label", rect)
        self.assertNotIn('tabindex: 0', self.script)
        self.assertIn("role: 'group', 'aria-label': 'Images published per day", self.script)
        self.assertIn("role: 'group', 'aria-label': 'Median run duration per day", self.script)
        self.assertNotIn("role: 'img', 'aria-label': 'Images published", self.script)
        self.assertIn("' built, ' + fmtNum(d.relinked) + ' linked'", self.script)

    def test_escape_closes_tooltip_and_pointer_events_are_used(self):
        self.assertRegex(self.script, r"e\.key === 'Escape' && tipVisible\(\)\) hideTip\(\)")
        wire = function_body(self.script, 'function wireBars(svg, key, hits, describe)')
        for ev in ('pointermove', 'pointerleave', 'pointerdown'):
            self.assertIn("'" + ev + "'", wire)
        for old in ('mousemove', 'mouseleave'):
            self.assertNotIn(old, self.script)

    def test_pulse_runs_a_few_times_only(self):
        self.assertRegex(self.css, r'\.dot\.pulse \{ animation: pulse 2s ease-out 3; \}')
        self.assertNotIn('infinite; }\n  @keyframes pulse', self.css)
        self.assertIn('prefers-reduced-motion: reduce) { .dot.pulse { animation: none; } }', self.css)

    def test_target_sizes(self):
        self.assertIn('--target: 32px;', self.css)
        self.assertIn('@media (pointer: coarse) { :root { --target: 44px; } }', self.css)
        for selector in ('.theme-btn {', '.seg button {', 'details.table-view summary {'):
            start = self.css.index(selector)
            self.assertIn('min-height: var(--target)', self.css[start:self.css.index('}', start)], selector)

    def test_outcome_icons_have_role_and_headers_exist(self):
        body = function_body(self.script, 'function recentCard()')
        self.assertIn("role: 'img'", body)
        self.assertIn("thead', { class: 'vh' }", body)
        self.assertIn("thead', { class: 'vh' }", function_body(self.script, 'function rebuiltCard()'))
        self.assertIn('--neutral: #858585;', self.css)

    def test_series_two_light_colour_passes_contrast(self):
        light = block(self.css, ':root {')
        hexcolor = light['--series-2'].strip()
        chans = [int(hexcolor[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in chans]
        luminance = 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]
        self.assertGreaterEqual(1.05 / (luminance + 0.05), 3.0, hexcolor)

    def test_statistics_is_a_heading_and_card_titles_exclude_side_notes(self):
        self.assertIn("h('h2', { text: 'Statistics' })", self.script)
        head = function_body(self.script, 'function cardHead(level, title, aside)')
        self.assertIn("h('h' + level, { text: title })", head)
        self.assertIn("class: 'aside'", head)
        self.assertNotIn(".aside", function_body(self.script, 'function failingCard()').replace('aside', ''))

    def test_scrollable_regions_become_focusable_when_they_overflow(self):
        body = function_body(self.script, 'function markScrollables()')
        for text in ("'role', 'region'", "'tabindex', '0'", 'el.dataset.label', 'scrollWidth > el.clientWidth'):
            self.assertIn(text, body)
        self.assertGreaterEqual(self.script.count("'data-label':"), 3)  # two table views are one builder


class DashboardDesignTest(unittest.TestCase):
    def setUp(self):
        self.html = read_page()
        self.script = script_of(self.html)
        self.css = css_of(self.html)

    def test_font_sizes_come_from_the_scale(self):
        scale = dict(re.findall(r'(--fs-[\w-]+):\s*(\d+)px;', self.css))
        self.assertLessEqual(len(set(scale.values())), 8, scale)
        for decl in re.findall(r'font-size:\s*([^;}]+)', self.css):
            self.assertRegex(decl.strip(), r'^var\(--fs-[\w-]+\)$')
        self.assertNotRegex(self.css, r'font:\s*\d')
        self.assertNotRegex(self.html, r"font-size:\s*\d")  # no inline sizes either

    def test_dark_tokens_are_identical_in_both_blocks(self):
        auto = block(self.css, ':root:where(:not([data-theme="light"]))')
        forced = block(self.css, ':root[data-theme="dark"]')
        self.assertTrue(auto)
        self.assertEqual(auto, forced)

    def test_no_duplicated_colour_literals_in_animation(self):
        keyframes = self.css[self.css.index('@keyframes pulse'):self.css.index('@media (prefers-reduced-motion: reduce) { .dot.pulse')]
        self.assertNotIn('rgba(10, 172, 35', keyframes)
        self.assertIn('var(--good)', keyframes)

    def test_load_error_card_uses_the_banner_treatment(self):
        rule = self.css[self.css.index('.card.load-error {'):]
        rule = rule[:rule.index('}')]
        self.assertIn('background: var(--crit-wash)', rule)
        self.assertNotIn('border-left', rule)

    def test_one_time_format_rule(self):
        self.assertIn('RELATIVE_LIMIT_S = 48 * 3600', self.script)
        self.assertNotIn('function fmtSpan', self.script)
        self.assertIn("'since ' + new Date", function_body(self.script, 'function fmtFailingFor(iso)'))

    def test_linked_wording_is_consistent(self):
        self.assertNotIn('Linked to existing content', self.html)
        self.assertIn('LINKED_NOTE', self.script)

    def test_failing_images_wording_and_groups(self):
        self.assertIn('No success on record', self.script)
        self.assertNotIn("'≥ '", self.script)
        body = function_body(self.script, 'function failingCard()')
        self.assertIn('failing_total', body)
        self.assertIn("'showing ' + rows.length + ' of ' + total", body)
        self.assertIn('Never succeeded', body)

    def test_idle_next_card_uses_last_run_basis(self):
        body = function_body(self.script, 'function nextCard()')
        self.assertIn("snap.next_basis === 'last_run'", body)
        self.assertIn('First up in the next run', body)

    def test_stuck_hides_estimate_and_total_timer_is_conditional(self):
        run = function_body(self.script, 'function runCard(sync)')
        self.assertIn('unknown while stuck', run)
        self.assertIn('&& !stuck', run)
        cur = function_body(self.script, 'function currentCard(sync, cur)')
        self.assertIn('sincePhase - sinceStart > 60', cur)
        self.assertIn('showTotal ?', cur)

    def test_idle_hero_is_the_last_run_result(self):
        body = function_body(self.script, 'function idleCard(sync)')
        for text in ("'took'", "'finished'", 'is due now', 'or right away if that has passed'):
            self.assertIn(text, body)
        self.assertNotIn('any moment now', self.html)

    def test_partial_day_is_marked(self):
        self.assertIn('(today so far)', self.script)
        self.assertGreaterEqual(self.script.count('(today so far)'), 4)
        self.assertIn("'stroke-dasharray': '3 2'", self.script)


class DashboardRefreshTest(unittest.TestCase):
    def setUp(self):
        self.script = script_of(read_page())

    def test_unchanged_sections_are_kept(self):
        body = function_body(self.script, 'function commitRows(rows)')
        self.assertIn('old[i]._fp !== node._fp', body)
        self.assertIn('replaceWith(node)', body)
        self.assertIn('function fingerprint(node)', self.script)

    def test_reader_state_survives_a_refresh(self):
        render = function_body(self.script, 'function render()')
        self.assertIn("details[data-key][open]", render)
        self.assertIn('restoreFocus(kept.focusKey, kept.tipWas)', render)
        self.assertIn("open: openKeys.has('table-' + key)", self.script)
        # Only sections that were replaced redraw their charts, so a kept chart keeps its focus.
        self.assertIn('kept.fresh.forEach', render)
        # A rebuilt focus target must be found again by a stable key.
        self.assertIn("'data-key': 'bar-' + key + '-' + i", self.script)
        self.assertIn("'data-key': 'seg-' + wn", self.script)

    def test_pill_is_rebuilt_on_every_render_to_pulse_again(self):
        self.assertIn("getElementById('state-pill').replaceChildren(pill)", function_body(self.script, 'function render()'))

    def test_relative_times_are_live(self):
        self.assertNotIn('fmtAgo(r.', self.script)
        self.assertNotIn('fmtAgo(lr.', self.script)


if __name__ == '__main__':
    unittest.main()
