// Briefs (sd:2112): the design source's products/system/designs/v2/briefs.js at b2b8c2b, ported. Each change from the reference
// is marked "build:". The rows are /api/briefs (briefs_screen.py): the routine briefs the workflow database holds (sd:3459), never
// sample data. Read opens a brief's item page, which renders its Markdown. The design reads brief mail; no mail reader exists, so
// unread state, follow-up flags and the watchdog's failures are left out, and the Missed lamp is unknown with the document's
// reason. The one write is Make task, which opens the shell's capture form; the form files it with POST /api/items.
const { html, put, plural, cells } = window.markup;
// sd:11229: the rail counts the new briefs (the document's attention); unknown until the first read.
window.PAGE_ATTENTION = { state: 'unknown', n: 0, what: 'briefs not read' };
window.PAGE_COMMANDS = [];
// The list and Topics are the shell's views (shell.js, view:start). The cadence strip is Jobs' Cadence view (cadence.js). The Range dropdown leads the filter row.
// system sd:5778: Topics is the second view, one row per research topic (briefs_screen.topics).
window.PAGE_AREAS = 'list';
window.PAGE_VIEWS = [{ id: 'list', label: 'Briefs', key: 'b' }, { id: 'topics', label: 'Topics' }];
// The shell's Shapeshift bar (sd:5539) filters the list through shell:filter.
window.PAGE_FILTER = { list: 'subject, source and first lines' };
addEventListener('DOMContentLoaded', () => {
  const shell = window.shell, C = shell.commands;
  const I = n => html`<svg class="i" aria-hidden="true"><use href="#i-${n}"/></svg>`;
  // build: capture files through the shell's default capture (sd:3520): POST /api/items, as Today and Tasks do.

  // ---------- Data (build) ----------
  // BRIEFS: { id (the stem), item, subj, src, series, day, at (null when not known), words, lead }. READ: when the server read them.
  // TOPICS: briefs_screen.topics, { state, reason, rows: [{ item, title, slug, stage, memory, memory_lines, sources }] }.
  let BRIEFS = [], SOURCES = [], READ = null, READER = null, WATCH = '', LOADED = false, TOPICS = null;
  const DAY_MS = 864e5;
  const RANGES = { '24h': 1, '7d': 7, '30d': 30 };
  // build: the reference had one fixed week of sample mail; the range here is the last 1, 7 or 30 days before the read.
  let range = '7d';
  const days = () => { const end = Date.parse((READ || new Date().toISOString()).slice(0, 10) + 'T00:00:00Z');
    return Array.from({ length: RANGES[range] }, (_, i) => new Date(end - (RANGES[range] - 1 - i) * DAY_MS).toISOString().slice(0, 10)); };
  let DAYS = [];
  const inRange = b => b.day >= DAYS[0] && b.day <= DAYS[DAYS.length - 1];
  const { dayLabel } = window.briefDetails;
  const hhmm = iso => iso ? iso.slice(11, 16) : '–';
  const ago = iso => { const m = Math.round((Date.parse(READ) - Date.parse(iso)) / 60000); return m < 60 ? `${Math.max(m, 0)}m ago` : m < 2880 ? `${Math.round(m / 60)}h ago` : `${Math.round(m / 1440)}d ago`; };

  // ---------- State (mirrored in the URL) ----------
  // build: no kind or follow-up filter; no reader gives either.
  // sd:11229: `fresh` keeps the new briefs only (?new=1, Today's link).
  const F = { src: new Set(), day: '', q: '', fresh: false };
  let page = 1, size = 50, selected = null;
  function readURL() {
    const p = new URLSearchParams(location.search);
    // A source is the free end of a file name and may hold a comma, so each one is its own `src` (review 39d6c524a35c).
    p.getAll('src').filter(Boolean).forEach(v => F.src.add(v));
    F.day = /^\d{4}-\d{2}-\d{2}$/.test(p.get('day') || '') ? p.get('day') : ''; F.q = p.get('q') || ''; F.fresh = p.get('new') === '1';
    range = RANGES[p.get('range')] ? p.get('range') : '7d';
    page = Math.max(1, Math.floor(+p.get('page')) || 1); size = [25, 50, 100, 200].includes(+p.get('size')) ? +p.get('size') : 50;
  }
  function writeURL() {
    const q = [...F.src].map(s => ['src', s]);
    if (F.day) q.push(['day', F.day]);
    if (F.q) q.push(['q', F.q]);
    if (F.fresh) q.push(['new', '1']);
    if (range !== '7d') q.push(['range', range]);
    if (page > 1) q.push(['page', String(page)]);
    if (size !== 50) q.push(['size', String(size)]);
    shell.url(q); // pairs, so a source repeats; the shell keeps ?row=
  }
  const active = () => F.src.size + (F.day ? 1 : 0) + (F.q ? 1 : 0) + (F.fresh ? 1 : 0);
  const match = b => shell.view.inArea(b) && fits(b);
  const fits = b => inRange(b) && (!F.fresh || b.new) && (!F.src.size || F.src.has(b.src)) && (!F.day || b.day === F.day) &&
    (!F.q || `${b.subj} ${b.src} ${b.lead}`.toLowerCase().includes(F.q.toLowerCase()));
  const ranged = () => BRIEFS.filter(inRange);

  // ---------- Annunciator ----------
  // build: three lamps. The reference's follow-up, quiet-days and Slack lamps read mail and the watchdog's digest; no reader
  // supplies either here. Missed is unknown with the reason, never a count.
  // A capped read holds the newest rows only, so a count reaching past its oldest day is a floor, not a total.
  // The reader says capped only when it cut rows; a skipped row is not a cut, so total > shown does not decide it.
  const capped = () => !!READER && !!READER.capped;
  const oldest = () => BRIEFS.reduce((m, b) => b.day < m ? b.day : m, '9999-12-31');
  function renderAnnunciator() {
    const n = ranged().length, srcs = new Set(ranged().map(b => b.src)).size;
    // No read behind the lamp is unknown, never ok: a refused or failed read is not zero briefs.
    const got = !!READER && READER.state !== 'error', floor = capped() && BRIEFS.length && oldest() >= DAYS[0];
    const count = got ? html`<span class="ph">${floor ? 'at least ' : ''}<b>${n}</b> in ${range === '24h' ? '24 hours' : `${RANGES[range]} days`}</span> · <span class="ph">${plural(srcs, 'source')}</span>` : html`<span class="ph"><b>not read</b></span>`;
    const read = READ ? html`<span class="ph"><b>${hhmm(READ)}</b> UTC</span> · <span class="ph">${dayLabel(READ.slice(0, 10))}</span>` : html`<span class="ph"><b>not yet</b></span>`;
    put(document.getElementById('annunciator'), cells([
      { state: got ? 'ok' : 'unknown', label: 'Briefs', mark: I('inbox'), val: count },
      { state: 'unknown', attrs: html` title="${WATCH}"`, label: 'Missed', mark: I('siren'), val: html`<span class="ph"><b>unknown</b></span> · <span class="ph">no watchdog reader</span>` },
    ]));
  }

  // ---------- Range ----------
  const RANGE = document.getElementById('range');
  const renderRange = () => put(RANGE, shell.list.range('range', Object.keys(RANGES), range));
  RANGE.addEventListener('change', e => { const P = { range }; shell.list.pickChange(e, P, () => {
    range = P.range; DAYS = days(); if (F.day && !DAYS.includes(F.day)) F.day = ''; page = 1; renderRange(); update();
  }); });

  // ---------- Topics (system sd:5778) ----------
  // A brief names its signal topics only once pack sd:5798 copies them into its record (`topics`, else null). A brief with
  // null is not recorded, never quiet: with none recorded, every topic's signal says so instead of a count.
  function renderTopics() {
    // A failed brief read says nothing about the briefs' records: signal is not read. A range whose briefs record no topics
    // is not recorded, though an older brief does; a count of none needs every brief in the range to record its topics.
    const rows = TOPICS?.state === 'read' ? TOPICS.rows : [], recorded = BRIEFS.filter(b => Array.isArray(b.topics));
    const unread = !READER || READER.state === 'error';
    const unrecorded = ranged().filter(b => !Array.isArray(b.topics)).length;
    const lines = (n, none, one, many) => n === null || n === undefined ? html`<span class="u">no ${none} section</span>` : n ? plural(n, one) : many;
    put(document.getElementById('topic-rows'), html`${rows.map(t => {
      const mine = recorded.filter(b => t.slug && b.topics.includes(t.slug));
      const last = mine.reduce((m, b) => b.day > m ? b.day : m, ''), on = new Set(mine.filter(inRange).map(b => b.day)).size;
      const days = on ? plural(on, 'day') : unrecorded ? html`<span class="u">not recorded</span>` : `none in ${range === '24h' ? '24 hours' : `${RANGES[range]} days`}`;
      const signal = unread ? html`<td class="u">not read</td><td class="u">not read</td>`
        : recorded.length ? html`<td>${last ? html`<time datetime="${last}">${last.slice(5)}</time>` : 'none read'}</td><td>${days}</td>`
        : html`<td class="u">not recorded</td><td class="u">not recorded</td>`;
      return html`<tr data-topic="${t.title}"><td class="what"><a href="${shell.itemHref(t.item)}">${t.title}</a></td><td>${t.slug || '–'}</td><td>${t.stage || '–'}</td>${signal}<td>${t.memory || (t.memory_lines === 0 ? 'empty' : lines(t.memory_lines, 'Memory'))}${t.memory_lines > 1 ? html`<small>${plural(t.memory_lines, 'line')}</small>` : ''}</td><td class="r">${lines(t.sources, 'Sources', 'source', 'empty')}</td><td class="act">${C.rowActions(`topic:${t.item}`)}</td></tr>`;
    })}`);
    const note = TOPICS?.state === 'error' ? `The topics were not read: ${TOPICS.reason}. Reload retries it.`
      : !TOPICS ? '' : !rows.length ? 'The workflow database holds no topic row.'
      : unread ? 'Signal was not read: the briefs were not read. Reload retries it.'
      : !recorded.length ? 'No brief records its signal topics yet (pack sd:5798), so signal is not recorded, never quiet.'
      : unrecorded ? `${plural(unrecorded, 'brief')} in range ${unrecorded === 1 ? 'records' : 'record'} no signal topics; ${unrecorded === 1 ? 'it counts' : 'they count'} as not recorded, never as quiet.` : '';
    put(document.getElementById('topic-note'), html`${note}`);
    shell.view.count('topics', rows.filter(t => t.stage !== 'retired').length);  // sd:8018: open topics only
  }

  // ---------- Filters ----------
  // build (sd:5158): Source is a dropdown of checkboxes, so any sources at once, and Day a select of the days with a brief;
  // both are shell.list.pick. sd:5463: Activity's bar (shell.list.fbar): the picked sources and the query as removable
  // tokens, then Clear all; the count sits once, on the title line.
  function renderFilters() {
    const L = shell.list, all = ranged();
    const busy = DAYS.slice().reverse().filter(d => all.some(b => b.day === d));
    put(document.getElementById('filters'), L.fbar(html`${L.pick('src', 'Source', SOURCES.map(s => [s, s, all.filter(b => b.src === s).length]), F.src, { multi: true })}${
      L.pick('day', 'Day', busy.map(d => [d, dayLabel(d), all.filter(b => b.day === d).length]), F.day, { all: 'Any day' })}${
      F.fresh ? L.tok('new', '', 'New') : ''}${[...F.src].map(s => L.tok('src', s, s))}${F.q ? L.tok('q', '', `“${F.q}”`) : ''}`, { clear: active() }));
  }
  document.getElementById('filters').addEventListener('change', e => shell.list.pickChange(e, F, () => { page = 1; update(); }));
  document.getElementById('filters').addEventListener('click', e => {
    if (e.target.closest('[data-fclear]')) return clearAll();
    const u = e.target.closest('[data-f]'); if (!u) return;
    const { f: k, v } = u.dataset;
    if (k === 'src') F.src.delete(v);
    if (k === 'day') F.day = '';
    if (k === 'new') F.fresh = false;
    if (k === 'q') { F.q = ''; shell.filter(''); }
    page = 1; update();
  });
  function clearAll() { F.src.clear(); F.day = ''; F.q = ''; F.fresh = false; shell.filter(''); page = 1; update(); }

  document.addEventListener('shell:view', () => { page = 1; if (LOADED) update(); });

  // ---------- Ledger ----------
  const tbody = document.getElementById('rows');
  function renderRows() {
    // sd:11229: the new briefs lead, each group newest first.
    const all = BRIEFS.filter(match).sort((a, b) => b.new - a.new);
    const pages = Math.max(1, Math.ceil(all.length / size)); page = Math.min(page, pages);
    const rows = all.slice((page - 1) * size, page * size);
    let lastDay = '';
    // sd:11229: a new brief's mark is New, its read mark is on its row; no reader says which wants a follow-up.
    put(tbody, html`${rows.map(b => {
      const head = b.day !== lastDay ? html`<tr class="day" aria-hidden="true"><td colspan="5">${dayLabel(b.day)}</td></tr>` : ''; lastDay = b.day;
      return html`${head}<tr data-id="${b.id}" aria-selected="${String(b.id === selected)}">
        <td class="g">${b.new ? html`<span class="new-mark">New</span>` : html`<span class="sr">brief</span>`}</td>
        <td class="what"><button type="button">${b.subj}<small>${b.lead}</small></button></td>
        <td class="src">${b.src}</td>
        <td class="at">${b.at ? html`<time datetime="${b.at}" title="${ago(b.at)}">${b.day.slice(5)} ${hhmm(b.at)}</time>` : html`<span title="time not known: the note changed after its day">${b.day.slice(5)} –</span>`}</td>
        <td class="act">${window.commands.published(b.pub)}${C.rowActions(b.id)}</td></tr>`;
    })}`);
    const empty = document.getElementById('empty');
    empty.hidden = !LOADED || !!all.length;
    // One delegated listener: an onclick= attribute in markup is inline script under the dashboard CSP.
    empty.onclick ??= e => { if (e.target.closest('[data-act="clear"]')) clearAll(); };
    put(empty, html`${all.length || !LOADED ? html`` : active() ? html`No brief matches these filters.${F.q ? ' Press → in the search box to capture it as a task instead.' : ''} <button class="linkbtn" type="button" data-act="clear">Clear all</button>` : html`No brief in this range.`}`);
    const a = all.length ? (page - 1) * size + 1 : 0, z = Math.min(page * size, all.length);
    put(document.getElementById('pager'), html`<span>${a}–${z} of ${all.length}</span>
      <div class="chips" role="group" aria-label="Page">${page > 1 ? html`<button class="chip" type="button" data-p="${page - 1}">${I('chevron-left')}Previous</button>` : ''}${page < pages ? html`<button class="chip" type="button" data-p="${page + 1}">Next${I('chevron-right')}</button>` : ''}</div>
      <div class="chips" role="group" aria-label="Rows per page">${[25, 50, 100, 200].map(n => html`<button class="chip" type="button" data-size="${n}" aria-pressed="${String(n === size)}">${n}</button>`)}</div>`);
    const fresh = all.filter(b => b.new).length;  // the briefs on screen: Mark all read marks these alone
    put(document.getElementById('tally'), html`<span>${plural(new Set(ranged().map(b => b.src)).size, 'source')}</span>${fresh
      ? html` · <span>${fresh} new</span> <button class="linkbtn" type="button" data-act="read-all">Mark all read</button>` : ''}`);
    // What each destination icon's fill says, the legend Documents draws too (sd:5731).
    put(document.getElementById('list-help'), shell.list.help('', window.commands.pubLegend()));
    shell.view.split('list', BRIEFS.filter(fits));
    document.getElementById('sub').textContent = READER ? (capped() ? `newest ${plural(READER.shown, 'brief')} read` : `All read${READER.skipped ? `, ${READER.skipped} skipped` : ''}`) : 'Reading the briefs…';
  }
  document.getElementById('pager').addEventListener('click', e => {
    const c = e.target.closest('.chip'); if (!c) return;
    if (c.dataset.p) page = +c.dataset.p;
    if (c.dataset.size) { size = +c.dataset.size; page = 1; }
    update();
  });
  // sd:11229: Mark all read marks every new brief the filters show, in one write; the page reads again after it.
  // Lane review of sd:11216: a brief another source or date filter hides stays new.
  document.getElementById('tally').addEventListener('click', e => {
    if (!e.target.closest('[data-act="read-all"]')) return;
    // Each brief goes with the sha256 its row was read at: one that grew since stays new (`changed`), and the toast says so.
    const items = BRIEFS.filter(b => b.new && match(b)).map(b => ({ item: b.item, sha256: b.sha256 })); if (!items.length) return;
    shell.post('/api/briefs/read', { items }).then(out => briefs.reread().then(() => {
      const grew = (out?.changed || []).length, read = items.length - grew;
      shell.toast(`Read · ${plural(read, 'brief')}${grew ? `; ${plural(grew, 'brief')} grew since this page read them and stay new` : ''}`);
    }), err => shell.toast(`Not marked read: ${err.message}`));
  });
  tbody.addEventListener('click', e => { if (e.target.closest('.rowact')) return; const tr = e.target.closest('tr[data-id]'); if (tr) select(tr.dataset.id, true); });

  function draw() { renderAnnunciator(); renderTopics(); renderFilters(); renderRows(); writeURL(); }
  // A filter that matches nothing leaves no brief in Details and no command armed; the first match comes back with it.
  function update() {
    draw(); if (!LOADED) return;
    const hit = BRIEFS.find(match);
    if (!hit) { C.select(null); unselect(); } else if (!selected) select(hit.id, false);
  }

  // ---------- Details ----------
  const details = document.getElementById('details');
  // sd:5620: a brief's Details and commands are brief-details.js's, which the HOA and Home pages' Briefs views draw too.
  const brief = window.briefDetails.attach({ details, reread: () => briefs.reread(), read: () => READ, watch: () => WATCH });
  function show(id) {
    const b = BRIEFS.find(r => r.id === id); if (!b) return false;
    tbody.querySelectorAll('tr[data-id]').forEach(tr => tr.setAttribute('aria-selected', tr.dataset.id === id));
    brief.show(b);
    return true;
  }
  function unselect() { selected = null; brief.forget(); put(details, html`<p class="why">Select a brief to see it.</p>`); }
  function select(id, open) { if (!show(id)) return; selected = id; if (open) shell.openPane('tab-details'); }

  document.addEventListener('publish:run', e => { if (selected === e.detail.key) show(selected); });
  document.addEventListener('adversarial:run', e => { const b = BRIEFS.find(r => r.id === selected); if (b && e.detail.key === `brief:${b.item}`) show(b.id); });

  document.addEventListener('shell:open', e => { if (BRIEFS.some(b => b.id === e.detail)) select(e.detail, true); });

  // ---------- Shapeshift bar (the shell's, sd:5539) ----------
  document.addEventListener('shell:filter', e => { const q = e.detail.q.toLowerCase(); if (q !== F.q) { F.q = q; page = 1; update(); } });
  // The shell walks these rows on j / k and clears the filter on Esc.
  window.PAGE_LIST = { rows: () => tbody.querySelectorAll('tr[data-id]'), current: () => selected, select: id => select(id, false), clear: () => !!active() && (clearAll(), true) };

  // ---------- Start (build: read /api/briefs through shell.read, then draw) ----------
  // The reader (read.js, sd:2418) holds the guards: of overlapping reads only the newest draws, a brief the
  // read no longer lists runs no command, and a selection whose brief is gone moves to the first shown brief or clears.
  // sd:6703: Add topic files a candidate; Remove retires a topic (the brief routines read active ones only), Restore
  // brings a retired one back as a candidate, and Delete removes its row for good. Each runs through /api/actions/run and reads the page again.
  const shq = v => `'${String(v ?? '').replace(/'/g, "'\\''")}'`;
  const ranAgain = (o, action, ids) => window.commands.runAction(o, action, ids).then(said => briefs.reread().then(() => said));
  C.register(
    { id: 'topic.add', on: 'topic list', label: 'Add topic', does: 'Files a candidate topic; you activate it in Tasks.', key: 'a', icon: 'plus', risk: 'safe', executes: true,
      fields: () => [{ name: 'title', label: 'Title', required: true, help: 'Its slug is the title in lower case, words joined by hyphens.' }],
      consequence: () => 'This adds a candidate topic. The brief routines read it once you make it active.',
      cli: (o, v) => `sd store add sdw.topic ${shq(v?.title || 'TITLE')}`, sends: () => 'POST /api/actions/run {action: topic.add, title}',
      run: (o, v) => ranAgain(o, 'topic.add', { title: v?.title || '' }) },
    { id: 'topic.remove', on: 'topic', label: 'Remove', does: 'Retires the topic: no brief routine reads it; its Memory and Sources stay.', key: 'm', risk: 'confirm', executes: true,
      when: o => o.stage !== 'retired' || 'retired already', consequence: o => `This moves ${o.label} to retired. The brief routines read it no more; its Memory and Sources stay, and Delete removes it for good.`,
      cli: o => `no sd verb: the dashboard moves #${o.item} to retired, as Tasks moves it`, sends: o => `POST /api/actions/run {action: topic.remove, item: ${o.item}}`,
      run: o => ranAgain(o, 'topic.remove', { item: o.item }) },
    { id: 'topic.delete', on: 'topic', label: 'Delete', does: 'Deletes the topic\'s row for good, with its Memory and Sources.', key: 'x', risk: 'confirm', executes: true,
      consequence: o => `This deletes ${o.label} (#${o.item}) for good: its body, its Memory and its Sources are lost. A backup and a removal record are made first. Remove keeps them.`,
      cli: o => `sd db item remove ${o.item} --who dashboard --reason ${shq(`Deleted on the dashboard: sdw.topic ${o.label}`)}`, sends: o => `POST /api/actions/run {action: topic.delete, item: ${o.item}}`,
      run: o => ranAgain(o, 'topic.delete', { item: o.item }) },
    { id: 'topic.restore', on: 'topic', label: 'Restore', does: 'Brings a retired topic back as a candidate; you activate it in Tasks.', key: 'e', risk: 'confirm', executes: true,
      when: o => o.stage === 'retired' || `${o.stage || 'no stage'}: Restore brings back a retired topic`, consequence: o => `This moves ${o.label} from retired to candidate. The brief routines read it once you make it active.`,
      cli: o => `no sd verb: the dashboard moves #${o.item} to candidate, as Tasks moves it`, sends: o => `POST /api/actions/run {action: topic.restore, item: ${o.item}}`,
      run: o => ranAgain(o, 'topic.restore', { item: o.item }) });
  const briefs = shell.read({
    source: '/api/briefs', what: 'the briefs',
    adopt: doc => {
      window.PAGE_ATTENTION = doc.attention || { state: 'unknown', n: 0, what: 'briefs not read' }; shell.attention?.(window.PAGE_ATTENTION);
      READ = doc.read; READER = doc.reader || { state: 'error', reason: 'no reader in the answer', total: 0, shown: 0 };
      WATCH = doc.watchdog?.available ? 'read' : (doc.watchdog?.reason || 'no watchdog reader');
      TOPICS = doc.topics || { state: 'error', reason: 'no topics in the answer', rows: [] };
      BRIEFS = READER.state === 'error' ? [] : (doc.briefs || []);
      SOURCES = [...new Set(BRIEFS.map(b => b.src))].sort((a, b) => a.localeCompare(b));
      // sd:15969: a pick or a link may name a source as it was before or after the read folded it (briefs_screen._fold), so it
      // resolves through the filed series. One this read does not hold stays picked and matches nothing: dropped, it was no
      // filter, and Mark all read reached every new brief.
      F.src = new Set([...F.src].map(s => SOURCES.includes(s) ? s : BRIEFS.find(b => b.series === s || b.series?.split(', ', 1)[0] === s)?.src ?? s));
      DAYS = days(); LOADED = true;
      const source = READER.source || '/api/briefs';
      const state = READER.state === 'error' ? { kind: 'error', text: `The briefs were not read: ${READER.reason}. Reload retries it.`, source }
        : !BRIEFS.length ? { kind: 'empty', title: 'No briefs', text: 'The workflow database holds no routine brief. A scheduled job or a session files one with sd reports brief add; it shows here at its next read.', source }
        : READER.skipped || capped() ? { kind: 'partial', text: [READER.skipped ? `${plural(READER.skipped, 'row')} skipped: not a brief.` : '', capped() ? `Showing the newest ${READER.shown}; older briefs are in the database. Counts before ${oldest().slice(5)} are not read.` : ''].filter(Boolean).join(' '), source }
        : null;
      const topics = TOPICS.rows.map(t => ({ id: `topic:${t.item}`, type: 'topic', label: t.title, item: t.item, stage: t.stage }));
      return { objects: [...BRIEFS.map(window.briefDetails.object), ...topics, { id: 'topics', type: 'topic list', label: 'Topics' }], state };
    },
    // Nothing from the last read stays on screen: rows and the observed time.
    clear: err => { READ = null; READER = { state: 'error', reason: err.message, total: 0, shown: 0 }; BRIEFS = [];
      TOPICS = { state: 'error', reason: err.message, rows: [] }; SOURCES = []; LOADED = true; },
    draw: () => { renderRange(); draw(); },
    current: () => selected,
    first: () => BRIEFS.find(match)?.id,
    select,
    // No current brief: nothing from an earlier read stays selected, and Details offers no command on it.
    unselect,
  });
  readURL();
  briefs.load();
  // Read again (sd:5638): the shell's head button reads the briefs again; sd:6697 dropped the Observed lamp.
  window.PAGE_AGAIN = { title: 'Read the briefs again', run: () => briefs.load() };
});
