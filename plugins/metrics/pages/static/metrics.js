// Metrics (sd:2119): the design source's products/system/designs/pages/metrics.js, ported. Each change from the reference is
// marked "build:". The readings are /api/metrics (metrics_screen.py), read through the shared reader; none is sample data.
// A part that did not read, and each panel no reader covers, is unknown with its reason.
// sd:5473: CI health reads the merge lane's gate runs (metrics_screen._ci), not GitHub Actions. The flaky heads moved
// to Today's Needs you (pack sd:7663).
// Writes (sd:3387): Cap and Configure post /api/metrics/cap and /api/metrics/providers with the revision the page
// read (controls.revision). A 400 or 409 wrote nothing; any other failure, or no answer, leaves the outcome unknown.
// build: bars are SVG rects sized by attribute, not CSSOM widths, and the age chart is the design's bar list only.
// sd:5080, sd:11196: the panels sit in four shell views (shell.js, view:start): Spend (spend, usage, providers, the
// week), Delivery flow (phases, lane times, CI, PR waits, age), Review quality and Cost and attention. Each leads with
// at most three headline lines over closed <details>. A lamp shows the view that holds its reading and opens its panel. Skill use moved to Skills' Usage view (sd:5881).
// pack sd:7208: the range 6mo reads /api/metrics?range=6mo and draws its `ranged` parts: Spend adds each month by bill,
// and Providers and CI read the six months. The lamps and the badge stay on the 7d reading. ?range=6mo keeps the choice.
// pack sd:7233: Lane times, Queue's Last 7 days moved here, reads the document's `lanes`: 7 days whatever the range.
// sd:11155: Phases draws the document's `phases`: each delivered bundle's time per workflow phase, ?window= kept.
// pack sd:7524: Operations Usage moved here. The month picker reads /api/metrics?month=YYYY-MM, kept as ?month=, and Spend
// draws each capped bill's burn: spend to date, the cap and the straight projection from the month's rate.
// moved:start
// sd:5881: an old address of the Skills view opens Skills' Usage view, keeping its query (?row=).
// Off, the Skills plugin serves no address, so the page stays here (sd:16356).
{
  // sd:11196: the six panels became four groups; an old view's address opens the group that holds it.
  const moved = { skills: window.SHELL_PAGES?.Skills && '/skills#view=usage', providers: '#view=spend', ci: '#view=flow', times: '#view=flow',
    phases: '#view=flow', age: '#view=flow' }[(/^#view=([a-z]+)$/.exec(location.hash) || [])[1]];
  if (moved) location.replace(moved.replace('#', `${location.search}#`));
}
// moved:end
// sd:11196: four groups below Readings, each at most three headline lines over closed <details>.
// By name (operator 2026-12-24); Spend still opens first.
window.PAGE_VIEWS = [{ id: 'cost', label: 'Cost and attention' }, { id: 'flow', label: 'Delivery flow' },
  { id: 'review', label: 'Review quality' }, { id: 'spend', label: 'Spend', first: true }];
(() => {
  const { html, put, plural, cells } = window.markup;
  const $ = id => document.getElementById(id);
  const G = { ok: '●', caution: '▲', warning: '■', unknown: '▨', queued: '◌' };
  const RANK = { warning: 3, caution: 2, unknown: 1, ok: 0 };
  const money = v => v == null ? '—' : '$' + (+v).toFixed(2);
  const fmt = n => (+n || 0).toLocaleString('en-US');
  const pctState = p => p >= 100 ? 'warning' : p >= 75 ? 'caution' : 'ok';
  const unknownBlock = why => html`<p class="state-unknown"><b>▨ Not read.</b> ${why}</p>`;
  const track = (pct, cls = '') => html`<svg class="track${pct == null ? ' hatch' : ''}" viewBox="0 0 100 1" preserveAspectRatio="none" aria-hidden="true">${pct == null ? '' : html`<rect class="fill ${cls}" width="${Math.max(0, Math.min(100, pct)).toFixed(1)}" height="1"/>`}</svg>`;
  let DOC = null, EV = {}, CELLS = [], selected = null, FIRST = null, SAID = null;
  // The range: 7d and 6mo are live; the others say why not (pack sd:7084, sd:7208).
  const RANGE_OFF = { '24h': 'Most sources here are daily or weekly; 1 day would be one reading', '30d': '30 days switches on once the cost ledger holds 30 days of rows' };
  const asked = new URLSearchParams(location.search);
  let range = asked.get('range') === '6mo' ? '6mo' : '7d';
  // The month the picker names, YYYY-MM, or '' for this one (pack sd:7524).
  let month = /^[0-9]{4}-(0[1-9]|1[0-2])$/.test(asked.get('month') || '') ? asked.get('month') : '';
  // The phases view's window, kept as ?window= (sd:11155): today, the default, 7d or 30d.
  let phWindow = ['7d', '30d'].includes(asked.get('window')) ? asked.get('window') : 'today';
  const query = () => [...(range === '7d' ? [] : [['range', range]]), ...(month ? [['month', month]] : []),
    ...(phWindow === 'today' ? [] : [['window', phWindow]])];
  // The part a ranged panel draws: the 6mo read's own, else the 7d one.
  const part = k => DOC?.ranged ? DOC.ranged[k] : DOC?.[k];
  const span = () => DOC?.ranged ? `${DOC.ranged.months[0]} to ${DOC.ranged.months[DOC.ranged.months.length - 1]}` : 'this month';
  const within = c => DOC?.ranged ? `since ${c.since.slice(0, 10)}` : `in the last ${c.days} days`;
  // The registry's controls, by bill and by provider; a part that did not read leaves both empty.
  const ctlBill = name => DOC?.controls?.bills?.find(b => b.name === name) || null;
  const ctlProvider = name => DOC?.controls?.providers?.find(p => p.name === name) || null;

  // sd:16424: a provider's windows of one length differ by name alone, so the name is in each id, and shown on twins.
  const winId = m => `win:${m.provider}:${m.window_minutes}${m.name ? `:${m.name}` : ''}`;
  const twinName = m => DOC.usage.meter.some(o => o !== m && o.provider === m.provider && o.window_minutes === m.window_minutes) && m.name || '';
  const winSpan = m => `${twinName(m) ? `${twinName(m)} · ` : ''}${m.window_minutes} min`;

  // ---------- Evidence: every bar, row and cell names its facts and its CLI line ----------
  function evidence() {
    EV = {};
    const d = DOC, u = d.usage, put1 = (id, e) => { EV[id] = e; return id; };
    if (!u.error) {
      u.bills.forEach(b => put1(`bill:${b.name}`, { type: 'bill', kind: `Bill · ${u.month}`, title: `${b.name} · ${b.cost_basis}`, label: `${b.name} bill`, bill: b.name, basis: b.cost_basis, cap: b.cap,
        revision: d.controls.revision, control: ctlBill(b.name),
        facts: [['Spent', money(b.spent)], ['Estimated', money(b.estimated)], ['Held', money(b.held)], ['Cap', b.cap == null ? 'none' : money(b.cap)], ['Room', b.room == null ? '—' : money(b.room)], ...(splitOf(b.name) ? [['Work', money(splitOf(b.name).work)], ['Personal', money(splitOf(b.name).personal)], ['Unassigned', money(splitOf(b.name).unassigned)]] : []), ['Source', 'usage.read: cost run + bound rows']], cli: `sd db usage --month ${u.month}` }));
      u.meter.forEach(m => put1(winId(m), { kind: 'Budget window', title: `${m.provider} · ${winSpan(m)}`, s: pctState(m.used_percent),
        facts: [['Used', `${m.used_percent}%`], ['Read', m.timestamp], ['Source', `heartbeat usage:${m.provider}`]], cli: 'sd db usage --json' }));
      u.roles.forEach((r, i) => put1(`role:${i}`, { kind: `Usage · ${u.month}`, title: `${r.bill || '-'} · ${r.provider || '-'} · ${r.role || '-'}`,
        facts: [['Calls', r.calls], ['Spent', money(r.spent)], ['Held', money(r.held)], ['Tokens in', fmt(r.tokens_in)], ['Tokens out', fmt(r.tokens_out)]], cli: `sd db usage --month ${u.month}` }));
      put1('spend', { kind: `Spend · ${u.month}`, title: `${money(u.spent)} spent, ${money(u.held)} held`, facts: [...u.bills.map(b => [b.name, `${money(b.spent)}${b.cap == null ? '' : ` of ${money(b.cap)}`}`]), ...(u.unbilled == null ? [] : [['No bill', money(u.unbilled)]])],
        note: 'Dollars only. Subscription and plan bills spend windows, shown beside the dollars.', cli: `sd db usage --month ${u.month}` });
      put1('bound', { kind: 'Usage · bound rows', title: `${plural(u.bound.length, 'bound row')}`, s: u.bound.length ? 'caution' : 'ok',
        facts: u.bound.map(r => [`${r.bill || '—'} · ${r.provider || '—'}`, `${money(r.usd)} · ${r.timestamp}`]),
        note: 'Money a provider may have billed for a lost response; counted at the bound until corrected against the invoice.', cli: `sd db usage --month ${u.month}` });
    }
    const sm = d.ranged?.spend;
    if (sm && !sm.error) sm.months.forEach(m => put1(`mo:${m.month}`, { kind: 'Spend · month', title: m.rows ? `${m.month} · ${money(m.spent)}` : `${m.month} · no rows`, s: m.rows ? 'ok' : 'unknown',
      facts: m.rows ? [...sm.bills.map(b => [b.name, windowed(b) && !m.bills[b.name] ? 'window, not dollars' : money(m.bills[b.name])]), ['No bill', money(m.unbilled)]] : [['Ledger', 'no run or bound row this month']],
      note: m.rows ? '' : 'No row is not a zero: the ledger holds nothing for this month.', cli: `sd db usage --month ${m.month}` }));
    if (!d.trend.error) d.trend.series.forEach(s => s.points.forEach(([day, v]) => put1(`t:${s.provider}:${day}`, { kind: 'Spend · day', title: `${s.provider ?? '—'} · ${day}`, s: 'ok',
      facts: [['Spent', money(v)], ['Rows', 'run and bound, UTC day'], ['Source', 'reads.spend_days']], cli: 'sd db usage --json' })));
    if (!d.numbers.error) d.numbers.rows.forEach(n => put1(`num:${n.key}`, { kind: 'The week', title: n.label, s: n.value == null ? 'unknown' : 'ok', facts: [['Value', numText(n)], ...n.inputs, ['Source', 'weekly.weekly_numbers']], cli: '—' }));
    const order = (role, name) => { const at = (d.controls.orders?.[role] || []).indexOf(name); return d.controls.error ? '— (not read)' : at < 0 ? 'not in the order' : `${at + 1} of ${d.controls.orders[role].length}`; };
    const sc = part('scorecard');
    if (!sc.error) sc.rows.forEach(r => put1(`sc:${r.provider}`, { type: 'provider', kind: `Provider · ${span()}`, title: r.provider, label: r.provider, p: r.provider, s: scState(r),
      revision: d.controls.revision, control: ctlProvider(r.provider),
      facts: [['Author order', order('author', r.provider)], ['Reviewer order', order('reviewer', r.provider)], ['Fallback order', order('fallback', r.provider)], ['Author rank', r.author_rank ?? '—'], ['Reviewer rank', r.reviewer_rank ?? '—'], ['Accepted of raised, 30 days', !d.accuracy || d.accuracy.error ? '— (not read)' : precision(r.provider) || 'no ruled finding'], ['Passes', r.passes], ['Blocking', r.blocking], ['$/pass', money(r.usd_per_pass)], ['Skipped', r.fallthrough], ['State', r.enabled ? 'enabled' : `disabled: ${r.reason || '—'}`]],
      note: scState(r) === 'caution' ? `Asked ${r.fallthrough} times and fell through every time, ${span()}.` : '', cli: 'sd providers configure --file CONFIG.json' }));
    if (!d.observed.error) put1('observed', { kind: 'Observed activity', title: `${zoned(d.observed.since)} → ${zoned(d.observed.until)}`, facts: [['Requests recorded', d.observed.recorded_requests], ['Lead review passes', d.observed.lead_review_passes], ['Lane review passes', d.observed.lane_review_passes], ['Reviewer builds ended', d.observed.finished_review_attempts], ['Items with delivered code', d.observed.delivered_items], ['Items with a ship date', d.observed.shipped_items], ['Source', 'reporting.metrics']], note: d.observed.interpretation, cli: '—' });
    const pc = part('ci');
    if (!pc.error) {
      const lane = 'sd-ship -C CHECKOUT lane list', src = ['Source', 'reads.lane_entries: each lane entry\'s last checkpoint'];
      const said = f => f ? `sd:${f.item} · ${f.kind} · ${at(f.at)}` : '—';
      pc.repos.forEach(r => put1(`ci:${r.repository}`, { kind: `CI · ${d.ranged ? span() : `${pc.days} days`}`, title: r.repository, s: ciState(r),
        facts: [['Passed', r.passed], ['Gate failed', r.gate], ['Pass rate', rate(r.rate)], ['Stopped by review', r.review], ['Stopped otherwise', r.other], ['Failed, no reason kept', r.unknown],
          ['Last failure', said(r.newest)], ['Its reason', r.newest ? r.newest.reason || '—' : '—'], ['Last gate failure', said(r.newest_gate)], src],
        note: 'Pass rate is passed over gate runs. A review stop or a conflict ran no gate.', open: r.newest ? [window.shell.itemHref(r.newest.item), `Open sd:${r.newest.item} in Tasks`] : null, cli: lane }));
    }
    put1('ci', d.ci.error ? { kind: 'CI · not read', title: 'CI health', s: 'unknown', facts: [['Reason', d.ci.error]], cli: 'sd-ship -C CHECKOUT lane list' }
      : { kind: `CI · ${d.ci.days} days`, title: 'Gate runs through the merge lane', s: 'ok',
        facts: [['Since', at(d.ci.since)], ['Repositories', d.ci.repos.length], ['Unreadable entries', d.ci.unreadable], ['Source', 'reads.lane_entries']], cli: 'sd-ship -C CHECKOUT lane list' });
    if (d.lanes && !d.lanes.error) d.lanes.lanes.filter(l => l.times.error || l.times.entries).forEach(l => put1(`lane:${l.path}`, l.times.error
      ? { kind: 'Lane times · not read', title: l.repo, s: 'unknown', facts: [['Reason', l.times.error]], cli: `sd-ship -C ${l.path} lane list` }
      : { kind: `Lane times · ${l.times.days} days`, title: l.repo, s: l.times.over ? 'caution' : 'ok',
        facts: [['Entries', l.times.entries], ['Median wait', mins(l.times.wait)], ['Median gate', mins(l.times.gate)],
          ['Slowest entry', l.times.slowest ? `sd:${l.times.slowest.item} ${l.times.slowest.title} · ${mins(l.times.slowest.total)}` : 'none ended'],
          ['Source', 'sd_lane.lane_times: each entry\'s history rows']],
        note: l.times.over ? 'Median wait past 1 h: the lane run files the parallel-lanes question.' : '', cli: `sd-ship -C ${l.path} lane list` }));
  }
  const windowed = b => ['subscription', 'plan'].includes(b.cost_basis);
  const numText = n => n.value == null ? '—' : n.unit === 'usd' ? money(n.value) : n.unit === 'hours' ? `${(+n.value).toFixed(1)} h` : n.value % 1 ? (+n.value).toFixed(1) : String(n.value);
  const scState = r => r.fallthrough && !r.passes ? 'caution' : 'ok';
  const at = iso => `${String(iso).slice(5, 16).replace('T', ' ')}Z`;
  const rate = r => r == null ? '—' : `${Math.round(r * 100)}%`;
  const dur = s => s < 3600 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${Math.floor(s / 3600)}h ${Math.floor(s % 3600 / 60)}m`;
  const mins = s => s == null ? 'none ended' : dur(Math.round(s));
  // A repository name may break after its owner, so a narrow table keeps every column on screen.
  const slashed = name => { const cut = name.indexOf('/'); return cut < 0 ? name : html`${name.slice(0, cut + 1)}<wbr>${name.slice(cut + 1)}`; };
  // A gate failure alone is the gate doing its job; a flaky head is a row on Today (pack sd:7663), not a lamp here.
  const ciState = r => r.passed + r.gate ? 'ok' : 'unknown';

  // ---------- Annunciator ----------
  function readCells() {
    // a stale month (sd:4955) keeps its numbers on show, and lights no lamp: each of its cells is unknown.
    const d = DOC, u = d.usage, out = [], stale = u.stale ? 'unknown' : '';
    out.push(u.error ? { id: 'spend', label: 'Spend month', view: 'spend', state: 'unknown', val: html`<b>—</b> not read`, small: u.error }
      : { id: 'spend', label: 'Spend month', view: 'spend', state: stale || 'ok', ev: 'spend', val: html`<b>${money(u.spent)}</b>`, small: `${u.month}${u.today == null ? '' : ' to date'} · ${plural(u.bills.length, 'bill')}` });
    if (!u.error) u.meter.filter(m => m.window_minutes === d.trend.window).forEach(m => out.push({ id: `w-${m.provider}${m.name ? `:${m.name}` : ''}`, label: `${m.provider} ${twinName(m) || 'week'}`, view: 'spend', state: stale || pctState(m.used_percent), ev: winId(m),
      val: html`<b>${Math.round(m.used_percent)}%</b> used`, small: `meter ${String(m.timestamp).slice(5, 16).replace('T', ' ')}Z` }));
    if (!u.error) out.push({ id: 'bound', label: 'Estimated spend', view: 'spend', state: stale || (u.bound.length ? 'caution' : 'ok'), ev: 'bound', val: html`<b>${u.bound.length}</b> bound`, small: u.bound.length ? 'rows to check against invoices' : 'no row to check' });
    const ci = d.ci, runs = ci.error ? 0 : ci.repos.reduce((n, r) => n + r.passed + r.gate, 0), passed = ci.error ? 0 : ci.repos.reduce((n, r) => n + r.passed, 0);
    out.push(ci.error ? { id: 'ci', label: 'CI 7d', view: 'flow', panel: 'ci', state: 'unknown', ev: 'ci', val: html`<b>—</b> not read`, small: ci.error }
      : !runs ? { id: 'ci', label: 'CI 7d', view: 'flow', panel: 'ci', state: 'unknown', ev: 'ci', val: html`<b>—</b> no gate run`, small: `in ${ci.days} days` }
      : { id: 'ci', label: 'CI 7d', view: 'flow', panel: 'ci', state: 'ok', ev: 'ci', val: html`<b>${rate(passed / runs)}</b> passed`, small: plural(runs, 'gate run') });
    return out;
  }
  // the oldest reading on the page: a kept part (sd:4955) can be older than the request.
  const oldest = d => [d.read, d.usage.observed, d.numbers.observed].filter(Boolean).sort()[0];
  const zoned = iso => new Date(iso).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZoneName: 'short' });
  const hhmm = iso => `${iso.slice(11, 16)} UTC`;
  function lamps() {
    // sd:6697: no Observed clock; the shell's Read again (or r) is the page's one re-read.
    put($('annunciator'), cells([...CELLS.map(c => ({ button: true, state: c.state, attrs: html` data-cell="${c.id}" data-ev="${c.ev || ''}" data-view="${c.view}"`,
      label: c.label, mark: html`<span class="${c.state === 'ok' ? 'g' : ''}" aria-hidden="true">${G[c.state]}</span>`, val: html`<span class="ph">${c.val}</span>`, small: c.small }))]));
  }
  // The badge is the read's own (sd:3446, metrics_screen._attention), the cells above that can light.
  function attention() {
    window.PAGE_ATTENTION = DOC && DOC.attention || { state: 'unknown', n: 0, what: 'Metrics not read' };
    window.shell.attention(window.PAGE_ATTENTION);
  }

  // ---------- Panels ----------
  // A bar with an href is a link to the page that holds its row (sd:5476); the rest select their reading here.
  // sd:12604: with dashboard.metrics_bill_split on, a bill's work, personal and unassigned dollars; null while it is off.
  // The split is read with the month's usage, in one transaction, and kept with it: never a live split beside a kept total.
  const splitOf = name => { const sp = DOC?.usage?.split; if (!sp || sp.error) return null; return sp.bills[name] || { work: 0, personal: 0, unassigned: 0 }; };
  const splitLine = name => { const c = splitOf(name); return c ? ` · work ${money(c.work)} · personal ${money(c.personal)} · unassigned ${money(c.unassigned)}` : ''; };
  const bar = (id, k, sub, pct, v, cls, glyph, href) => { const body = html`<span class="k">${k}${sub ? html`<small>${sub}</small>` : ''}</span>${track(pct, cls)}<span class="v">${glyph ? html`<span class="g-${glyph}" aria-hidden="true">${G[glyph]}</span>` : ''}${v}</span>`;
    return href ? html`<li><a class="hbar" href="${href}">${body}</a></li>` : html`<li><button class="hbar" type="button" data-ev="${id}" aria-pressed="${id === selected ? 'true' : 'false'}">${body}</button></li>`; };
  function spend() {
    const u = DOC?.usage;
    $('bills-h').textContent = u && !u.error ? `Dollars in ${u.month}, by bill` : 'Dollars by bill';
    if (u && !u.error) $('month').value = u.month;
    if (!u || u.error) { put($('bills'), html`<li>${unknownBlock(u ? u.error : 'the Metrics document did not arrive')}</li>`); put($('windows'), html``); put($('burns'), html``); $('bills-note').textContent = ''; return; }
    // build: dollars are the month to date as sd usage reads them; a bill that spends a window shows hatched, not a zero.
    const max = Math.max(0.01, ...u.bills.map(b => b.spent));
    // build (hallmark audit): a bill at 75% of its cap is caution and at its cap a warning, each with its glyph, not colour alone.
    const capState = b => b.cap == null ? 'ok' : b.spent >= b.cap ? 'warning' : b.spent / b.cap >= 0.75 ? 'caution' : 'ok';
    put($('bills'), html`${u.bills.map(b => { const st = capState(b); return bar(`bill:${b.name}`, b.name, `${b.cost_basis}${b.cap == null ? '' : ` · cap ${money(b.cap)}`}${splitLine(b.name)}`, windowed(b) && !b.spent ? null : (b.cap ? b.spent / b.cap * 100 : b.spent / max * 100), windowed(b) && !b.spent ? '▨ window' : money(b.spent), st === 'ok' ? '' : st, st === 'ok' ? '' : st); })}`);
    // sd:12595: a subscription or plan bill's dollars are its list price, apart from the marginal spend a call adds.
    // A row on no bill has no known basis, so it is a third part, not marginal spend.
    const noBill = u.unbilled == null ? '' : `${money(u.unbilled)} on no bill`;
    const parts = u.marginal == null ? (noBill && ` (${noBill})`) : `: ${money(u.marginal)} marginal, ${money(u.subscription)} subscription list price${noBill && `, ${noBill}`}`;
    $('bills-note').textContent = `Total ${money(u.spent)} spent${parts} and ${money(u.held)} held in ${u.month}. ▨ marks a bill that spends a vendor window, not a zero.${u.split?.error ? ` Work and personal split not read: ${u.split.error}.` : u.split ? ` Work, personal and unassigned: ${u.split.rule}` : ''}`;
    burns(u);
    // A past month keeps this month's meter (metrics_screen._past); meter_error says that read failed.
    put($('windows'), u.meter_error ? html`<li>${unknownBlock(u.meter_error)}</li>` : u.meter.length ? html`${u.meter.map(m => { const st = pctState(m.used_percent); return bar(winId(m), m.provider, `${winSpan(m)} window`, m.used_percent, `${m.used_percent}%`, st === 'ok' ? 's1' : st, st === 'ok' ? '' : st); })}` : html`<li class="why">No current meter reading.</li>`);
  }
  // pack sd:7524: Operations Usage's burn line (charts.burn_svg), drawn here. A capped bill that is not a plan bill draws
  // spend to date as cumulative points, flat from its last row to today, the cap as a dashed rule, and, in the month
  // `now` is in, a straight projection at the month's rate. The projection stops where it leaves the chart, so its slope
  // is the rate, and data-cross names the day it passes the cap, rounded up (PR #430 review).
  function burns(u) {
    const capped = u.bills.filter(b => b.cap != null && b.cost_basis !== 'plan');
    if (!capped.length) { put($('burns'), html`<p class="why">No bill has a dollar cap in ${u.month}.</p>`); return; }
    put($('burns'), html`${capped.map(b => burn(b, u.days, u.today))}`);
  }
  function burn(b, days, today) {
    const W = 300, H = 80, pts = b.burn, last = pts[pts.length - 1], top = Math.max(b.cap, ...pts.map(p => p[1])) || 1;
    const X = d => (W * (d - 1) / Math.max(1, days - 1)).toFixed(2), Y = v => (H - 4 - (H - 8) * v / top).toFixed(2);
    const line = [...(!pts.length || pts[0][0] !== 1 ? [[1, 0]] : []), ...pts, ...(last && today > last[0] ? [[today, last[1]]] : [])];
    let proj = null;
    if (last && today) {
      const spent = last[1], rate = spent / today, end = spent + rate * (days - today);
      const cross = rate > 0 && end > b.cap ? Math.ceil(today + Math.max(0, b.cap - spent) / rate) : null;
      proj = { spent, end, cross, until: end <= top ? days : today + (top - spent) / rate };
    }
    const said = proj ? `projected ${money(proj.end)} by day ${days}${proj.cross == null ? '' : `; passes its cap on day ${proj.cross}`}` : 'no projection outside the month in progress';
    return html`<figure class="spark burn" data-burn="${b.name}"><header><span class="label">${b.name} · cap ${money(b.cap)}</span><span class="now">${money(b.spent)} <small>${said}</small></span></header>
      <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="${b.name}: spend to date against its ${money(b.cap)} cap, ${said}">
        <line class="cap" data-cap="${(+b.cap).toFixed(2)}" x1="0" x2="${W}" y1="${Y(b.cap)}" y2="${Y(b.cap)}"/>
        <polyline class="ln" data-points="${pts.map(([d, v]) => `${d}:${(+v).toFixed(2)}`).join(';')}" points="${line.map(([d, v]) => `${X(d)},${Y(v)}`).join(' ')}"/>
        ${proj ? html`<line class="proj" data-end="${proj.end.toFixed(2)}" data-cross="${proj.cross == null ? '' : String(proj.cross)}" x1="${X(today)}" y1="${Y(proj.spent)}" x2="${X(proj.until)}" y2="${Y(Math.min(proj.end, top))}"/>` : ''}
      </svg><div class="axis"><span>day 1</span><span>dashed = cap · dotted = projection</span><span>day ${days}</span></div>
      <table class="sr"><caption>${b.name}, spend to date by day</caption><tbody>${pts.map(([d, v]) => html`<tr><th scope="row">day ${d}</th><td>${money(v)}</td></tr>`)}</tbody></table></figure>`;
  }
  function trends() {
    const t = DOC?.trend;
    if (!t || t.error) { put($('trends'), unknownBlock(t ? t.error : 'the Metrics document did not arrive')); return; }
    if (!t.series.length) { put($('trends'), html`<p class="why">No spend recorded in the last ${t.days.length} days.</p>`); return; }
    const W = 300, H = 80, n = t.days.length, step = W / n, X = i => (i + 0.5) * step;
    put($('trends'), html`${t.series.map(s => { const who = s.provider ?? '—', pts = s.points.map(([day, v]) => [t.days.indexOf(day), +v, day]).filter(x => x[0] >= 0),
        top = Math.max(0.01, ...pts.map(x => x[1])), Y = v => H - 4 - (v / top) * (H - 8), total = pts.reduce((a, x) => a + x[1], 0);
      return html`<figure class="spark" data-series="${who}"><header><span class="label">${who} · spend per day</span><span class="now">${money(total)} <small>${n} days</small></span></header>
      <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="${who} spend per day, ${t.days[0]} to ${t.days[n - 1]}, ${money(total)} in all">
        <line class="grid" x1="0" x2="${W}" y1="${Y(0)}" y2="${Y(0)}"/>
        <polyline class="ln" points="${pts.map(([i, v]) => `${X(i)},${Y(v)}`).join(' ')}"/>
        ${pts.map(([i, v, day]) => html`<circle class="mk${`t:${s.provider}:${day}` === selected ? ' sel' : ''}" cx="${X(i)}" cy="${Y(v)}" r="3.5" data-ev="t:${s.provider}:${day}" tabindex="0" role="button" aria-label="${who} ${day}: ${money(v)}"/>`)}
      </svg><div class="axis"><span>${t.days[0].slice(5)}</span><span>a day with no row has no mark</span><span>${t.days[n - 1].slice(5)}</span></div>
      <table class="sr"><caption>${who} spend per day</caption><tbody>${pts.map(([, v, day]) => html`<tr><th scope="row">${day}</th><td>${money(v)}</td></tr>`)}</tbody></table></figure>`; })}`);
  }
  // sd:11368: a run with no dollar figure is named as unknown, never folded into the sum as $0. Areas and By model
  // share it, so unknown, a measured zero and a part-priced sum read differently in both (lane review of sd:12593).
  const costUnknown = (usd, n) => !n ? money(usd) : usd ? `${money(usd)} + ${n} unknown` : `${n} unknown`;
  // sd:12593: spend per model the run reported, in the month Usage shows; a row with none says not recorded, never a
  // guess. It is read with the month's usage, in one transaction, and kept with it: never live rows beside a kept
  // total (review of build/sd-3963). A month not read is the panel's reason too.
  function models() {
    const U = DOC?.usage, M = U && !U.error ? U.models : U;
    if (!M || M.error) { put($('model'), unknownBlock(M ? M.error : 'the Metrics document did not arrive')); return; }
    if (!M.rows.length) { put($('model'), html`<p class="why">No run cost recorded in ${M.month} yet.</p>`); return; }
    put($('model'), html`<div class="scroll-x"><table class="tbl"><caption class="sr">Run spend by model, ${M.month}</caption>
      <thead><tr><th scope="col">Model</th><th scope="col" class="num">Runs</th><th scope="col" class="num">Spent</th></tr></thead>
      <tbody>${M.rows.map(r => html`<tr><td class="what">${r.model || 'not recorded'}${r.mixed ? html`<small>mixed run, not split</small>` : ''}</td><td class="num">${r.runs}</td>
        <td class="num">${costUnknown(r.usd, r.unpriced)}${r.unpriced ? html`<small>${plural(r.unpriced, 'run')} with no cost</small>` : ''}</td></tr>`)}</tbody></table></div>`);
  }
  // sd:15847: each plugin's own runs this month beside its budget; ones that pass no prefix are recorded nowhere, so no row says $0.
  function plugins() {
    const P = DOC?.plugins, edit = html`<p class="foot-note">A plugin at its budget starts no further model run under its prefix until the date shown, in UTC. A run that names no plugin is neither counted nor stopped. <a href="/settings#f-dashboard.plugin_budgets">Set budgets in Settings</a></p>`;
    if (!P || P.error) { put($('plugins'), html`${unknownBlock(P ? P.error : 'the Metrics document did not arrive')}${edit}`); return; }
    if (!P.rows.length) { put($('plugins'), html`<p class="why">No plugin run is recorded in ${P.month}, and no budget is set.</p>${edit}`); return; }
    put($('plugins'), html`<div class="scroll-x"><table class="tbl"><caption class="sr">Plugin runs, spend and budget, ${P.month}</caption>
      <thead><tr><th scope="col">Plugin and state</th><th scope="col" class="num hide-sm">Runs</th><th scope="col" class="num">Spent</th><th scope="col" class="num">Budget</th></tr></thead>
      <tbody>${P.rows.map(r => html`<tr><td class="what">${r.plugin}<small>${r.state.startsWith('budget spent') ? `${G.caution} ` : ''}${r.state}${r.runs ? '' : ', no run recorded'}</small></td><td class="num hide-sm">${String(r.runs)}</td><td class="num">${r.runs ? costUnknown(r.spent, r.unknown) : '—'}</td><td class="num">${money(r.budget)}</td></tr>`)}</tbody></table></div>${edit}`);
  }
  const row = (id, cells) => html`<tr data-ev="${id}" data-id="${id}" aria-selected="${id === selected ? 'true' : 'false'}">${cells}</tr>`;
  function tables() {
    const d = DOC, C = window.shell.commands;
    const nums = d && !d.numbers.error ? d.numbers.rows : [];
    put($('week-body'), !d ? html`` : html`${d.numbers.error ? html`<tr><td colspan="4">${unknownBlock(d.numbers.error)}</td></tr>` : ''}${nums.map(n => { const st = n.value == null ? 'unknown' : 'ok';
      return row(`num:${n.key}`, html`<td class="g g-${st}">${G[st]}<span class="sr">${st}</span></td><td class="what"><button type="button">${n.label}</button></td><td class="num">${numText(n)}</td><td class="mono hide-sm">${n.inputs.map(i => i.join(' ')).join(' · ')}</td>`); })}`);
    const sc = part('scorecard');
    $('sc-span').textContent = DOC?.ranged ? `${span()}.` : 'This month.';
    put($('sc-body'), !d ? html`` : sc.error ? html`<tr><td colspan="9">${unknownBlock(sc.error)}</td></tr>` : html`${sc.rows.map(r => { const st = scState(r);
      return row(`sc:${r.provider}`, html`<td class="g g-${st}">${G[st]}<span class="sr">${st === 'caution' ? 'caution: skipped every call' : 'normal'}</span></td><td class="what"><button type="button">${r.provider}</button>${r.enabled ? '' : html`<small>disabled</small>`}</td><td class="num hide-sm">${r.author_rank ?? '—'}</td><td class="num hide-sm">${r.reviewer_rank ?? '—'}</td><td class="num">${r.passes}</td><td class="num hide-sm">${r.blocking}</td><td class="num">${money(r.usd_per_pass)}</td><td class="num">${r.fallthrough}</td><td class="act">${C.rowActions(`sc:${r.provider}`)}</td>`); })}`);
    const u = d?.usage;
    put($('roles-body'), !d ? html`` : u.error ? html`<tr><td colspan="6">${unknownBlock(u.error)}</td></tr>` : u.roles.length ? html`${u.roles.map((r, i) => row(`role:${i}`, html`<td class="what"><button type="button">${r.bill || '—'}</button><small>${r.provider || '—'}</small></td><td class="hide-sm">${r.role || '—'}</td><td class="num">${r.calls}</td><td class="num">${money(r.spent)}</td><td class="num hide-sm">${fmt(r.tokens_in)}</td><td class="num hide-sm">${fmt(r.tokens_out)}</td>`))}`
      : html`<tr><td colspan="6" class="why">No call recorded in ${u.month} yet.</td></tr>`);
    $('usage-note').textContent = u && !u.error ? `${u.month}: ${money(u.spent)} spent, ${money(u.held)} held. ${u.bills.filter(b => b.cap != null).map(b => `${b.name} ${money(b.spent)} of its ${money(b.cap)} cap (room ${money(b.room)})`).join('; ')}`.trim() : '';
    $('us-h').textContent = u && !u.error ? `Usage · ${u.month}` : 'Usage';
  }
  function age() {
    const a = DOC?.age;
    if (!a || a.error) { put($('hist'), unknownBlock(a ? a.error : 'the Metrics document did not arrive')); return; }
    const max = Math.max(1, ...a.buckets.map(b => b.ready_to_send + b.other));
    put($('hist'), html`<ul class="hbars" aria-label="Open items by days in their current status">${a.buckets.map(b => { const tot = b.ready_to_send + b.other;
      // sd:5474: each bar opens Tasks' list at its bucket, open items only, on the All realm tab (sd:6263): the scope it counts (reads.age_bucket's key).
      return html`<li><a class="hbar" href="/tasks?view=list&age=${encodeURIComponent(b.key)}&active=1&realm=all" aria-label="${b.label}: ${tot} items, ${b.ready_to_send} ready to send"><span class="k">${b.label}<small>${b.ready_to_send ? `${b.ready_to_send} ready to send` : ''}</small></span><svg class="track" viewBox="0 0 100 1" preserveAspectRatio="none" aria-hidden="true"><rect class="fill s1" width="${(b.ready_to_send / max * 100).toFixed(1)}" height="1"/><rect class="fill" x="${(b.ready_to_send / max * 100).toFixed(1)}" width="${(b.other / max * 100).toFixed(1)}" height="1"/></svg><span class="v">${tot}</span></a></li>`; })}</ul>
      <table class="sr"><caption>Open items by age in status</caption><tbody>${a.buckets.map(b => html`<tr><th scope="row">${b.label}</th><td>${b.ready_to_send} ready to send, ${b.other} other</td></tr>`)}</tbody></table>`);
  }
  function ci() {
    const c = part('ci');
    if (!c || c.error) { put($('ci-state'), unknownBlock(c ? c.error : 'the Metrics document did not arrive')); put($('ci-body'), html``); return; }
    put($('ci-state'), c.unreadable ? html`<p class="foot-note"><span class="g-unknown" aria-hidden="true">▨</span> ${plural(c.unreadable, 'lane entry', 'lane entries')} ${c.unreadable === 1 ? 'is' : 'are'} not readable and ${c.unreadable === 1 ? 'is' : 'are'} not counted.</p>` : html``);
    put($('ci-body'), c.repos.length ? html`${c.repos.map(r => { const st = ciState(r), stopped = r.review + r.other + r.unknown;
      return row(`ci:${r.repository}`, html`<td class="g g-${st}">${G[st]}<span class="sr">${st}</span></td><td class="what"><button type="button">${slashed(r.repository)}</button></td><td class="num hide-sm">${r.passed}</td><td class="num">${r.gate}</td><td class="num">${rate(r.rate)}</td><td class="num hide-sm">${stopped}</td><td class="mono hide-sm">${r.newest ? `sd:${r.newest.item} · ${r.newest.kind}` : '—'}</td>`); })}`
      : html`<tr><td colspan="7" class="why">No lane entry ended ${within(c)}.</td></tr>`);
  }
  // Lane times (pack sd:6006, moved from Queue in pack sd:7233): one row per lane with an entry in 7 days, a read that
  // failed its own unknown row; the quiet lanes fold into one line. A median wait past an hour is caution, in words too.
  function laneTimes() {
    const T = DOC?.lanes;
    if (!T || T.error) { put($('times-body'), html`<tr><td colspan="6">${unknownBlock(T ? T.error : 'the Metrics document did not arrive')}</td></tr>`); $('times-note').textContent = ''; return; }
    const read = T.lanes.filter(l => l.times.error || l.times.entries), quiet = T.lanes.length - read.length;
    const days = (read.find(l => l.times.days) || { times: { days: 7 } }).times.days;
    put($('times-body'), read.length ? html`${read.map(l => { const t = l.times, st = t.error ? 'unknown' : t.over ? 'caution' : 'ok';
      return row(`lane:${l.path}`, html`<td class="g g-${st}">${G[st]}<span class="sr">${t.error ? 'not read' : t.over ? 'caution: median wait past 1 h' : 'normal'}</span></td><td class="what"><button type="button">${l.repo}</button></td>${t.error
        ? html`<td colspan="4" class="why">▨ not read: ${t.error}</td>`
        : html`<td class="num">${String(t.entries)}</td><td class="num">${mins(t.wait)}</td><td class="num">${mins(t.gate)}</td><td class="mono hide-sm">${t.slowest ? html`sd:${String(t.slowest.item)} ${t.slowest.title} · ${mins(t.slowest.total)}` : 'none ended'}</td>`}`); })}`
      : html`<tr><td colspan="6" class="why">No lane ran an entry in the last ${String(days)} days.</td></tr>`);
    const over = read.filter(l => !l.times.error && l.times.over).map(l => l.repo);
    $('times-note').textContent = [over.length ? `▲ Median wait past 1 h: ${over.join(', ')}. The lane run files the parallel-lanes question.` : '',
      quiet && read.length ? `No entry in ${days} days: ${plural(quiet, 'lane')}.` : ''].filter(Boolean).join(' ');
  }
  // PR waits (pack sd:7859): the totals row, then one row per repository with its own totals (sd:8084), a disclosure
  // closed by default as Today > Queue's repo rows are: open, it lists that repository's pull requests, slowest first.
  // On you lights caution on an open one; a wait not merged says so, never 0. A pull request not known to be the
  // operator's is named in the note, never counted.
  const merge = s => s == null ? 'not merged' : dur(Math.round(s));
  const median = g => g.merged ? `median ${merge(g.to_merge)}` : 'none merged';
  const I = n => html`<svg class="i" aria-hidden="true"><use href="#i-${n}"/></svg>`;
  let prOpen = null; // the one open repository
  function prWaits() {
    const P = DOC?.prs;
    if (!P || P.error) { put($('prs-body'), html`<tr><td colspan="5">${unknownBlock(P ? P.error : 'the Metrics document did not arrive')}</td></tr>`); $('prs-note').textContent = ''; return; }
    const unknown = P.unknown.length ? `▨ Not counted, not known whether yours: ${P.unknown.join('; ')}.` : '';
    if (!P.items) { put($('prs-body'), html`<tr><td colspan="5" class="why">No pull request of yours has a lane note yet.</td></tr>`); $('prs-note').textContent = unknown; return; }
    if (!P.repos.some(g => g.repo === prOpen)) prOpen = null;
    const total = html`<tr class="total"><td class="g g-ok">${G.ok}<span class="sr">total</span></td><td class="what">All ${plural(P.items, 'item')}</td><td class="num">${dur(P.on_you)}</td><td class="num">${dur(P.on_reviewers)}</td><td class="num hide-sm">${median(P)}</td></tr>`;
    const parent = g => { const on = prOpen === g.repo, st = g.prs.some(w => w.open && w.on === 'you') ? 'caution' : 'ok';
      return html`<tr class="repo" data-repo="${g.repo}" aria-expanded="${String(on)}"><td class="g g-${st}">${G[st]}<span class="sr">${st === 'caution' ? 'open on you' : 'normal'}</span></td>
        <td class="what"><button type="button" class="disc" data-open="${g.repo}" aria-expanded="${String(on)}" aria-label="${on ? 'Close' : 'Open'} ${g.repo}">${I('chevron-right')}</button><button type="button" class="pick" data-open="${g.repo}">${g.repo}</button><small>${plural(g.items, 'pull request')}, ${g.open} open</small></td><td class="num">${dur(g.on_you)}</td><td class="num">${dur(g.on_reviewers)}</td><td class="num hide-sm">${median(g)}</td></tr>`; };
    // sd:8116: a pull request with no item has an approximate wait; a draft says so; a stale reading is not open.
    const tags = w => { const t = [w.draft && 'draft', w.approximate && 'approx.', w.stale && 'not read for a day'].filter(Boolean);
      return t.length ? html`<small>${t.join(' · ')}</small>` : ''; };
    const child = w => { const st = w.open && w.on === 'you' ? 'caution' : 'ok';
      return html`<tr class="member"><td class="g g-${st}">${G[st]}<span class="sr">${w.open ? `open, on ${w.on}` : w.stale ? 'not read for a day' : 'ended'}</span></td><td class="what"><a href="${w.url}" target="_blank" rel="noopener noreferrer">${w.item == null ? w.title : `sd:${String(w.item)} ${w.title}`}</a>${tags(w)}</td><td class="num">${dur(w.on_you)}</td><td class="num">${dur(w.on_reviewers)}</td><td class="num hide-sm">${merge(w.to_merge)}</td></tr>`; };
    put($('prs-body'), html`${total}${P.repos.map(g => html`${parent(g)}${prOpen === g.repo ? g.prs.map(child) : ''}`)}`);
    $('prs-note').textContent = [`${plural(P.open, 'pull request')} open now; waiting in all: ${dur(P.on_you + P.on_reviewers + P.on_checks)}${P.on_checks ? `, ${dur(P.on_checks)} of it on required checks` : ''}.`, unknown].filter(Boolean).join(' ');
  }
  // pack sd:7208: each of the six months by bill. A month with no ledger row says so, never $0; a window bill is not a zero.
  // Waste (sd:12594): one line beside the three headlines (sd:11196); each kind closed under it. The rounds are the shares line's count (sd:12591); a round records no cost: its spend is unknown.
  function waste() {
    const W = DOC?.waste;
    if (!W || W.error) { $('waste-line').textContent = `Waste not read: ${W ? W.error : 'the Metrics document did not arrive'}`; put($('waste-body'), html``); $('waste-note').textContent = ''; return; }
    const T = W.total, R = W.rounds, L = W.retries, spent = s => costUnknown(s.usd, s.unknown);
    $('waste-line').textContent = [T.runs ? `${spent(T)} spent on ${plural(T.runs, 'run')} of cancelled builds and items in ${W.days} days` : `No cancelled build or item ran in ${W.days} days`,
      R.of ? `${R.count} of ${plural(R.of, 'blocking round')} repeated an earlier blocker` : 'no blocking round',
      plural(L.count, 'lane retry', 'lane retries')].join('; ') + '.';
    const row = (kind, count, runs, usd) => html`<tr><td class="what">${kind}</td><td class="num">${count}</td><td class="num">${runs}</td><td class="num">${usd}</td></tr>`;
    put($('waste-body'), html`${[row('Cancelled builds', String(W.builds.count), String(W.builds.runs), spent(W.builds)),
      ...[['nothing', 'an item not delivered'], ['unrecorded', 'done with no landed branch on record'], ['elsewhere', 'delivered by another branch']]
        .map(([fate, said]) => row(`of these, ${said}`, String(W.fates[fate].count), String(W.fates[fate].runs), spent(W.fates[fate]))),
      row('Items cancelled after spend', String(W.items.count), String(W.items.runs), spent(W.items)),
      row('Blocking rounds that repeated a blocker', `${R.count} of ${R.of}`, '—', 'unknown'),
      row('Lane retries', String(L.count), '—', '—')]}`);
    $('waste-note').textContent = L.unread ? `${plural(L.unread, 'lane entry', 'lane entries')} named no repository, branch or enqueue time, so ${L.unread === 1 ? 'it is' : 'they are'} in no count.` : '';
  }
  // Areas (sd:11194): one headline line over the weeks read; per week and area, items · dollars, closed under it.
  function areas() {
    const A = DOC?.areas;
    if (!A || A.error) { $('area-line').textContent = `Areas not read: ${A ? A.error : 'the Metrics document did not arrive'}`; put($('area-body'), html``); $('area-note').textContent = ''; return; }
    const sum = (area, k) => A.weeks.reduce((n, w) => n + (w.areas[area][k] || 0), 0);
    // sd:15847: all of the area's spend over its shipped items, so work that shipped nothing counts too.
    const each = a => sum(a, 'items') ? costUnknown(sum(a, 'usd') / sum(a, 'items'), sum(a, 'unknown')) : '—';
    $('area-line').textContent = `Last ${plural(A.weeks.length, 'week')}: ${A.areas.map(a => `${a} ${plural(sum(a, 'items'), 'item')}, ${costUnknown(sum(a, 'usd'), sum(a, 'unknown'))}, ${each(a)} per shipped item`).join(' · ')}.`;
    put($('area-body'), html`${A.weeks.map(w => html`<tr><td class="what">week of ${w.week}</td>${A.areas.map(a => html`<td class="num">${String(w.areas[a].items)} · ${costUnknown(w.areas[a].usd, w.areas[a].unknown)}</td>`)}</tr>`)}<tr class="total"><td class="what">area spend per shipped item</td>${A.areas.map(a => html`<td class="num">${each(a)}</td>`)}</tr>`);
    const loose = A.weeks.reduce((n, w) => n + w.unplaced, 0), looseUnknown = A.weeks.reduce((n, w) => n + (w.unplaced_unknown || 0), 0);
    const problems = A.realms_problems.length ? `: ${A.realms_problems.join('; ')}` : '';
    // sd:11368: a partial list still placed the repos its good lines match, so the totals hold work and research.
    $('area-note').textContent = [loose || looseUnknown ? `${costUnknown(loose, looseUnknown)} not tied to an item or a repo is in no area.` : '',
      A.realms === 'read' ? '' : A.realms === 'partial'
        ? `The realm list was read in part${problems}; a repo only a skipped line names counts as personal.`
        : `The realm list was not read (${A.realms}${problems}), so no repo row is work or research.`].filter(Boolean).join(' ');
  }
  // Review rounds (sd:10401): one row per item, costliest first; the shell sorts the table by any column. Finished
  // (sd:11187) is a done item's local done date; an open item's - sorts last, an empty value.
  function reviews() {
    const R = DOC?.reviews;
    if (!R || R.error) { put($('rev-body'), html`<tr><td colspan="10">${unknownBlock(R ? R.error : 'the Metrics document did not arrive')}</td></tr>`); $('rev-note').textContent = ''; $('rev-line').textContent = 'Review rounds not read.'; return; }
    put($('rev-body'), R.items.length ? html`${R.items.map(r => html`<tr><td class="what">sd:${String(r.item)} ${r.title}</td><td class="hide-sm">${r.status}</td>${r.finished ? html`<td class="hide-sm">${r.finished}</td>` : html`<td class="hide-sm" data-sort-value="">-</td>`}<td class="num">${String(r.rounds)}</td><td class="num hide-sm">${String(r.blocking)}</td><td class="num hide-sm">${String(r.clean)}</td><td class="num hide-sm">${String(r.lane)}</td><td class="num hide-sm">${fmt(r.tokens_in)}</td><td class="num hide-sm">${fmt(r.tokens_out)}</td><td class="num">${costUnknown(r.usd, r.unpriced)}</td></tr>`)}`
      : html`<tr><td colspan="10" class="why">No item has a build run or a lane review yet.</td></tr>`);
    $('rev-note').textContent = R.total > R.items.length ? `The ${R.items.length} costliest of ${plural(R.total, 'item')}.` : '';
    // The totals are the server's, over every item: the table lists the REVIEWS_MAX costliest only.
    $('rev-line').textContent = `${plural(R.rounds, 'review round')} across ${plural(R.total, 'item')}, ${costUnknown(R.usd, R.unpriced)}.`;
  }
  // Fix rounds per repository (sd:16535), closed under Review rounds; the server sends the most rounds first.
  function repoRounds() {
    const F = DOC?.rounds, bad = !F || F.error;
    put($('rounds-body'), bad ? html`<tr><td colspan="4">${unknownBlock(F ? F.error : 'the Metrics document did not arrive')}</td></tr>`
      : F.repos.length ? html`${F.repos.map(r => html`<tr><td class="what">${r.repo}</td><td class="num">${String(r.builds)}</td><td class="num">${String(r.fixed)}</td><td class="num">${r.mean.toFixed(1)}</td></tr>`)}`
      : html`<tr><td colspan="4" class="why">No managed repository has ${String(F.least)} reviewed builds yet.</td></tr>`);
    $('rounds-note').textContent = bad ? '' : `The newest ${F.last} reviewed builds of each managed repository.${F.few ? ` ${plural(F.few, 'repository', 'repositories')} with under ${F.least} ${F.few === 1 ? 'is' : 'are'} not listed.` : ''}`;
  }
  const pct = share => `${Math.round(100 * share)}%`;
  // Fixed after merge (sd:11191): one headline line; per repo, then per week of landing, closed under it.
  function fixes() {
    const F = DOC?.fixes;
    if (!F || F.error) { $('fix-line').textContent = `Fixed after merge not read: ${F ? F.error : 'the Metrics document did not arrive'}`; put($('fix-body'), html``); return; }
    $('fix-line').textContent = F.landed ? `${pct(F.share)} of ${plural(F.landed, 'item')} landed in ${F.days} days fixed within ${F.within} days of merge.`
      : `No item landed in ${F.days} days.`;
    const row = (name, r) => html`<tr><td class="what">${name}</td><td class="num">${String(r.landed)}</td><td class="num">${String(r.fixed)}</td><td class="num">${pct(r.share)}</td></tr>`;
    put($('fix-body'), html`${F.repos.map(r => row(r.repo, r))}${F.weeks.map(r => row(`week of ${r.week}`, r))}`);
  }
  // sd:12591: the repeat-blocker and person-merged shares, one line under Review rounds' headline.
  function shares() {
    const P = DOC?.repeats, M = DOC?.merges;
    $('share-line').textContent = [!P || P.error ? `Repeat blockers not read: ${P ? P.error : 'the Metrics document did not arrive'}.`
      : P.rounds ? `${pct(P.share)} of ${plural(P.rounds, 'blocking round')} in ${P.days} days repeated an earlier blocker.` : `No blocking round in ${P.days} days.`,
    !M || M.error ? `Merged by a person not read: ${M ? M.error : 'the Metrics document did not arrive'}.`
      : M.merged ? `${pct(M.share)} of ${plural(M.merged, 'merged pull request')} in lane repositories were merged by a person, not the lane.` : `No pull request merged in a lane repository in ${M.days} days.`].join(' ');
  }
  // sd:12591: the shareable snapshot, saved by the browser as a local file; the server's copy names no repository.
  async function saveSnapshot() {
    try {
      const out = await window.shell.getJSON('/api/metrics/snapshot');
      const a = document.createElement('a'), name = `sd-metrics-snapshot-${String(out.read).slice(0, 10)}.json`;
      a.href = URL.createObjectURL(new Blob([JSON.stringify(out, null, 2) + '\n'], { type: 'application/json' }));
      a.download = name; a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
      window.shell.toast(`Saved ${name}`);
    } catch (e) { window.shell.toast(`Not saved: ${e.message}`); }
  }
  // Cost per delivered pull request (sd:11192): one headline line; per repo, by phase, closed under it.
  function costs() {
    const C = DOC?.costs;
    if (!C || C.error) { $('cost-line').textContent = `Cost per pull request not read: ${C ? C.error : 'the Metrics document did not arrive'}`; put($('cost-body'), html``); return; }
    const A = C.all;
    const hand = A?.hand ? ` (${A.hand} hand-built: lane review cost only)` : '';
    const part = A?.unpriced?.prs ? `; ${A.unpriced.prs} of them ${A.unpriced.prs === 1 ? 'holds' : 'hold'} a cost with no price` : '';
    $('cost-line').textContent = A ? `${money(A.median)} median per pull request, p90 ${money(A.p90)}, over ${plural(A.prs, 'pull request')} delivered in ${C.days} days${hand}${part}.`
      : `No pull request delivered in ${C.days} days.`;
    put($('cost-body'), html`${C.repos.map(r => html`<tr><td class="what">${r.repo}</td><td class="num">${String(r.prs)}</td><td class="num">${money(r.median)}</td><td class="num">${money(r.p90)}</td>${['build', 'review', 'fix', 'lane'].map(p => html`<td class="num hide-sm">${costUnknown(r.phases[p], r.unpriced?.[p])}</td>`)}<td class="num hide-sm">${fmt(r.tokens_out)}</td></tr>`)}`);
  }
  // Operator attention (sd:11193): one headline line; questions and rulings per day closed under it.
  const hours = h => h == null ? '—' : `${h.toFixed(1)} h`;
  function asks() {
    const A = DOC?.asks;
    if (!A || A.error) { $('ask-line').textContent = `Operator attention not read: ${A ? A.error : 'the Metrics document did not arrive'}`; put($('ask-body'), html``); return; }
    // sd:14378: the median per answerer, those with an answer only.
    const who = Object.entries({ dashboard: 'on Decide', session: 'by you in a session', agent: 'by an agent' })
      .filter(([k]) => A.by?.[k]?.answered).map(([k, label]) => `${label} ${hours(A.by[k].hours)}`).join(', ');
    const wait = A.answered ? `, answered in a median ${hours(A.hours)}${who ? ` (${who})` : ''}` : ', none answered yet';
    const reversed = A.rulings ? `; ${pct(A.share)} of ${plural(A.rulings, 'lead ruling')} reversed` : '; no lead ruling';
    $('ask-line').textContent = `${plural(A.questions, 'question')} to you in ${A.days} days${A.questions ? wait : ''}${reversed}.`;
    put($('ask-body'), html`${A.per_day.map(d => html`<tr><td class="what">${d.day}</td><td class="num">${String(d.questions)}</td><td class="num">${hours(d.hours)}</td><td class="num hide-sm">${String(d.rulings)}</td><td class="num hide-sm">${String(d.reversed)}</td></tr>`)}`);
  }
  // Reviewer accuracy (sd:11190): one headline line, the per-reviewer table closed under it.
  function accuracy() {
    const A = DOC?.accuracy;
    if (!A || A.error) { $('acc-line').textContent = `Reviewer accuracy not read: ${A ? A.error : 'the Metrics document did not arrive'}`; put($('acc-body'), html``); return; }
    const T = A.total;
    $('acc-line').textContent = T.total ? `${pct(T.fixed / T.total)} of ${plural(T.total, 'blocking finding')} fixed, ${pct(T.rejected / T.total)} rejected, in 30 days.`
      : 'No blocking finding in 30 days.';
    put($('acc-body'), html`${A.reviewers.map(r => html`<tr><td class="what">${r.reviewer}</td><td class="num">${String(r.fixed)}</td><td class="num">${String(r.rejected)}</td><td class="num hide-sm">${String(r.filed)}</td><td class="num hide-sm">${String(r.open)}</td><td class="num">${pct(r.fixed / r.total)}</td></tr>`)}`);
  }
  // Phases (sd:11155): one stacked bar per bundle the lane delivered in the window, longest first, under a median bar
  // set apart; a share strip and the median end-to-end time above, the exact numbers in the table below. A phase whose
  // edge is not on record draws no segment and reads -, never a zero. The review-and-fix segment splits by round into
  // full-gate lane rounds (the whole prepare of the claim that failed the gate; no gate-only time is on record) and review-only rounds; it is the one strong hue, the other phases muted neutrals.
  const PH = [{ id: 'queue', label: 'Queue wait' }, { id: 'build', label: 'Build' }, { id: 'gated', label: 'Review and fix: full-gate lane rounds' },
    { id: 'review', label: 'Review and fix: review-only rounds' }, { id: 'wait', label: 'Lane wait' }, { id: 'tripped', label: 'Lane breaker hold' }, { id: 'prepare', label: 'Lane prepare' },
    { id: 'post', label: 'Post-merge' }];
  const phm = s => s == null ? '-' : s < 5940 ? `${(s / 60).toFixed(s < 600 ? 1 : 0)} min` : `${(s / 3600).toFixed(1)} h`;
  // The segments of one bar, in phase order: each phase on record; review and fix as its gate part, then the rest.
  const segs = (p, gated) => PH.map(x => {
    const g = p.review == null ? null : Math.min(gated || 0, p.review);
    const secs = x.id === 'gated' ? g : x.id === 'review' ? (p.review == null ? null : p.review - g) : p[x.id];
    return { ...x, secs };
  }).filter(x => x.secs != null && x.secs > 0);
  const roundsText = r => `${plural(r.runs, 'build run')}, ${r.blocking} blocking, ${r.clean} clean, ${r.lane} lane`;
  function phases() {
    const P = DOC?.phases;
    $('ph-say').textContent = '';
    if (!P || P.error) { const why = unknownBlock(P ? P.error : 'the Metrics document did not arrive');
      put($('ph-summary'), why); put($('ph-chart'), html``); put($('ph-body'), html``); $('ph-note').textContent = ''; return; }
    const since = zoned(P.since);
    const unbuilt = P.unbuilt ? `${plural(P.unbuilt, 'landed item')} with no build run ${P.unbuilt === 1 ? 'is' : 'are'} not listed.` : '';
    const pending = P.pending ? `${plural(P.pending, 'bundle')} merged with ${P.pending === 1 ? 'its' : 'their'} delivery pending ${P.pending === 1 ? 'is' : 'are'} not listed.` : '';
    if (!P.rows.length) { put($('ph-summary'), html`<p class="why">No bundle landed since ${since}.</p>`); put($('ph-chart'), html``); put($('ph-body'), html``); $('ph-note').textContent = [unbuilt, pending].filter(Boolean).join(' '); return; }
    // The share strip: each phase's part of all the time recorded, one 100% bar, every part named in words.
    const shares = PH.map(x => ({ ...x, part: x.id === 'gated' ? P.gated_share : x.id === 'review' ? (P.share.review == null ? null : P.share.review - (P.gated_share || 0)) : P.share[x.id] }))
      .filter(x => x.part != null && x.part > 0);
    let at = 0;
    const strip = html`<svg class="ph-strip" viewBox="0 0 1000 1" preserveAspectRatio="none" aria-hidden="true">${shares.map(x => { const w = x.part * 1000, r = html`<rect class="ph-${x.id}" x="${at.toFixed(2)}" width="${w.toFixed(2)}" height="1"/>`; at += w; return r; })}</svg>`;
    put($('ph-summary'), html`<p class="ph-total"><b>${phm(P.median_total)}</b> median end to end · ${plural(P.rows.length, 'bundle')} since ${since}</p>${strip}
      <ul class="legend ph-legend" aria-label="Share of all time by phase">${PH.map(x => { const f = shares.find(y => y.id === x.id);
        return html`<li><i class="ph-${x.id}"></i>${x.label} <b>${f ? `${Math.round(f.part * 100)}%` : '-'}</b></li>`; })}</ul>`);
    // The bars share one axis: the longest bar, median included, is the full width.
    const medianSegs = segs(P.median, P.median_gated);
    const bars = P.rows.map(r => ({ r, s: segs(r.phases, r.gated) }));
    const sum = s => s.reduce((n, x) => n + x.secs, 0);
    const max = Math.max(1, sum(medianSegs), ...bars.map(b => sum(b.s)));
    const say = (who, x, r) => `${who} · ${x.label} · ${phm(x.secs)}${r && x.id === 'review' || r && x.id === 'gated' ? ` · ${roundsText(r.rounds)}` : ''}`;
    const svg = (s, who, r) => { let x0 = 0;
      return html`<svg class="ph-track" viewBox="0 0 1000 1" preserveAspectRatio="none" aria-hidden="true">${s.map(x => { const w = x.secs / max * 1000;
        const rect = html`<rect class="ph-${x.id}" data-say="${say(who, x, r)}" x="${x0.toFixed(2)}" width="${w.toFixed(2)}" height="1"><title>${say(who, x, r)}</title></rect>`; x0 += w; return rect; })}</svg>`; };
    const label = (who, s, r) => `${who}: ${s.map(x => `${x.label} ${phm(x.secs)}`).join(', ')}${r ? `; ${roundsText(r.rounds)}; ${plural(r.prepares, 'prepare')}` : ''}`;
    const title = r => r.items.map(i => `sd:${i.item}`).join(' + ');
    put($('ph-chart'), html`<li class="ph-median"><div class="pbar" role="img" tabindex="0" data-say="${label('Median', medianSegs)}" aria-label="${label('Median', medianSegs)}"><span class="k">Median<small>each phase's own</small></span>${svg(medianSegs, 'Median')}<span class="v">${phm(sum(medianSegs))}</span></div></li>
      ${bars.map(({ r, s }) => html`<li><a class="pbar" href="${window.shell.itemHref(r.lead)}" data-lead="${String(r.lead)}" data-say="${label(title(r), s, r)}" aria-label="${label(`${title(r)} ${r.items[0].title}`, s, r)}"><span class="k">${title(r)}<small>${r.items[0].title}</small></span>${svg(s, title(r), r)}<span class="v">${phm(sum(s))}</span></a></li>`)}`);
    const cell = (v, cls = '') => html`<td class="num${cls}">${phm(v)}</td>`;
    const M = P.median;
    put($('ph-body'), html`<tr class="total"><td class="what">Median of ${plural(P.rows.length, 'bundle')}</td>${cell(M.queue)}${cell(M.build)}${cell(M.review)}${cell(P.median_gated, ' hide-sm')}${cell(M.wait)}${cell(M.tripped, ' hide-sm')}${cell(M.prepare)}${cell(M.post, ' hide-sm')}${cell(P.median_total)}<td class="num hide-sm"></td><td class="num hide-sm"></td></tr>
      ${P.rows.map(r => html`<tr><td class="what"><a href="${window.shell.itemHref(r.lead)}">${title(r)}</a><small>${r.repo} · ${r.items[0].title}</small></td>${cell(r.phases.queue)}${cell(r.phases.build)}${cell(r.phases.review)}${cell(r.gated, ' hide-sm')}${cell(r.phases.wait)}${cell(r.phases.tripped, ' hide-sm')}${cell(r.phases.prepare)}${cell(r.phases.post, ' hide-sm')}${cell(r.total)}<td class="num hide-sm" title="${roundsText(r.rounds)}">${String(r.rounds.blocking + r.rounds.clean + r.rounds.lane)}</td><td class="num hide-sm">${String(r.prepares)}</td></tr>`)}`);
    $('ph-note').textContent = ['A bundle counts once, under its first item. - means an edge of that phase is not on record.', unbuilt, pending].filter(Boolean).join(' ');
  }
  function months() {
    const sm = DOC?.ranged?.spend;
    $('months-block').hidden = !sm;
    if (!sm) return;
    if (sm.error) { put($('months-head'), html``); put($('months-body'), html`<tr><td>${unknownBlock(sm.error)}</td></tr>`); $('months-note').textContent = ''; return; }
    // A run row may name no bill (a start session's): its dollars are their own column, shown when a month holds one.
    const loose = sm.months.some(m => m.unbilled != null), cols = sm.bills.length + 1 + (loose ? 1 : 0);
    put($('months-head'), html`<tr><th scope="col">Month</th><th scope="col" class="num">Total</th>${sm.bills.map(b => html`<th scope="col" class="num">${b.name}</th>`)}${loose ? html`<th scope="col" class="num">no bill</th>` : ''}</tr>`);
    put($('months-body'), html`${sm.months.map(m => row(`mo:${m.month}`, html`<td class="what"><button type="button">${m.month}</button>${m.month === DOC.usage?.month ? html`<small>to date</small>` : ''}</td>${m.rows
      ? html`<td class="num">${money(m.spent)}</td>${sm.bills.map(b => html`<td class="num">${windowed(b) && !m.bills[b.name] ? '▨ window' : money(m.bills[b.name])}</td>`)}${loose ? html`<td class="num">${money(m.unbilled)}</td>` : ''}`
      : html`<td class="why" colspan="${cols}">no rows</td>`}`))}`);
    const read = sm.months.filter(m => m.rows), empty = sm.months.length - read.length;
    $('months-note').textContent = `Total ${money(read.reduce((n, m) => n + m.spent, 0))} over ${span()}${empty ? `; ${plural(empty, 'month')} with no ledger row` : ''}. ▨ marks a bill that spends a vendor window, not a zero.`;
  }
  // sd:9318: until the first read answers, each chart section says it is reading in its own slot, not a head over
  // empty space; draw() empties the slots, whatever the read gave.
  const SLOTS = ['bills', 'windows', 'burns', 'trends', 'model'];
  const slots = s => SLOTS.forEach(k => window.shell.state(s && { ...s, text: `Reading ${s.what}.`, source: '/api/metrics' }, `state-${k}`));
  // sd:11196: the Spend and Delivery flow groups' headline lines, each over the details it heads. A part that did
  // not read names its reason on its line, never a zero.
  const notRead = (what, x) => `${what} not read: ${x ? x.error : 'the Metrics document did not arrive'}`;
  function lines() {
    const u = DOC?.usage;
    // the fullest 7-day window, as the lamps read it (trend.window)
    const top = u && !u.error && !u.meter_error ? u.meter.filter(m => m.window_minutes === DOC.trend?.window)
      .sort((a, b) => b.used_percent - a.used_percent)[0] : null;
    $('spend-line').textContent = !u || u.error ? notRead('Spend', u)
      : `${money(u.spent)} spent in ${u.month} on ${plural(u.bills.length, 'bill')}, ${money(u.held)} held${top ? `; ${top.provider} ${Math.round(top.used_percent)}% of its 7-day window used` : ''}.`;
    const sc = part('scorecard');
    $('sc-line').textContent = !sc || sc.error ? notRead('Providers', sc)
      : `${plural(sc.rows.length, 'provider')}: ${plural(sc.rows.reduce((n, r) => n + r.passes, 0), 'pass', 'passes')}, ${sc.rows.reduce((n, r) => n + r.fallthrough, 0)} skipped, ${span()}.`;
    const nums = DOC?.numbers;
    $('week-line').textContent = !nums || nums.error ? notRead('The week', nums)
      : nums.rows.length ? `The week: ${nums.rows.slice(0, 3).map(n => `${n.label} ${numText(n)}`).join(' · ')}.` : 'The week: no number read.';
    const P = DOC?.phases;
    $('ph-line').textContent = !P || P.error ? notRead('Time per phase', P)
      : P.rows.length ? `${plural(P.rows.length, 'bundle')} delivered, ${phm(P.median_total)} median end to end.` : 'No bundle delivered in the window.';
    const c = part('ci'), T = DOC?.lanes;
    const runs = c && !c.error ? c.repos.reduce((n, r) => n + r.passed + r.gate, 0) : 0;
    const passed = c && !c.error ? c.repos.reduce((n, r) => n + r.passed, 0) : 0;
    const waits = T && !T.error ? T.lanes.filter(l => !l.times.error && l.times.entries && l.times.wait != null).map(l => l.times.wait) : [];
    // A lane or pull request that did not read is named, never folded into 'none' (lane review of sd:11196).
    const unreadLanes = T && !T.error ? T.lanes.filter(l => l.times.error).length : 0;
    // An unread lane entry is named too, never 'no gate run' (lane review of sd:11731).
    const unreadCi = c && !c.error ? c.unreadable || 0 : 0;
    const ciUnread = unreadCi ? `${runs ? '' : `CI ${within(c)}: `}${plural(unreadCi, 'lane entry', 'lane entries')} not read` : '';
    $('lane-line').textContent = [!c || c.error ? notRead('CI', c) : [runs ? `CI ${rate(passed / runs)} of ${plural(runs, 'gate run')} passed ${within(c)}` : unreadCi ? '' : `CI: no gate run ${within(c)}`, ciUnread].filter(Boolean).join(', '),
      !T || T.error ? notRead('Lane times', T) : [waits.length ? `slowest lane median wait ${mins(Math.max(...waits))}` : unreadLanes ? '' : 'no lane entry in 7 days',
        unreadLanes ? `${plural(unreadLanes, 'lane')} not read` : ''].filter(Boolean).join(', ')].join('; ') + '.';
    const R = DOC?.prs, A = DOC?.age;
    const open = A && !A.error ? A.buckets.reduce((n, b) => n + b.ready_to_send + b.other, 0) : 0;
    const ready = A && !A.error ? A.buckets.reduce((n, b) => n + b.ready_to_send, 0) : 0;
    const unsure = R && !R.error && R.unknown.length ? `${plural(R.unknown.length, 'pull request')} not known whether yours` : '';
    $('pr-line').textContent = [!R || R.error ? notRead('PR waits', R) : [R.items ? `${plural(R.open, 'pull request')} open, ${dur(R.on_you)} on you` : unsure ? '' : 'No pull request of yours has a lane note', unsure].filter(Boolean).join(', '),
      !A || A.error ? notRead('Age', A) : `${plural(open, 'open item')}, ${ready} ready to send`].join('; ') + '.';
  }
  function draw() {
    slots(null);
    lines();
    lamps(); spend(); months(); trends(); tables(); age();
    models();
    plugins();
    ci();
    laneTimes();
    prWaits();
    reviews();
    repoRounds();
    shares();
    fixes();
    costs();
    asks();
    accuracy();
    areas();
    waste();
    phases();
    const o = DOC?.observed;
    put($('observed'), !DOC ? html`` : o.error ? unknownBlock(o.error) : html`<p class="foot-note">Observed ${zoned(o.since)} → ${zoned(o.until)}: ${plural(o.recorded_requests, 'request')} recorded, ${plural(o.lead_review_passes, 'lead review pass', 'lead review passes')}, ${plural(o.lane_review_passes, 'lane review pass', 'lane review passes')}, ${plural(o.delivered_items, 'item')} delivered. <button class="linkbtn" type="button" data-ev="observed">Details</button></p>`);
  }

  // ---------- Details ----------
  function show(id, open) {
    const e = EV[id]; if (!e) return;
    selected = id;
    document.querySelectorAll('[data-ev]').forEach(el => { if (el.matches('.hbar')) el.setAttribute('aria-pressed', el.dataset.ev === id ? 'true' : 'false'); if (el.matches('tr')) el.setAttribute('aria-selected', el.dataset.ev === id ? 'true' : 'false'); });
    const C = window.shell.commands;
    C.select(id);
    const act = C.bar(id);
    put($('details'), html`<p class="kind">${e.s ? html`<span class="g-${e.s}" aria-hidden="true">${G[e.s]}</span> ` : ''}${e.kind}</p><h2>${e.title}</h2>
      <dl>${e.facts.map(([k, v]) => html`<dt>${k}</dt><dd>${v}</dd>`)}</dl>${e.note ? html`<p class="note">${e.note}</p>` : ''}
      ${e.open ? html`<p><a class="open-link" href="${e.open[0]}">${e.open[1]}</a></p>` : ''}
      ${String(act) ? html`<h3>Act</h3>${SAID && SAID.id === id ? html`<p class="note" data-said="${SAID.kind}">${SAID.kind === 'unknown' ? html`<span class="g-unknown" aria-hidden="true">▨</span> ` : ''}${SAID.text}</p>` : ''}${act}` : ''}
      <h3>Same reading from the CLI</h3><div class="cli"><code>${e.cli}</code></div>`);
    window.shell.suggest([`Why is ${e.title} where it is?`, 'What changed against last week?', 'Which of these needs me today?']);
    if (open) window.shell.openPane('tab-details');
  }

  // ---------- Writes ----------
  // One write: post, then read again. Landed: reread, and a toast with Undo when the command has an inverse. A 400 or 409
  // wrote nothing (server.action_route; queue_screen.py has the same contract): load again and say so. Anything else (a
  // 503, a refused session, no answer) may follow a landed write: load again and say the outcome is not known.
  const said = (id, kind, text) => { SAID = { id, kind, text }; if (selected === id && mine()) show(id, false); };
  function write(o, what, path, body, inverse) {
    const S = window.shell;
    S.post(path, body).then(answer => {
      reader.reread().then(() => said(o.id, 'landed', `${what}.`));
      S.toast(`${what} · ${o.label}`, inverse ? () => inverse(answer).then(() => reader.reread()).then(() => { said(o.id, 'landed', `${what} undone.`); S.toast(`${what} undone · ${o.label}`); },
        e => failed(o, e, `${what} not undone`, `the undo landed on ${o.label}`)) : undefined);
    }, e => failed(o, e, 'not changed', `${o.label} changed`));
    return null;
  }
  function failed(o, e, refusal, landed) {
    const refused = e.status === 400 || e.status === 409, why = e.message.replace(/\.$/, '');
    const text = refused ? `${o.label} ${refusal}: ${why}. Nothing was written.`
      : `Not known whether ${landed}: ${why}. Metrics was read again; check it before you act again.`;
    reader.load().then(() => said(o.id, refused ? 'refused' : 'unknown', text));
    window.shell.toast(text);
    return null;
  }
  // The cap field: none clears; a decimal goes as a number; anything else goes as typed, and the library refuses it (400).
  const capOf = typed => /^none$/i.test(typed) ? null : /^[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?$/.test(typed) && Number.isFinite(Number(typed)) ? Number(typed) : typed;
  function cap(o, v) {
    const path = '/api/metrics/cap', bill = o.bill, before = o.control.cap_usd_month;
    const to = o.control.write === 'clear' ? null : capOf((v && v.cap) || '');
    // A legacy clear has no inverse: set_cap refuses a cap on a bill a start entry is billed to.
    return write(o, to == null ? 'Cap cleared' : `Cap set to ${typeof to === 'number' ? money(to) : to}`, path, { bill, revision: o.revision, cap_usd_month: to },
      o.control.write === 'set' ? answer => window.shell.post(path, { bill, revision: answer.revision, cap_usd_month: before }) : null);
  }
  // sd:16028: a reviewer's accepted over raised blocking findings, by severity; '' with no ruled finding.
  const precision = name => (DOC?.accuracy?.precision?.[name] || []).map(s => `${s.severity} ${s.accepted}/${s.raised} (${pct(s.accepted / s.raised)})`).join(', ');
  function precisionHelp() {
    if (!DOC.accuracy || DOC.accuracy.error) return ' Reviewer accuracy was not read.';
    const ruled = DOC.controls.providers.map(p => p.name).filter(precision).map(n => `${n} ${precision(n)}`);
    return ruled.length ? ` Blocking findings accepted of raised, 30 days: ${ruled.join('; ')}.` : '';
  }
  // Configure's fields: blank keeps the current value, which the placeholder shows.
  const names = typed => typed.split(',').map(n => n.trim()).filter(Boolean);
  function configureFields() {
    const c = DOC?.controls; if (!c || c.error) return [];
    return [{ name: 'enabled', label: 'Enabled providers, comma-separated', placeholder: c.providers.filter(p => p.enabled).map(p => p.name).join(', '), help: `Blank keeps them. Known: ${c.providers.map(p => p.name).join(', ')}.` },
      ...['author', 'reviewer', 'fallback'].map(role => ({ name: role, label: `Automatic ${role} order, first choice first`, placeholder: (c.orders[role] || []).join(', '), help: `Blank keeps it.${role === 'reviewer' ? precisionHelp() : ''}` }))];
  }
  function configure(o, v = {}) {
    const c = DOC.controls, known = c.providers.map(p => p.name);
    const before = { enabled: Object.fromEntries(c.providers.map(p => [p.name, p.enabled])), orders: c.orders };
    const on = v.enabled ? names(v.enabled) : null, unknown = on ? on.filter(n => !known.includes(n)) : [];
    if (unknown.length) { const text = `${o.label} not changed: no provider ${unknown.join(', ')}; the registry names ${known.join(', ')}.`; said(o.id, 'refused', text); window.shell.toast(text); return null; }
    const enabled = on ? Object.fromEntries(known.map(n => [n, on.includes(n)])) : before.enabled;
    // sd:12212: the fallback order (Scoring's Suggest labels) rides along; an older server's read has none to send.
    const orders = { author: v.author ? names(v.author) : c.orders.author, reviewer: v.reviewer ? names(v.reviewer) : c.orders.reviewer,
      ...(v.fallback ? { fallback: names(v.fallback) } : c.orders.fallback ? { fallback: c.orders.fallback } : {}) };
    return write(o, 'Providers configured', '/api/metrics/providers', { revision: o.revision, enabled, orders },
      answer => window.shell.post('/api/metrics/providers', { revision: answer.revision, ...before }));
  }

  function ranges() {
    put($('range'), window.shell.list.range('range', ['24h', '7d', '30d', '6mo'], range, RANGE_OFF));
    put($('ph-window'), window.shell.list.range('window', ['today', '7d', '30d'], phWindow));
  }

  // ---------- Reader (read.js) ----------
  // settled.js's view stands on this page too: while it shows, Details and the selection are its own.
  const mine = () => window.shell.view.current() !== 'settled';
  let reader = null;
  const load = () => { if (!DOC) slots({ kind: 'loading', what: 'the Metrics readings' }); return reader.load(); };
  // Read again (sd:5638): the shell's head button reads the Metrics readings again.
  window.PAGE_AGAIN = { title: 'Read the Metrics readings again', run: load };
  const spec = {
    source: () => `/api/metrics${query().length ? `?${query().map(([k, v]) => `${k}=${v}`).join('&')}` : ''}`, what: 'the Metrics readings',
    adopt: doc => {
      DOC = doc; evidence(); CELLS = readCells(); attention();
      document.body.dataset.observed = doc.read;
      const parts = [...['usage', 'trend', 'numbers', 'scorecard', 'plugins', 'age', 'observed', 'controls', 'ci', 'lanes', 'prs', 'reviews', 'rounds', 'fixes', 'costs', 'asks', 'accuracy', 'areas', 'repeats', 'merges', 'phases', 'waste'].map(k => [k, doc[k]]),
        ...(doc.usage.models ? [['models', doc.usage.models]] : []),
        ...(doc.ranged ? ['spend', 'scorecard', 'ci'].map(k => [`6mo ${k}`, doc.ranged[k]]) : [])];
      const failed = parts.filter(([, p]) => p.error || p.stale);
      FIRST = CELLS.find(c => c.state === 'warning' || c.state === 'caution')?.ev || Object.keys(EV).find(k => k.startsWith('win:')) || null;
      put($('subhead'), html`Spend against budget, the week, providers, CI and the month's usage · read <time class="rel" datetime="${doc.read}"></time>`);
      return { objects: Object.entries(EV).map(([id, e]) => ({ ...e, id, type: e.type || 'reading', label: e.label || e.title })),
        state: failed.length ? { kind: 'partial', text: `${failed.map(([k, p]) => `${k}: ${p.error || `stale since ${hhmm(p.observed)}: ${p.stale}`}`).join(' · ')}. The other readings are current.`, source: spec.source() } : null };
    },
    clear: () => {
      DOC = null; EV = {}; CELLS = []; FIRST = null;
      delete document.body.dataset.observed;
      put($('subhead'), html`The Metrics readings could not be read.`);
      window.shell.attention({ state: 'unknown', n: 0, what: 'Metrics not read' });
    },
    draw, active: mine,
    current: () => selected,
    first: () => FIRST,
    select: (id, opened) => show(id, opened),
    unselect: () => { selected = null; put($('details'), html`<p class="why">${DOC ? 'Select a cell, bar or row to see its evidence.' : 'Nothing is selected: the Metrics readings could not be read.'}</p>`); },
  };

  window.PAGE_COMMANDS = [
    { label: 'Read Metrics again', icon: 'rotate-ccw', run: () => load() },
  ];
  window.PAGE_LIST = { rows: () => document.querySelectorAll('.tbl tbody tr[data-id]'), current: () => selected, select: id => show(id, false), when: mine };

  document.addEventListener('DOMContentLoaded', () => {
    const S = window.shell, C = S.commands;
    // sd:14215: every read of the Metrics document says so, whoever asks (Read again and its r key, the palette, a
    // write's reread, a new window, range or month), so a panel that reads its own document reads with it (lane-runs.js).
    let away = false;
    document.addEventListener('shell:view', () => {
      if (!mine()) { away = true; return; }
      if (!away) return;
      away = false;
      const id = EV[selected] ? selected : FIRST;
      if (EV[id]) show(id); else { C.select(null); spec.unselect(); }
    });
    const reads = S.read(spec), told = how => (...a) => { document.dispatchEvent(new CustomEvent('metrics:read')); return reads[how](...a); };
    reader = { load: told('load'), reread: told('reread') };
    // ---------- Commands (products/system/commands.md) ----------
    // Metrics' two write homes (sd:3387). Each posts its route with the revision this page
    // read, and settles itself: write() toasts what landed with its Undo, and says in Details when the outcome is unknown.
    const offWhy = o => !o.control ? (DOC?.controls?.error ? `the provider registry was not read: ${DOC.controls.error}` : 'not in the provider registry')
      : o.revision ? true : 'the page holds no registry revision';
    C.register(
      { id: 'providers.configure', on: 'provider', label: 'Configure', does: 'Saves the enabled providers and role orders; Undo restores the old ones.', key: 'f', icon: 'settings', risk: 'undo', executes: true, primary: () => true,
        when: offWhy, fields: configureFields, consequence: () => 'Saves the enabled choices and both automatic role orders together, as the registry reads them now.',
        cli: () => 'sd providers configure --file CONFIG.json', run: (o, v) => configure(o, v) },
      { id: 'bill.cap', on: 'bill', label: 'Cap', does: o => o.control?.write === 'clear' ? 'Clears the legacy cap on this bill; this cannot be undone.' : 'Sets a monthly cap on this bill; Undo restores the old cap.', key: 'p', risk: 'undo', executes: true, primary: () => true,
        when: o => { const w = offWhy(o); return w !== true ? w : o.control.write ? true : o.control.why; },
        fields: o => o.control?.write === 'set' ? [{ name: 'cap', label: 'New cap, USD a month', required: true, placeholder: o.control.cap_usd_month == null ? 'none' : String(o.control.cap_usd_month),
          help: `Now ${o.control.cap_usd_month == null ? 'no cap' : money(o.control.cap_usd_month)}. Type none to clear it.` }] : [],
        askFirst: true, consequence: o => o.control?.write === 'clear' ? `Clears the legacy cap on ${o.bill}: ${o.control.why}.` : `The ledger refuses a reservation past the cap on ${o.bill} this month.`,
        cli: o => `no CLI: sd has no verb for bill caps (bill.cap_usd_month, ${o.bill}${o.cap == null ? '' : `, now ${money(o.cap)}`})`,
        run: (o, v) => cap(o, v) },
    );
    document.addEventListener('click', e => {
      if (e.target.closest?.('.rowact')) return;
      const repo = e.target.closest?.('#prs-body tr.repo'); // sd:8084: as Today > Queue's repo rows
      if (repo && !e.target.closest('a')) { prOpen = prOpen === repo.dataset.repo ? null : repo.dataset.repo; prWaits(); return; }
      const el = e.target.closest?.('[data-ev]'); if (!el) return;
      if (el.dataset.view) S.view.show(el.dataset.view);
      // sd:11196: a lamp's panel sits in a closed <details>; showing its reading opens it.
      const cell = el.dataset.cell && CELLS.find(c => c.id === el.dataset.cell);
      const fold = cell && $(cell.panel || 'spend')?.closest?.('details'); if (fold) fold.open = true;
      if (el.dataset.ev) show(el.dataset.ev, true);
    });
    // A chart point is the page's own control: its keys stop at the trends block, so the shell's Enter (shell:open) does not also run.
    $('trends').addEventListener('keydown', e => {
      const el = e.target.closest?.('svg [data-ev]'); if (el && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); e.stopPropagation(); show(el.dataset.ev, true); }
    });
    // Phases (sd:11155): a window reads the page again; a segment or bar under the pointer or focus says itself.
    $('snapshot-save').addEventListener('click', saveSnapshot);
    $('ph-window').addEventListener('change', e => { const P = { window: phWindow };
      S.list.pickChange(e, P, () => { phWindow = P.window; S.url(query()); ranges(); load(); }); });
    const phSay = e => { const el = e.target.closest?.('[data-say]'); if (el) $('ph-say').textContent = el.dataset.say; };
    $('ph-chart').addEventListener('mouseover', phSay);
    $('ph-chart').addEventListener('focusin', phSay);
    $('range').addEventListener('change', e => { const P = { range };
      S.list.pickChange(e, P, () => { range = P.range; S.url(query()); ranges(); load(); }); });
    // The month picker (pack sd:7524): a month reads that month; a cleared one reads this one again.
    $('month').addEventListener('change', e => {
      const v = /^[0-9]{4}-(0[1-9]|1[0-2])$/.test(e.target.value) ? e.target.value : '';
      if (v === month) return;
      month = v; S.url(query()); load();
    });
    // sd:9318: an empty month field draws the browser's blank mask; it names this month until the read names its own.
    $('month').value = month || new Date().toISOString().slice(0, 7);
    ranges();
    document.addEventListener('shell:open', e => { if (EV[e.detail]) show(e.detail, true); });
    load();
  });
})();
window.PAGE_KEYS = [['↵', 'On a trend point: show it in Details']];
