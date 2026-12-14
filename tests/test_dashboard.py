"""Static checks for status/index.html (no browser needed)."""
import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = os.path.join(ROOT, 'status', 'index.html')

# The charts library: one pinned version from jsDelivr, protected by Subresource Integrity. The
# hash is the sha384 of dist/chart.umd.min.js in the chart.js npm package of that version:
#   openssl dgst -sha384 -binary chart.umd.min.js | openssl base64 -A
# To upgrade, change the version in the URL, recompute the hash, and update both constants. The
# CI workflow (status-tests.yml) downloads the package and fails if the page's hash is wrong.
CHART_URL = 'https://cdn.jsdelivr.net/npm/chart.js@4.6.3/dist/chart.umd.min.js'
CHART_INTEGRITY = 'sha384-15+MaZPOQzB6LgzespevqKOM2SRE6r5627BhWsFOtm0OQQS0adbw35Gsmt3mxPVE'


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


def function_body_text(script, header):
    """The whole function (header and body) as source text."""
    start = script.index(header)
    return script[start:script.index('{', start)] + '{' + function_body(script, header) + '}'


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
            result = subprocess.run([node, '--check', fp.name], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        finally:
            os.unlink(fp.name)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_single_data_url_meta_tag_with_default(self):
        tags = re.findall(r'<meta\s[^>]*name="cvmfs-sync-status-url"[^>]*>', self.html)
        self.assertEqual(len(tags), 1)
        self.assertIn('content="status.json"', tags[0])
        self.assertIn("new URL((meta && meta.content) || 'status.json', location.href)", self.html)

    def test_null_results_are_not_appended_as_text(self):
        # DOM append() turns null into the text "null" (h() skips nulls, append() does not), so a
        # call to a function that can return null must not be a bare argument of append().
        script = script_of(self.html)
        nullable = {m.group(1) for m in re.finditer(r'\nfunction (\w+)\(', script)
                    if 'return null' in function_body(script, 'function %s(' % m.group(1))}
        self.assertIn('timeAxis', nullable)
        for m in re.finditer(r'\b(%s)\(' % '|'.join(sorted(nullable)), script):
            # The innermost parenthesis that is still open at the call.
            depth, i = 0, m.start() - 1
            while i >= 0:
                if script[i] == ')':
                    depth += 1
                elif script[i] == '(':
                    if depth == 0:
                        break
                    depth -= 1
                i -= 1
            if i < 0 or not re.search(r'\.(append|prepend|replaceChildren|before|after)$', script[:i]):
                continue
            # The end of the call, and what follows it.
            depth, j = 0, m.end() - 1
            while True:
                depth += {'(': 1, ')': -1}.get(script[j], 0)
                j += 1
                if depth == 0:
                    break
            before = script[:m.start()].rstrip()[-1:]
            after = script[j:].lstrip()[:1]
            self.assertFalse(before in '(,' and after in ',)',
                             '%s() can return null and is passed straight to append(): %s'
                             % (m.group(1), script[m.start():j]))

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
        for text in ('Could not load the sync status', 'Retry now', 'Trying again in', 'Could not refresh ('):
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
        for early in ("getElementById('repo')", 'commitSignal(', 'document.title =',
                      "getElementById('app')", "getElementById('banners')", 'commitRows(', 'commitBanners('):
            self.assertNotIn(early, before)
        for late in ('commitSignal(sig, pill)', 'commitRows(rows)', 'commitBanners('):
            self.assertIn(late, body[commit:])
        self.assertIn('document.title =', function_body(script, 'function commitSignal(sig, pill)'))
        self.assertIn("getElementById('app')", function_body(script, 'function commitRows(rows)'))
        apply_body = function_body(script, 'function applyData(data)')
        self.assertIn('console.error(err)', apply_body)
        self.assertIn("new FetchFailure('render')", apply_body)
        self.assertIn('snap = prev', apply_body)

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
        body = function_body(self.script, 'function runCard(sync, cur)')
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

    def test_charts_are_named_images_and_the_table_is_the_keyboard_path(self):
        create = function_body(self.script, 'function createChart(slot)')
        self.assertIn("h('canvas', { role: 'img', 'aria-label': m.label, tabindex: '0' })", create)
        # The label is refreshed with the data.
        self.assertIn("entry.canvas.setAttribute('aria-label', m.label)", function_body(self.script, 'function syncChart(entry)'))
        model = function_body(self.script, 'function chartModel(key, days, today)')
        self.assertIn("'Images published per day, last 30 days: '", model)
        self.assertIn("' built and '", model)
        self.assertIn("' linked in total, most on '", model)
        self.assertIn("'Median run time per day, last 30 days: '", model)
        self.assertIn("'latest '", model)
        self.assertIn("', range '", model)
        # The canvas is one Tab stop: Left and Right move between days, Home and End jump to the ends,
        # Escape and leaving the canvas close the tooltip. Mouse, touch and keyboard share one presenter.
        keys = function_body(self.script, 'function chartKeydown(entry, e)')
        for key in ("'ArrowLeft'", "'ArrowRight'", "'Home'", "'End'"):
            self.assertIn(key, keys)
        focus = function_body(self.script, 'function focusDay(entry, i, announce)')
        self.assertIn('chart.setActiveElements(spots)', focus)
        self.assertIn('presentTip(entry, i)', focus)
        self.assertIn('entry.live.textContent', focus)
        self.assertIn("canvas.addEventListener('keydown', e => chartKeydown(entry, e))", create)
        self.assertIn("canvas.addEventListener('blur'", create)
        self.assertIn("role: 'status'", create)
        # A refresh keeps the selected day (found again by its date) and the table stays as the other path.
        sync = function_body(self.script, 'function syncChart(entry)')
        self.assertIn('d.date === entry.activeDate', sync)
        self.assertNotIn('<svg', self.html.split('<script>')[0].split('</style>')[1])
        table = function_body(self.script, 'function tableView(days, key, today)')
        self.assertIn("h('summary', { 'data-key': 'summary-' + key, text: 'Show as table' })", table)
        self.assertIn("'Images published per day, table'", table)

    def test_escape_closes_tooltip_and_pointer_events_are_used(self):
        self.assertRegex(self.script, r"e\.key === 'Escape' && tipVisible\(\)\) hideTip\(\)")
        self.assertIn("const CHART_EVENTS = ['pointermove', 'pointerleave', 'pointerdown'];", self.script)
        self.assertIn('events: CHART_EVENTS', self.script)
        # A finger only taps; the mouse events a browser makes up after a tap are ignored.
        self.assertIn("e.pointerType !== 'mouse' && e.type !== 'pointerdown'", self.script)
        for old in ('mousemove', 'mouseleave', "'mouseout'", "'touchstart'"):
            self.assertNotIn(old, self.script)
        # A tap anywhere that is not a chart, and a scroll, close the tooltip.
        self.assertIn("e.target.closest('.chart-box')", self.script)
        self.assertRegex(self.script, r"addEventListener\('scroll', \(\) => \{ if \(tipVisible\(\)\) hideTip\(\); \}")

    def test_pulse_runs_a_few_times_only(self):
        self.assertRegex(self.css, r'\.dot\.pulse \{ animation: pulse 2s ease-out 3; \}')
        self.assertNotIn('infinite; }\n  @keyframes pulse', self.css)
        self.assertIn('prefers-reduced-motion: reduce) { .dot.pulse { animation: none; } }', self.css)

    def test_target_sizes(self):
        self.assertIn('--target: 32px;', self.css)
        self.assertIn('@media (pointer: coarse) { :root { --target: 44px; --target-primary: 44px; } }', self.css)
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
        self.assertIn("'Statistics'", self.script)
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
        run = function_body(self.script, 'function etaState(sync, cur)') + function_body(self.script, 'function etaBlock(sync, cur)')
        self.assertIn('stuck', run)
        self.assertIn("'time left'", run)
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
        self.assertGreaterEqual(self.script.count('(today so far)'), 2)
        self.assertIn('ctx.setLineDash([3, 2])', self.script)
        self.assertIn('withAlpha(color, 0.3)', self.script)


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
        self.assertIn('restoreFocus(kept.focusKey)', render)
        self.assertIn("openKeys.has('table-' + key)", self.script)
        # Only sections that were replaced get their charts attached; a chart that exists moves into
        # its new slot and takes the new data (same instance), so an open tooltip stays.
        self.assertIn('kept.fresh.forEach', render)
        self.assertNotIn('hideTip', render)
        # A rebuilt focus target must be found again by a stable key.
        self.assertIn("'data-key': 'seg-' + wn", self.script)

    def test_pill_is_rebuilt_on_every_render_to_pulse_again(self):
        self.assertIn('commitSignal(sig, pill)', function_body(self.script, 'function render()'))
        self.assertIn("old.replaceWith(pill)", function_body(self.script, 'function commitSignal(sig, pill)'))

    def test_relative_times_are_live(self):
        self.assertNotIn('fmtAgo(r.', self.script)
        self.assertNotIn('fmtAgo(lr.', self.script)


class DashboardPass3Test(unittest.TestCase):
    """Image lookup, failure causes, live regions, links, glossary and other pass 3 items."""

    def setUp(self):
        self.html = read_page()
        self.script = script_of(self.html)

    def test_search_landmark_label_and_count_region(self):
        self.assertRegex(self.html, r'<div class="search" role="search">')
        self.assertIn('Find an image or list entry', self.html)
        self.assertRegex(self.html, r'id="search-count"[^>]*aria-live="polite"')
        self.assertIn('Not in the image list.', self.script)
        self.assertIn('entries_url', self.script)
        self.assertIn("'Escape'", self.script)

    def test_no_countdown_inside_live_regions(self):
        # The refresh banner text is announced; the per-second age and countdown are outside.
        self.assertRegex(self.html, r'<div id="banners" role="status"></div>')
        self.assertRegex(self.html, r'id="banner-extra"')
        self.assertNotRegex(self.html, r'id="banner-extra"[^>]*(role|aria-live)')
        banners = function_body(self.script, 'function buildBanners()')
        self.assertNotIn('Next try in', banners)
        self.assertNotRegex(self.html, r'id="pause-note"[^>]*aria-live="assertive"')
        self.assertRegex(self.html, r'id="state-pill"[^>]*role="status"')

    def test_tab_title_and_favicon(self):
        self.assertIn('rel="icon"', self.html)
        self.assertIn('id="favicon"', self.html)
        title = function_body(self.script, 'function tabTitle(sig)')
        self.assertIn('BASE_TITLE', title)
        self.assertIn("setAttribute('href'", self.script)
        self.assertNotIn('innerHTML', self.script)

    def test_links_come_from_named_constants_only(self):
        for url in ('https://portal.osg-htc.org/documentation/htc_workloads/using_software/containers-singularity/',
                    'https://github.com/opensciencegrid/cvmfs-singularity-sync/issues',
                    'https://github.com/opensciencegrid/cvmfs-singularity-sync'):
            self.assertEqual(self.html.count("'" + url + "'"), 1, url)
        urls = set(re.findall(r'https?://[^\s\'"<>)]+', self.html))
        allowed_prefixes = ('https://portal.osg-htc.org/', 'https://github.com/opensciencegrid/cvmfs-singularity-sync',
                            'http://www.w3.org/2000/svg', CHART_URL)
        for url in urls:
            self.assertTrue(url.startswith(allowed_prefixes), url)

    def test_glossary_and_labels(self):
        for text in ('What these terms mean', 'Tag listing failed', 'Wildcard entries', 'Manifest', 'Publish',
                     'Tiles show:', 'CVMFS publish step', 'Images failing now', 'Needs attention',
                     'New since the last run', 'Details for maintainers', 'Pause updates'):
            self.assertIn(text, self.html)
        self.assertIn('Worker nodes see a new image some minutes after it is published here.', self.script)

    def test_structure_hooks(self):
        for text in ('tabular-nums', '#updated:empty', '.btn-primary', "role: 'list'", "'aria-current'",
                     "'aria-expanded'", "id: 'failing'", "id: 'next'", "id: 'recently-added'", "card.id = 'runs'",
                     "'fail-' + (n > 1", ':target', 'counter-increment'):
            self.assertIn(text, self.html)

    def test_no_dashes_or_model_names(self):
        for path in (PAGE, os.path.join(ROOT, 'sync_status.py'), os.path.join(ROOT, 'cvmfs-sync-status'),
                     os.path.join(ROOT, 'tests', 'test_dashboard.py'), os.path.join(ROOT, 'tests', 'test_sync_status.py')):
            with open(path, encoding='utf-8') as fp:
                text = fp.read()
            self.assertNotIn('\u2014', text, path)
            self.assertNotIn('\u2013', text, path)

    def test_failure_cause_mapping(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        start = self.script.index('const CAUSES = [')
        end = self.script.index('function failureCause(error)')
        code = self.script[start:end] + function_body_text(self.script, 'function failureCause(error)')
        cases = {
            'Docker-Content-Digest header missing': 'digest',
            "CalledProcessError: Command 'singularity build' returned non-zero": 'build',
            '403 Forbidden': 'access',
            '401 Unauthorized': 'access',
            '404 Client Error: Not Found': 'notfound',
            'ConnectionError: Max retries exceeded': 'unreachable',
            '503 Service Unavailable': 'unreachable',
            'something odd': 'other',
            '': 'other',
        }
        prog = code + '\nconst cases = ' + __import__('json').dumps(cases) + ';\n' + \
            'const out = {}; for (const k of Object.keys(cases)) out[k] = failureCause(k).id;\nconsole.log(JSON.stringify(out));'
        res = subprocess.run([node, '-e', prog], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        got = __import__('json').loads(res.stdout)
        self.assertEqual(got, cases)


class DashboardChartsTest(unittest.TestCase):
    """Chart.js from a CDN with Subresource Integrity, the fallback, and how the charts are drawn."""

    def setUp(self):
        self.html = read_page()
        self.script = script_of(self.html)
        self.css = css_of(self.html)

    def test_library_tag_is_pinned_with_integrity(self):
        tags = re.findall(r'<script\b[^>]*\ssrc=[^>]*>', self.html)
        self.assertEqual(len(tags), 1, tags)
        tag = tags[0]
        self.assertEqual(re.findall(r'\ssrc="([^"]*)"', tag), [CHART_URL])
        self.assertEqual(re.findall(r'\sintegrity="([^"]*)"', tag), [CHART_INTEGRITY])
        self.assertIn(' crossorigin="anonymous"', tag)
        self.assertIn(' referrerpolicy="no-referrer"', tag)
        self.assertIn(' id="chartjs"', tag)
        # Async, and after the page script, so it never delays the first render and the page
        # script's load and error listeners exist before it can finish.
        self.assertRegex(tag, r'\sasync[\s>]')
        self.assertNotIn(' defer', tag)
        self.assertGreater(self.html.index(tag), self.html.index('</script>'))
        self.assertRegex(CHART_INTEGRITY, r'^sha384-[A-Za-z0-9+/]{64}$')

    def test_nothing_else_is_loaded_from_elsewhere(self):
        self.assertEqual(len(re.findall(r'<script\b', self.html)), 2)
        self.assertNotRegex(self.html, r'<link\b[^>]*rel="(stylesheet|preload|modulepreload|prefetch)"')
        self.assertEqual([m for m in re.findall(r'<link\b[^>]*>', self.html) if 'rel="icon"' not in m], [])
        self.assertIn('href="data:image/svg+xml', re.findall(r'<link\b[^>]*>', self.html)[0])
        self.assertNotIn('@import', self.css)
        self.assertNotRegex(self.css, r'url\(\s*[\'"]?(https?:)?//')
        for banned in ('importScripts', 'import(', '<iframe', '<img', 'XMLHttpRequest', 'WebSocket', 'sendBeacon'):
            self.assertNotIn(banned, self.html)
        # The page's one fetch goes to the data URL or the entries file it names.
        self.assertEqual(len(re.findall(r'\bfetch\(', self.script)), 1)

    def test_page_works_without_the_library(self):
        self.assertIn("let chartsState = typeof Chart === 'function' ? 'ready' : 'loading';", self.script)
        self.assertIn("'Charts could not be loaded; the table below has the same numbers.'", self.script)
        self.assertIn('const CHART_WAIT_MS = 10000;', self.script)
        self.assertIn("setTimeout(() => { if (chartsState === 'loading') setChartsState('failed'); }, CHART_WAIT_MS)", self.script)
        # Load and error of the tag are heard in the capture phase (they do not bubble).
        self.assertRegex(self.script, r"addEventListener\('load', e => \{\s*if \(e\.target && e\.target\.id === 'chartjs'\)")
        self.assertRegex(self.script, r"addEventListener\('error', e => \{\s*if \(e\.target && e\.target\.id === 'chartjs'\) setChartsState\('failed'\)")
        # A late script draws the charts and the note goes away; a failed one opens the tables, once.
        set_state = function_body(self.script, 'function setChartsState(next)')
        self.assertIn("if (next === 'failed') openChartTables();", set_state)
        self.assertIn('drawCharts();', set_state)
        self.assertIn("slot.querySelector('.chart-fallback').hidden = chartsState !== 'failed'", function_body(self.script, 'function updateSlot(slot)'))
        table = function_body(self.script, 'function tableView(days, key, today)')
        self.assertIn("chartsState === 'failed' && !tableDefaulted.has('table-' + key)", table)
        self.assertIn('tableDefaulted.add(d.dataset.key)', function_body(self.script, 'function openChartTables()'))
        # The data render never waits for the library or needs it.
        self.assertNotIn('await', function_body(self.script, 'function render()'))
        self.assertIn("document.getElementById('app').setAttribute('aria-busy', 'false')", function_body(self.script, 'function render()'))

    def test_charts_are_drawn_after_the_commit_on_attached_slots_with_a_width(self):
        render = function_body(self.script, 'function render()')
        commit = render.index("getElementById('repo').textContent")
        self.assertNotIn('updateSlot', render[:commit])
        self.assertIn('querySelectorAll(\'.chart-slot\').forEach(updateSlot)', render[commit:])
        mount = function_body(self.script, 'function mountChart(slot)')
        self.assertIn('slot.isConnected && slot.clientWidth > 0', mount)
        self.assertEqual(self.script.count('new Chart('), 1)
        # The model is built with the section, so bad data fails the render before the commit.
        self.assertIn('el._model = chartModel(key, days, today);', function_body(self.script, 'function chartSlot(key, days, today)'))
        self.assertIn("document.addEventListener('toggle'", self.script)

    def test_refresh_updates_the_same_chart_in_place(self):
        mount = function_body(self.script, 'function mountChart(slot)')
        self.assertIn('slot.append(entry.box)', mount)
        self.assertIn('syncChart(entry)', mount)
        sync = function_body(self.script, 'function syncChart(entry)')
        self.assertIn("chart.update('none')", sync)
        self.assertNotIn('destroy', sync)
        self.assertEqual(self.script.count('.destroy()'), 1)
        self.assertIn('.destroy()', function_body(self.script, 'function dropOrphanCharts()'))
        self.assertNotIn('Chart.getChart', self.script)

    def test_animation_is_off(self):
        self.assertIn('animation: false', function_body(self.script, 'function chartOptions(entry, bars, padding, format)'))
        self.assertEqual(len(re.findall(r'\banimation\s*:', self.script)), 1)
        self.assertNotIn('transitions', self.script)
        self.assertNotIn("update('active')", self.script)
        self.assertNotIn('.update()', self.script)

    def test_colours_font_and_theme_come_from_the_page(self):
        theme = function_body(self.script, 'function chartTheme()')
        for token in ('--series-1', '--series-2', '--grid', '--baseline', '--ink', '--ink-2', '--surface', '--sans', '--fs-1'):
            self.assertIn("'" + token + "'", theme)
        self.assertIn('getComputedStyle(document.documentElement)', theme)
        # No colour or font size literals in the chart code.
        charts = self.script[self.script.index('function chartTheme()'):self.script.index('function dropOrphanCharts()')]
        charts = charts.replace(function_body_text(charts, 'function withAlpha(color, alpha)'), '')
        self.assertNotRegex(charts, r"#[0-9a-fA-F]{3,6}\b")
        self.assertNotRegex(charts, r"\b(?:rgb|hsl)a?\(")
        self.assertNotRegex(charts, r"(?:size|fontSize)\s*:\s*\d")
        # Text uses the text inks, never a series colour.
        for use in ('color: () => entry.theme.ink2', 'ctx.fillStyle = entry.theme.ink;'):
            self.assertIn(use, charts)
        self.assertNotRegex(charts, r"fillStyle = entry\.theme\.s[12]")
        # Theme button and the OS setting both redraw the colours without a reload.
        self.assertIn('refreshChartTheme();', function_body(self.script, 'function applyTheme(t)'))
        self.assertIn("matchMedia('(prefers-color-scheme: dark)').addEventListener('change', refreshChartTheme)", self.script)

    def test_chart_content_and_look(self):
        pub = function_body(self.script, 'function publishedConfig(entry)')
        for text in ("type: 'bar'", "label: 'Built'", "label: 'Linked'", 'maxBarThickness: 24', 'topLeft: 4, topRight: 4',
                     '{ bottom: 2 }', 'entry.theme.surface', "stack: 'published'", 'withAlpha(color, 0.3)'):
            self.assertIn(text, pub)
        run = function_body(self.script, 'function runtimeConfig(entry)')
        for text in ("type: 'line'", 'spanGaps: false', 'tension: 0', 'borderWidth: 2', 'fmtDur(m.series[0][m.last], true)'):
            self.assertIn(text, run)
        opts = function_body(self.script, 'function chartOptions(entry, bars, padding, format)')
        for text in ("mode: 'index'", 'intersect: false', 'maintainAspectRatio: false', 'legend: { display: false }', 'enabled: false'):
            self.assertIn(text, opts)
        self.assertIn("return index % every === (n - 1) % every ? this.getLabelForValue(value) : '';", self.script)
        self.assertIn('fmtAxisMinutes(value / 60)', run)
        self.assertIn('fmtNum', pub)
        # A segment shorter than its gap must not reach arcTo with a negative radius (it throws).
        self.assertIn('if (bottom <= p.y) return;', pub)
        tip = function_body(self.script, 'function presentTip(entry, i)')
        for text in ("'Built', fmtNum(d.built)", "'Linked', fmtNum(d.relinked)", "'Total', fmtNum(d.built + d.relinked)",
                     "'Median run', fmtDur(d.run_p50_s)", "'Runs completed', fmtNum(d.runs)", "' (today so far)'"):
            self.assertIn(text, tip)
        self.assertRegex(self.css, r'\.chart-box \{ position: relative; height: 220px; \}')

    def test_chart_model_labels_and_scales(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        s = self.script
        code = '\n'.join([
            "const NONE = 'n/a'; const nf = new Intl.NumberFormat('en-US');",
            s[s.index('const fmtNum ='):s.index('\n', s.index('const fmtNum ='))],
            function_body_text(s, 'function fmtDur(sec, short)'),
            function_body_text(s, 'function dayLabel(date)'),
            function_body_text(s, 'function niceScale(max, steps)'),
            s[s.index('const COUNT_STEPS'):s.index('\n', s.index('const COUNT_STEPS'))],
            s[s.index('const MINUTE_STEPS'):s.index('\n', s.index('const MINUTE_STEPS'))],
            function_body_text(s, 'function chartModel(key, days, today)'),
        ])
        prog = code + """
        const day = (date, built, relinked, runs, p50) => ({ date, built, relinked, runs, run_p50_s: p50 });
        const days = [day('2025-03-01', 10, 2, 3, 600), day('2025-03-02', 40, 31, 5, null), day('2025-03-03', 0, 0, 0, null), day('2025-03-04', 3, 1, 2, 3900)];
        const empty = [day('2025-03-01', 0, 0, 0, null)];
        const p = chartModel('published', days, '2025-03-04'), r = chartModel('runtime', days, '2025-03-04');
        const pe = chartModel('published', empty, '2025-03-01'), re = chartModel('runtime', empty, '2025-03-01');
        console.log(JSON.stringify({ p: [p.label, p.step, p.top, p.series], r: [r.label, r.step, r.top, r.last, r.series[0]],
          pe: pe.label, re: re.label, none: chartModel('published', [], '2025-03-01').top }));
        """
        res = subprocess.run([node, '-e', prog], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        got = __import__('json').loads(res.stdout)
        self.assertEqual(got['p'][0], 'Images published per day, last 30 days: 53 built and 34 linked in total, most on Mar 2 (71)')
        self.assertEqual(got['p'][1:3], [20, 80])
        self.assertEqual(got['p'][3], [[10, 40, 0, 3], [2, 31, 0, 1]])
        self.assertEqual(got['r'][0], 'Median run time per day, last 30 days: latest 1h 05m, range 10m to 1h 05m')
        self.assertEqual(got['r'][1:4], [1200, 4800, 3])
        self.assertEqual(got['r'][4], [600, None, None, 3900])
        self.assertEqual(got['pe'], 'Images published per day, last 30 days: none published')
        self.assertEqual(got['re'], 'Median run time per day, last 30 days: no completed runs')
        self.assertEqual(got['none'], 2)


class DashboardBehaviourTest(unittest.TestCase):
    """Functions taken from the page and run in node: the lookup, the entries.json checks, the hash
    decoding, the entries URL rule, the hold of new data and the ids of the failing rows."""

    @classmethod
    def setUpClass(cls):
        cls.script = script_of(read_page())

    def run_node(self, body):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        s = self.script

        def line(start):
            return s[s.index(start):s.index('\n', s.index(start))]

        parts = [
            function_body_text(s, 'function shortImage(img)'),
            function_body_text(s, 'function slug(img)'),
            function_body_text(s, 'function haystack(...names)'),
            line('const DOCKER_HUB_HOST ='),
            function_body_text(s, 'function normQuery(text)'),
            function_body_text(s, 'function rowQuery(q)'),
            function_body_text(s, 'function findMatches(q, entries)'),
            function_body_text(s, 'function validEntries(data)'),
            function_body_text(s, 'function resolveEntriesUrl(raw, dataUrl)'),
            function_body_text(s, 'function decodeHash(raw)'),
            line('const HOLD_MAX_MS ='),
            function_body_text(s, 'function holdReason(isPaused, busy, heldMs)'),
            line('const ts ='),
            function_body_text(s, 'function isNewFailure(f)'),
            function_body_text(s, 'function failingGroups(rows)'),
            function_body_text(s, 'function failingIds(rows)'),
        ]
        res = subprocess.run([node, '-e', '\n'.join(parts) + '\n' + body], stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        return __import__('json').loads(res.stdout)

    ENTRIES = """
        const hub = 'registry.hub.docker.com/library/debian:latest';
        const entries = [
          { e: 'debian:latest', n: 1, w: false, t: [{ i: hub, p: '/cvmfs/singularity.opensciencegrid.org/library/debian:latest', o: 'unchanged' }] },
          { e: 'quay.io/org/tool:1.*', n: 2, w: true, t: [{ i: 'quay.io/org/tool:1.0', p: '/cvmfs/singularity.opensciencegrid.org/org/tool:1.0' }] },
          { e: 'ghcr.io/library/debian:latest', n: 3, w: false, t: [{ i: 'ghcr.io/library/debian:latest', p: '/cvmfs/singularity.opensciencegrid.org/library/debian:latest' }] },
        ];
        const find = text => findMatches(normQuery(text), entries).map(m => m.item ? m.item.i : m.entry.e);
    """

    def test_lookup_accepts_the_docker_hub_spellings(self):
        spellings = ['debian:latest', 'debian', 'library/debian:latest', 'docker.io/library/debian:latest',
                     'docker.io/debian', 'index.docker.io/library/debian', 'registry-1.docker.io/library/debian:latest',
                     'https://hub.docker.com/_/debian', 'registry.hub.docker.com/library/debian:latest',
                     'docker://docker.io/debian:latest', '  Docker.IO/Library/Debian  ', 'https://hub.docker.com/_/debian/tags']
        got = self.run_node(self.ENTRIES + 'console.log(JSON.stringify(Object.fromEntries(%s.map(t => [t, find(t)]))));'
                            % __import__('json').dumps(spellings))
        for text in spellings:
            self.assertIn('registry.hub.docker.com/library/debian:latest', got[text], text)

    def test_lookup_keeps_other_registries_apart(self):
        got = self.run_node(self.ENTRIES + """console.log(JSON.stringify({
          quay: find('quay.io/library/debian'), ghcr: find('ghcr.io/library/debian:latest'), none: find('no-such-image-zz'),
          norm: [normQuery('quay.io/x/y'), normQuery('docker.io/x/y'), normQuery('registry.hub.docker.com/x/y'), normQuery('')] }));""")
        self.assertEqual(got['quay'], [])
        self.assertEqual(got['ghcr'], ['ghcr.io/library/debian:latest'])
        self.assertEqual(got['none'], [])
        self.assertEqual(got['norm'], ['quay.io/x/y', 'x/y', 'x/y', ''])

    def test_lookup_accepts_a_cvmfs_path(self):
        got = self.run_node(self.ENTRIES + """console.log(JSON.stringify({
          a: find('/cvmfs/singularity.opensciencegrid.org/library/debian:latest'),
          b: find('/cvmfs/singularity.opensciencegrid.org/library/debian:latest/'),
          c: find('/cvmfs/singularity.opensciencegrid.org/org/tool:1.0'),
          d: find('/cvmfs/singularity.opensciencegrid.org/nothing'),
          row: rowQuery(normQuery('/cvmfs/singularity.opensciencegrid.org/library/debian:latest/')) }));""")
        self.assertEqual(got['a'], ['registry.hub.docker.com/library/debian:latest', 'ghcr.io/library/debian:latest'])
        self.assertEqual(got['b'], got['a'])
        self.assertEqual(got['c'], ['quay.io/org/tool:1.0'])
        self.assertEqual(got['d'], [])
        self.assertEqual(got['row'], 'library/debian:latest')

    def test_post_commit_steps_are_isolated_and_other_small_fixes(self):
        render = function_body(self.script, 'function render()')
        tail = render[render.index('const after = ['):]
        for step in ('restoreFocus', 'renderHelpLinks', 'applyFilter', 'renderSearch', 'handleHash'):
            self.assertIn(step, tail)
        self.assertIn('try { step(); } catch (e) { console.error(', tail)
        self.assertIn("pointerover', e => { overChart = !!(e.target.closest && e.target.closest('.chart-box'))", self.script)
        self.assertNotIn("closest('.chart')", self.script)
        self.assertIn("'data-key': key ? 'copy-' + key : null", function_body(self.script, 'function copyButton(path, name, key)'))
        self.assertNotIn("'aria-label': 'Marks used below'", self.script)
        self.assertIn('data.schema !== 1', function_body(self.script, 'function validEntries(data)'))
        load = function_body(self.script, 'async function loadEntries()')
        self.assertIn('.catch(e => console.error(e))', load)
        self.assertIn("'Image list as of '", self.script)

    def test_wildcard_entry_matches_by_its_text(self):
        got = self.run_node("""const entries = [{ e: 'org/tool:2.*', n: 1, w: true, t: [] }];
          console.log(JSON.stringify(findMatches(normQuery('org/tool:2'), entries).map(m => [m.entry.e, m.item])));""")
        self.assertEqual(got, [['org/tool:2.*', None]])

    def test_entries_json_validation(self):
        got = self.run_node("""
          const good = { i: 'a/b:1', p: '/cvmfs/r/a/b:1', o: 'built' };
          const doc = { schema: 1, entries: [null, 5, { e: 'x' }, { e: 'x', t: 'no' }, { e: 7, t: [] },
            { e: 'a/b:1', n: 1, w: false, t: [good, null, { p: 'no name' }, { i: 3 }] }] };
          const v = validEntries(doc);
          console.log(JSON.stringify({
            ok: v && v.entries.map(e => [e.e, e.t.length]),
            schema2: validEntries({ schema: 2, entries: [] }), noSchema: validEntries({ entries: [] }),
            str: validEntries({ schema: '1', entries: [] }), noList: validEntries({ schema: 1, entries: {} }),
            nul: validEntries(null), arr: validEntries([]),
            fields: v.entries[0].t[0] }));""")
        self.assertEqual(got['ok'], [['a/b:1', 1]])
        for bad in ('schema2', 'noSchema', 'str', 'noList', 'nul', 'arr'):
            self.assertIsNone(got[bad], bad)
        self.assertEqual(got['fields']['i'], 'a/b:1')
        self.assertEqual(got['fields']['o'], 'built')

    def test_hash_decoding_never_throws(self):
        got = self.run_node("""console.log(JSON.stringify([decodeHash('%'), decodeHash('fail-%E0%A4%A'), decodeHash('fail-a%2Fb'), decodeHash('')]));""")
        self.assertEqual(got, ['%', 'fail-%E0%A4%A', 'fail-a/b', ''])

    def test_entries_url_must_be_next_to_the_status_data(self):
        got = self.run_node("""
          const data = new URL('https://bucket.example.org/dir/status.json');
          const t = raw => { const u = resolveEntriesUrl(raw, data); return u && u.href; };
          console.log(JSON.stringify({
            rel: t('entries.json'), abs: t('https://bucket.example.org/dir/entries.json'), below: t('sub/entries.json'),
            otherOrigin: t('https://evil.example.com/dir/entries.json'), http: t('http://bucket.example.org/dir/entries.json'),
            up: t('../entries.json'), otherDir: t('/other/entries.json'), root: t('/entries.json'),
            data: t('data:application/json,{}'), blob: t('blob:https://bucket.example.org/x'), file: t('file:///dir/entries.json'),
            num: t(5), none: t(undefined),
            fileData: resolveEntriesUrl('data:application/json,{}', new URL('file:///tmp/status.json')) }));""")
        self.assertEqual(got['rel'], 'https://bucket.example.org/dir/entries.json')
        self.assertEqual(got['abs'], got['rel'])
        self.assertEqual(got['below'], 'https://bucket.example.org/dir/sub/entries.json')
        for bad in ('otherOrigin', 'http', 'up', 'otherDir', 'root', 'data', 'blob', 'file', 'num', 'none', 'fileData'):
            self.assertIsNone(got[bad], bad)

    def test_busy_reader_holds_data_for_a_minute_at_most(self):
        got = self.run_node("""console.log(JSON.stringify({
          idle: holdReason(false, false, 0), busy: holdReason(false, true, 1000), busyLong: holdReason(false, true, HOLD_MAX_MS),
          paused: holdReason(true, false, 0), pausedLong: holdReason(true, true, 10 * HOLD_MAX_MS), max: HOLD_MAX_MS }));""")
        self.assertEqual(got['idle'], None)
        self.assertEqual(got['busy'], 'busy')
        self.assertEqual(got['busyLong'], None)
        self.assertEqual(got['paused'], 'paused')
        self.assertEqual(got['pausedLong'], 'paused')
        self.assertEqual(got['max'], 60000)

    def test_failing_ids_follow_the_row_order_and_suffix_collisions(self):
        got = self.run_node("""
          let snap = { sync: { run_started_at: '2025-01-02T00:00:00Z' } };
          const f = (image, since, ok, runs) => ({ image, failing_since: since, last_success_at: ok, consecutive_failures: runs });
          const rows = [f('a.io/x/y:1', '2025-01-01T00:00:00Z', '2024-12-01T00:00:00Z', 5),
                        f('b.io/x/y:1', '2025-01-02T01:00:00Z', null, 1),
                        f('c.io/x-y:1', '2024-12-30T00:00:00Z', '2024-12-01T00:00:00Z', 3)];
          console.log(JSON.stringify([...failingIds(rows)]));""")
        ids = dict(got)
        self.assertEqual(ids['b.io/x/y:1'], 'fail-b-io-x-y-1')
        self.assertEqual(ids['a.io/x/y:1'], 'fail-a-io-x-y-1')
        self.assertEqual(len(set(ids.values())), 3)

    def test_failing_ids_get_a_suffix_when_slugs_collide(self):
        got = self.run_node("""
          let snap = { sync: { run_started_at: '2025-01-02T00:00:00Z' } };
          const rows = [{ image: 'registry.hub.docker.com/library/foo:1', failing_since: '2025-01-01T00:00:00Z', last_success_at: 'z', consecutive_failures: 5 },
                        { image: 'registry.hub.docker.com/library/foo-1', failing_since: '2024-01-01T00:00:00Z', last_success_at: 'z', consecutive_failures: 5 }];
          console.log(JSON.stringify([...failingIds(rows)]));""")
        self.assertEqual(dict(got), {'registry.hub.docker.com/library/foo:1': 'fail-foo-1',
                                     'registry.hub.docker.com/library/foo-1': 'fail-foo-1-2'})


if __name__ == '__main__':
    unittest.main()


class DashboardPublishStagesTest(unittest.TestCase):
    """The publish stages, the skipped phases and the item progress (functions run in node)."""

    @classmethod
    def setUpClass(cls):
        cls.html = read_page()
        cls.script = script_of(cls.html)

    def run_node(self, body):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        s = self.script

        def block(start):
            # A top-level const, possibly spanning lines: up to the first line that ends with ';'.
            begin = s.index(start)
            return s[begin:s.index(';\n', begin) + 1]

        parts = [
            "const NONE = '-'; const nf = new Intl.NumberFormat('en-US');",
            block('const fmtNum ='),
            block('const PHASES ='),
            block('const PUBLISH_STAGE_LABEL ='),
            block('const PUBLISH_BAR_MIN_ITEMS ='),
            function_body_text(s, 'function phaseStates(phase, ran, path)'),
            function_body_text(s, 'function stageLabel(name)'),
            function_body_text(s, 'function publishItems(pub)'),
        ]
        res = subprocess.run([node, '-e', '\n'.join(parts) + '\n' + body], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        return __import__('json').loads(res.stdout)

    def test_phase_states(self):
        out = self.run_node("""console.log(JSON.stringify({
          old: phaseStates('publish'),
          oldManifest: phaseStates('manifest'),
          relink: phaseStates('publish', ['manifest', 'publish'], 'relink'),
          relinkBetween: phaseStates(null, ['manifest'], 'relink'),
          build: phaseStates('publish', ['manifest', 'build', 'move', 'publish'], 'build'),
          buildNoMove: phaseStates('publish', ['manifest', 'build', 'publish'], 'build'),
          building: phaseStates('build', ['manifest', 'build'], 'build'),
          unchanged: phaseStates(null, ['manifest'], 'unchanged'),
          unknown: phaseStates('manifest', ['manifest']),
        }));""")
        # Without phases_ran (an older exporter): everything before the current phase is done.
        self.assertEqual(out['old'], ['done', 'done', 'done', 'now'])
        self.assertEqual(out['oldManifest'], ['now', '', '', ''])
        self.assertEqual(out['relink'], ['done', 'skipped', 'skipped', 'now'])
        self.assertEqual(out['relinkBetween'], ['done', 'skipped', 'skipped', ''])
        self.assertEqual(out['build'], ['done', 'done', 'done', 'now'])
        self.assertEqual(out['buildNoMove'], ['done', 'done', 'skipped', 'now'])
        self.assertEqual(out['building'], ['done', 'now', '', ''])
        self.assertEqual(out['unchanged'], ['done', 'skipped', 'skipped', 'skipped'])
        self.assertEqual(out['unknown'], ['now', '', '', ''])

    def test_item_progress(self):
        out = self.run_node("""console.log(JSON.stringify({
          build: publishItems({ stage: 'processing', items_done: 12300, items_total: 48217 }),
          over: publishItems({ stage: 'processing', items_done: 50000, items_total: 48217 }),
          noTotal: publishItems({ stage: 'processing', items_done: 4600 }),
          relink: publishItems({ stage: 'processing', items_done: 0, items_total: 7 }),
          small: publishItems({ stage: 'processing', items_done: 100, items_total: 300 }),
          later: publishItems({ stage: 'committing', items_done: 48200, items_total: 48217 }),
          old: publishItems({ stage: 'processing' }),
          labels: [stageLabel('gc'), stageLabel('removing_tags'), stageLabel('some_new_stage')],
        }));""")
        self.assertEqual(out['build']['text'], 'about 12,300 of 48,217 items processed')
        self.assertAlmostEqual(out['build']['frac'], 12300 / 48217)
        self.assertEqual(out['over']['text'], 'about 48,217 of 48,217 items processed')
        self.assertEqual(out['over']['frac'], 1)
        self.assertEqual(out['noTotal'], {'frac': None, 'text': 'about 4,600 items processed so far'})
        self.assertIsNone(out['relink'])            # a relink has no bar and nothing to count
        self.assertEqual(out['small'], {'frac': None, 'text': 'about 100 items processed so far'})
        self.assertIsNone(out['later'])
        self.assertIsNone(out['old'])
        self.assertEqual(out['labels'], ['Garbage collection', 'Removing old auto tags', 'some new stage'])

    def test_stage_labels_match_the_recorder(self):
        import sys
        sys.path.insert(0, ROOT)
        import sync_status
        page = self.run_node('console.log(JSON.stringify(Object.entries(PUBLISH_STAGE_LABEL)));')
        self.assertEqual([tuple(p) for p in page], list(sync_status.PUBLISH_STAGES))

    def test_publish_block_is_quiet_and_optional(self):
        body = function_body(self.script, 'function publishBlock(pub, cur)')
        # Nothing in it is announced: no live region, the ticking times are plain live text.
        self.assertNotIn('aria-live', body)
        self.assertNotIn("role: 'status'", body)
        self.assertIn('if (!pub || !pub.stage) return null;', body)
        # Silence is information, not an alarm: no warning or critical colour.
        self.assertNotIn('warning', body)
        self.assertNotIn('critical', body)
        self.assertIn('PUBLISH_QUIET_S', body)
        current = function_body(self.script, 'function currentCard(sync, cur)')
        self.assertIn('publishBlock(cur.publish, cur)', current)
        self.assertIn('phaseSteps(cur.phase, cur.phases_ran, cur.path)', current)
        self.assertIn('(cur && publishBlock(cur.publish, cur))', current)   # the cleanup publish
        # The skipped look has screen reader text, like "done".
        steps = function_body(self.script, 'function phaseSteps(phase, ran, path)')
        self.assertIn("', ' + states[i]", steps)
        # The order is visible (numbered steps) and spoken ("step 2 of 4").
        self.assertIn("text: String(i + 1)", steps)
        self.assertIn("', step ' + (i + 1) + ' of ' + PHASES.length", steps)
        self.assertIn("'aria-label': 'Phases for this image, in order'", steps)
        self.assertIn('.step.skipped', self.html)
        # The History card only appears when the exporter sends the statistics.
        self.assertIn("if (!data) return null;", function_body(self.script, 'function publishTimeCard()'))


class DashboardGarbageCollectionTest(unittest.TestCase):
    """Automatic garbage collection on the page: the helpers (run in node) and the wiring."""

    @classmethod
    def setUpClass(cls):
        cls.html = read_page()
        cls.script = script_of(cls.html)

    def run_node(self, body):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        s = self.script

        def block(start):
            begin = s.index(start)
            return s[begin:s.index(';\n', begin) + 1]

        parts = [
            block('const GC_PHASES ='),
            block('const GC_PHASE_TEXT ='),
            block('const ts ='),
            function_body_text(s, 'function fmtDur(sec, short)'),
            function_body_text(s, 'function isGcStage(name)'),
            function_body_text(s, 'function isoOf(sec)'),
            function_body_text(s, 'function gcStart(pub)'),
            function_body_text(s, 'function gcStep(pub)'),
            function_body_text(s, 'function gcEvery(gc)'),
            function_body_text(s, 'function gcLastFinished(gc)'),
            function_body_text(s, 'function gcWhyText(gc)'),
            function_body_text(s, 'function gcStuckText(cur, gc)'),
        ]
        res = subprocess.run([node, '-e', '\n'.join(parts) + '\n' + body], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        return __import__('json').loads(res.stdout)

    def test_helpers(self):
        out = self.run_node("""console.log(JSON.stringify({
          stages: ['gc', 'gc_marking', 'gc_sweeping', 'gc_some_new', 'signing', 'garbage', null].map(isGcStage),
          given: gcStart({ stage: 'gc_marking', gc_started_at: '2026-12-13T21:57:59Z', stage_started_at: '2026-12-13T21:58:01Z' }),
          derived: gcStart({ stage: 'gc_sweeping', stage_started_at: '2026-12-14T01:00:00Z',
            stages: [{ name: 'signing', seconds: 0.2 }, { name: 'gc', seconds: 2 }, { name: 'gc_marking', seconds: 3600 }] }),
          oldOnly: gcStart({ stage: 'gc', stage_started_at: '2026-12-13T21:57:59Z', stages: [{ name: 'signing', seconds: 0.2 }] }),
          none: gcStart({ stage: 'gc' }),
          marking: gcStep({ stage: 'gc_marking', stages: [] }),
          sweeping: gcStep({ stage: 'gc_sweeping', stages: [{ name: 'gc_marking' }] }),
          pruned: gcStep({ stage: 'gc_sweeping', stages: [{ name: 'gc_marking' }, { name: 'gc_pruning' }] }),
          start: gcStep({ stage: 'gc' }),
          every: [gcEvery({ lapse: '1 day ago' }), gcEvery({ lapse: '12 hours ago' }), gcEvery({})],
          lastRepo: gcLastFinished({ last_finished_at: 'a', last_completed_at: 'b' }),
          lastSync: gcLastFinished({ last_completed_at: 'b' }),
          why: gcWhyText({ lapse: '12 hours ago' }),
          stuckHist: gcStuckText({ stuck_threshold_s: 25200, stuck_basis: 'gc' }, { last_duration_s: 12600 }),
          stuckNone: gcStuckText({ stuck_threshold_s: 43200, stuck_basis: 'gc' }, {}),
          stuckOld: gcStuckText({ stuck_threshold_s: 7200 }, {}),
          iso: isoOf(1797077599),
        }));""")
        self.assertEqual(out['stages'], [True, True, True, True, False, False, False])
        self.assertEqual(out['given'], 1797199079)
        self.assertEqual(out['derived'], 1797210000 - 3602)
        self.assertEqual(out['oldOnly'], 1797199079)
        self.assertIsNone(out['none'])
        self.assertEqual(out['marking'], {'n': 1, 'of': 3})
        self.assertEqual(out['sweeping'], {'n': 2, 'of': 3})
        self.assertEqual(out['pruned'], {'n': 3, 'of': 4})
        self.assertIsNone(out['start'])
        self.assertEqual(out['every'], ['1 day', '12 hours', '1 day'])
        self.assertEqual((out['lastRepo'], out['lastSync']), ('a', 'b'))
        self.assertIn('not caused by this image', out['why'])
        self.assertIn('older than 12 hours', out['why'])
        self.assertIn('Restarting the sync throws away its progress', out['why'])
        self.assertIn('7h', out['stuckHist'])
        self.assertIn('twice the last full collection, at least 2 hours', out['stuckHist'])
        self.assertIn('with no full collection on record', out['stuckNone'])
        self.assertIn('3× the last build', out['stuckOld'])          # an export from before this change
        self.assertIn('Do not restart the sync', out['stuckNone'])
        self.assertEqual(out['iso'], '2026-12-12T12:13:19Z')

    def test_labels_and_phases_match_the_recorder(self):
        import sys
        sys.path.insert(0, ROOT)
        import sync_status
        out = self.run_node('console.log(JSON.stringify(GC_PHASES));')
        self.assertEqual(['gc'] + out, list(sync_status.GC_STAGES))

    def test_wiring(self):
        s = self.script
        self.assertIn('if (isGcStage(pub.stage)) return gcBlock(pub, cur);',
                      function_body(s, 'function publishBlock(pub, cur)'))
        block = function_body(s, 'function gcBlock(pub, cur)')
        self.assertIn("'Garbage collection: ' + phase", block)
        self.assertIn("' in this phase'", block)
        self.assertIn("' in garbage collection'", block)
        self.assertIn('gcWhyText(gc)', block)
        self.assertNotIn('aria-live', block)
        # The attention item has its own GC text and the checks that work on the node.
        items = function_body(s, 'function attentionItems()')
        self.assertIn('gcStuckItem(cur)', items)
        item = function_body(s, 'function gcStuckItem(cur)')
        for text in ("pgrep -af 'swissknife.* gc'", '/proc/<pid>/io', "journalctl -u cvmfs-singularity-sync | grep -- '-->'"):
            self.assertIn(text, item)
        # The run and idle cards carry the one-line summary; the estimate knows about GC.
        self.assertIn('gcLine(true)', function_body(s, 'function runCard(sync, cur)'))
        self.assertIn('gcLine(false)', function_body(s, 'function idleCard(sync)'))
        self.assertIn("kind: 'gc'", function_body(s, 'function etaState(sync, cur)'))
        self.assertIn('if (!gc) return null;', function_body(s, 'function gcLine(running)'))
        self.assertIn('<dt>Garbage collection</dt>', self.html)


class DashboardProgressTest(unittest.TestCase):
    """The recent rate, the I/O line, the moving stripe and the slow state (helpers run in node)."""

    @classmethod
    def setUpClass(cls):
        cls.html = read_page()
        cls.script = script_of(cls.html)
        cls.css = css_of(cls.html)

    def run_node(self, body):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        s = self.script

        def block(start):
            begin = s.index(start)
            return s[begin:s.index(';\n', begin) + 1]

        parts = [
            "const NONE = '-'; const nf = new Intl.NumberFormat('en-US');",
            "let CLOCK = 1797210000, STALE = false;",
            "function now() { return CLOCK; } function isStale() { return STALE; }",
            block('const fmtNum ='),
            block('const ts ='),
            block('const MOVING_RECENT_S ='),
            block('const STUCK_QUIET_S ='),
            function_body_text(s, 'function fmtDur(sec, short)'),
            function_body_text(s, 'function fmtBytes(n)'),
            function_body_text(s, 'function movedRecently(iso)'),
            function_body_text(s, 'function windowText(sec)'),
            function_body_text(s, 'function rateText(recent)'),
            function_body_text(s, 'function ioText(recent)'),
            function_body_text(s, 'function slowDetail(cur)'),
        ]
        res = subprocess.run([node, '-e', '\n'.join(parts) + '\n' + body], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        return __import__('json').loads(res.stdout)

    def test_texts(self):
        out = self.run_node("""console.log(JSON.stringify({
          hour: rateText({ items: 4300, window_s: 3600, items_per_min: 71.7 }),
          short: rateText({ items: 2300, window_s: 23 * 60 + 10, items_per_min: 99.2 }),
          slowRate: rateText({ items: 0, window_s: 900, items_per_min: 0 }),
          noRate: rateText({ items: 100, window_s: 60 }),
          old: [rateText(undefined), rateText({}), ioText(undefined), ioText({ items: 3 })],
          io: ioText({ io_bytes: 1.2e9, io_window_s: 600 }),
          ioNothing: ioText({ io_bytes: 0, io_window_s: 610 }),
        }));""")
        self.assertEqual(out['hour'], 'Processed 4,300 items in the last hour (about 72 a minute)')
        self.assertEqual(out['short'], 'Processed 2,300 items in the last 23 min (about 99 a minute)')
        self.assertEqual(out['slowRate'], 'Processed 0 items in the last 15 min (less than 1 a minute)')
        self.assertEqual(out['noRate'], 'Processed 100 items in the last 1 min')
        self.assertEqual(out['old'], [None, None, None, None])
        self.assertEqual(out['io'], 'cvmfs_server read and wrote 1.2\u00a0GB in the last 10 min')
        self.assertEqual(out['ioNothing'], 'cvmfs_server read and wrote nothing in the last 10 min')

    def test_moved_recently(self):
        out = self.run_node("""console.log(JSON.stringify({
          fresh: movedRecently(isoAgo(60)), old: movedRecently(isoAgo(600)), none: movedRecently(undefined),
          stale: (STALE = true, movedRecently(isoAgo(60))),
        }));
        function isoAgo(sec) { return new Date((CLOCK - sec) * 1000).toISOString(); }""")
        self.assertEqual(out, {'fresh': True, 'old': False, 'none': False, 'stale': False})

    def test_slow_detail(self):
        out = self.run_node("""console.log(JSON.stringify([
          slowDetail({ slow: { reason: 'items' }, publish: { recent: { items: 4300, window_s: 3600 } } }),
          slowDetail({ slow: { reason: 'io' }, publish: { recent: { io_bytes: 2.1e9, io_window_s: 600 } } }),
          slowDetail({ slow: { reason: 'output', last_movement_at: new Date((CLOCK - 300) * 1000).toISOString() }, publish: {} }),
        ]));""")
        self.assertEqual(out[0], '4,300 items in the last hour.')
        self.assertEqual(out[1], 'cvmfs_server read and wrote 2.1\u00a0GB in the last 10 min.')
        self.assertEqual(out[2], 'the last sign of progress was 5m ago.')

    def test_wiring(self):
        s = self.script
        block = function_body(s, 'function publishBlock(pub, cur)')
        self.assertIn('meterFill(items.frac, pub.recent && pub.recent.items_changed_at)', block)
        self.assertIn("pub.stage === 'processing' ? rateLine(pub.recent) : null", block)
        self.assertIn("pub.stage !== 'processing' ? ioLine(pub.recent) : null", block)
        self.assertIn('ioLine(pub.recent)', function_body(s, 'function gcBlock(pub, cur)'))
        # The stripe is an attribute the clock maintains, not a rebuild, and nothing is announced.
        self.assertIn("'data-moving'", s[s.index('const TICKED_ATTRS'):s.index('\n', s.index('const TICKED_ATTRS'))])
        for name in ('function meterFill(frac, changedAt)', 'function ioLine(recent)', 'function rateLine(recent)'):
            self.assertNotIn('aria-live', function_body(s, name))
        # Slow is running, not the orange "possibly stuck", and its note is information.
        signal = function_body(s, 'function currentSignal()')
        self.assertIn("label: 'Running · slower than usual'", signal)
        self.assertLess(signal.index('sync.possibly_stuck'), signal.index('sync.slow'))
        self.assertIn("alertItem('info'", function_body(s, 'function slowItem(cur)'))
        self.assertIn('Taking longer than usual but still moving: ', function_body(s, 'function slowItem(cur)'))
        items = function_body(s, 'function attentionItems()')
        self.assertIn('slowItem(cur)', items)
        self.assertIn('quietNote(cur)', items)
        self.assertIn('quietNote(cur)', function_body(s, 'function gcStuckItem(cur)'))
        # Older data: nothing new appears without the fields.
        self.assertIn('if (t === null || !(cur.quiet_s >= 0)) return null;', function_body(s, 'function quietNote(cur)'))

    def test_motion_css(self):
        self.assertIn('.meter > div[data-moving="1"]', self.css)
        self.assertIn('animation: moving-stripe', self.css)
        reduced = self.css[self.css.index('@media (prefers-reduced-motion: reduce) {\n    .meter'):]
        self.assertIn('animation: none; background-image: none;', reduced[:300])


class DashboardSlowestPublishesTest(unittest.TestCase):
    """The "Slowest publishes" History card: its text helpers (run in node) and the wiring,
    including the fallback to "Slowest builds" for an exporter that does not send the publishes."""

    @classmethod
    def setUpClass(cls):
        cls.html = read_page()
        cls.script = script_of(cls.html)
        cls.css = css_of(cls.html)

    def run_node(self, body):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        s = self.script

        def block(start):
            begin = s.index(start)
            return s[begin:s.index(';\n', begin) + 1]

        parts = [
            'const snap = { repository: "repo.example" };',
            block('const NONE ='),
            block('const nf ='),
            block('const fmtNum ='),
            block('const OUTCOME ='),
            function_body_text(s, 'function fmtDur(sec, short)'),
            function_body_text(s, 'function fmtBytes(n)'),
            function_body_text(s, 'function fmtWhen(iso)'),
            function_body_text(s, 'function shortImage(img)'),
            function_body_text(s, 'function cvmfsPath(img)'),
            function_body_text(s, 'function imageTitle(img)'),
            function_body_text(s, 'function slowPublishSub(r)'),
            function_body_text(s, 'function slowPublishTitle(r)'),
        ]
        res = subprocess.run([node, '-e', '\n'.join(parts) + '\n' + body], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, universal_newlines=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        return __import__('json').loads(res.stdout)

    def test_texts(self):
        out = self.run_node("""
          const img = 'registry.hub.docker.com/org/big:1';
          const built = { image: img, outcome: 'built', publish_s: 3432, gc_s: 13327, finished_at: '2026-12-12T15:04:00Z',
                          compressed_bytes: 3870211433, items_total: 48217 };
          const linked = { image: img, outcome: 'relinked', publish_s: 2830, finished_at: '2026-12-12T15:04:00Z',
                           compressed_bytes: 1268417531 };
          const bare = { image: img, outcome: 'built', publish_s: 20, finished_at: '2026-12-12T15:04:00Z' };
          console.log(JSON.stringify({
            sub: [built, linked, bare].map(slowPublishSub),
            title: [built, linked, bare].map(slowPublishTitle),
          }));""")
        self.assertEqual(out['sub'], ['48,217 items · 3.9 GB compressed · plus 3h 42m of garbage collection',
                                      '1.3 GB compressed', ''])
        built, linked, bare = out['title']
        self.assertTrue(built.startswith('registry.hub.docker.com/org/big:1\n/cvmfs/repo.example/org/big:1\nBuilt, published '))
        self.assertIn('(2026-12-12 15:04:00 UTC)', built)
        self.assertTrue(built.endswith('\nThe publish took 4h 39m in all, 3h 42m of it garbage collection.'))
        self.assertIn('\nLinked, published ', linked)
        self.assertNotIn('garbage collection', linked)
        self.assertNotIn('garbage collection', bare)

    def test_wiring(self):
        s = self.script
        # New data gets the new card; an exporter from before it sends only the slowest builds.
        dispatch = function_body(s, 'function slowestCard()')
        self.assertIn('Array.isArray(rows) ? slowestPublishesCard(rows) : slowestBuildsCard()', dispatch)
        card = function_body(s, 'function slowestPublishesCard(rows)')
        self.assertIn("'Slowest publishes', 'last 7 days'", card)
        self.assertIn("'No publishes in the last 7 days.'", card)
        self.assertIn("'data-search': haystack(r.image)", card)
        self.assertIn('filterEmpty()', card)
        self.assertIn("card.setAttribute('data-filter-card', '')", card)
        self.assertIn("r.outcome === 'relinked'", card)
        self.assertIn('title: LINKED_NOTE, text: OUTCOME.relinked', card)
        self.assertIn('rows.some(r => r.gc_s)', card)
        self.assertIn('SLOW_GC_NOTE', card)
        note = s[s.index('const SLOW_GC_NOTE'):s.index('\n', s.index('const SLOW_GC_NOTE'))]
        self.assertIn('garbage collection', note)
        # The card from before, unchanged, for old data.
        old = function_body(s, 'function slowestBuildsCard()')
        self.assertIn("'Slowest builds', 'last 7 days'", old)
        self.assertIn('snap.stats.slowest_builds_7d', old)
        self.assertIn("'No builds in the last 7 days.'", old)
        # Linked bars take the Linked colour of the charts; the second line is quiet text.
        self.assertIn('.barlist .bar > div.linked { background: var(--series-2); }', self.css)
        self.assertIn('.barlist .sub {', self.css)
