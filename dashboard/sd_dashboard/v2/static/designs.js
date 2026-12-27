// ---------- Page script: data, render, Details, commands. Read design.md § Page contract and § Commands. ----------
// Designs (sd:2126). Built from the design source's products/system/designs/pages/designs.js at 2729265.
// build: the ledger comes from /api/designs through shell.read, not from data/designs-data.js; links open UP + <path>.
// build (sd:3447): Hide and Unhide post /api/designs/view, the workflow database's view state that Documents' Hide writes.
// A hidden row leaves the ledger, its lamps and the badge. Open | Hidden in the filter bar (sd:5753, sd:6701) lists
// the hidden rows alone, kept as ?hidden=1; an older ?hidden=all lands on Open. An older ?show=hidden, ?f=hidden or #view=hidden link (Hidden was a view, sd:5064)
// lands on it. The lamps count the rows the ledger draws, and a lamp narrows them further. An unread store hides nothing and
// turns both commands off with its reason. One view, so the tab carries the ledger's count (sd:5524), as on Documents.
window.PAGE_AREAS = 'pages';
window.PAGE_VIEWS = [{ id: 'pages', label: 'Pages' }];
{
  const p = new URLSearchParams(location.search);
  if (p.get('show') === 'hidden' || p.get('f') === 'hidden' || location.hash === '#view=hidden') {
    p.delete('show'); if (p.get('f') === 'hidden') p.delete('f'); p.set('hidden', '1');
    try { history.replaceState(history.state, '', `${location.pathname}?${p}`); } catch (_) {}
  }
}
const { html, put, cells } = window.markup;
const I = (n, cls = '') => html`<svg class="i ${cls}" aria-hidden="true"><use href="#i-${n}"/></svg>`;
const GLYPH = { warning: '■', caution: '▲', queued: '◌', ok: '●', unknown: '▨' };
const DAY = 864e5;
// build: the tab serves the checkout root under the read's `served` address, /designs/<token>/ (sd:15861), so a page and its
// screenshots sit at UP + <path>. The token is new with each start and no other address answers.
let UP = '/designs/';
let D = null, READ = 0, ROWS = [], PRODUCTS = [], STORE = '';

// Rows: one per page, plus one per product that has a brief and no page (the classic tab lists nothing for it).
const shotStale = p => (p.shotStale || []).length;
function rowsOf(doc) {
  return [
    ...doc.pages.map(p => {
      // Caution is what a commit or a retake clears. A retake records the inputs hash again, so it clears a stale shot even
      // when it draws the same pixels.
      const why = p.dirty ? 'uncommitted change in the working tree' : !p.shots.length ? 'no screenshot'
        : shotStale(p) ? `stale screenshot: ${p.shotStale.map(f => f.split('/').pop()).join(', ')}` : '';
      return { ...p, hidden: !!p.hidden, id: p.path, type: 'page', local: p.path.slice(`products/${p.product}/`.length), state: why ? 'caution' : 'ok', why };
    }),
    ...doc.products.filter(pr => !pr.pages).map(pr => ({ id: `product:${pr.name}`, type: 'brief', hidden: !!pr.hidden, product: pr.name, local: pr.brief.split('/').pop() || '(no brief)',
      kind: 'brief only', state: 'queued', why: 'a brief and no page yet', changed: '', shots: [], dirty: false })),
  ];
}
// tip (sd:5287): the lamp's hover and focus text, what it counts and from where.
const FILTERS = {
  recent:  { lbl: 'Changed 7 d', icon: 'git-branch', test: r => r.changed && READ - Date.parse(r.changed) < 7 * DAY, tip: 'Pages changed in the last 7 days.' },
  stale:   { lbl: 'Shot stale', icon: 'eye', test: r => r.type === 'page' && !!shotStale(r), warn: true, tip: 'Pages whose page or a file it loads changed after the screenshot. Source: the screenshots\' recorded inputs.' },
  noshot:  { lbl: 'No screenshot', icon: 'eye-off', test: r => r.type === 'page' && !r.shots.length, warn: true, tip: 'Pages with no screenshot in the checkout. Source: the ui-design checkout.' },
  dirty:   { lbl: 'Uncommitted', icon: 'pen-line', test: r => r.dirty, warn: true, tip: 'Pages with changes not yet committed.' },
  brief:   { lbl: 'Brief only', icon: 'file-text', test: r => r.type === 'brief', tip: 'Products with a design brief and no drawn page. Source: the ui-design checkout\'s products folder.' },
};
// sd:7361: the Open lamp is no predicate. It counts the rows the filter bar's Open shows and, pressed, sets that same Open.
const OPEN = { lbl: 'Open', icon: 'inbox', tip: 'Rows you have not hidden. Press it to list them.' };
const shown = r => window.shell.aside.shows(F.hidden, r.hidden);
const tbody = document.getElementById('rows'), details = document.getElementById('details');
let selected = null, F = { f: '', q: '', state: '', product: '', age: '', hidden: 'open' };
let pickedIds = new Set();
// sd:7361: Changed Any | 7 d | 30 d in the filter bar, in days over the last commit, measured from the reading as the
// Changed 7 d lamp is. A row with no commit (a brief) has no age, so a set age leaves it out. F.age is '' for Any.
const AGES = [['', 'Any'], ['7', '7 d'], ['30', '30 d']];
const aged = r => !F.age || (!!r.changed && READ - Date.parse(r.changed) < F.age * DAY);
const match = r => shell.view.inArea({ area: areaOf(r) }) && fits(r);
const areaOf = r => D?.products.find(p => p.name === r.product)?.area;
document.addEventListener('shell:view', () => { L.page = 1; if (D) update(); });
const fits = r => shown(r) && (!F.f || FILTERS[F.f].test(r)) && (!F.state || r.state === F.state) && (!F.product || r.product === F.product) && aged(r)
  && (!F.q || `${r.path || ''} ${r.title || ''} ${r.subject || ''} ${r.kind} ${r.product}`.toLowerCase().includes(F.q));
const narrowed = () => !!(F.f || F.q || F.state || F.product || F.age), active = () => narrowed() || F.hidden !== 'open';
// Order: product, then the header's column (sd:3455) inside it. Page, the default, is the design's order: the drawn pages
// before the skeleton and captures, then path; it also breaks a tie in the other columns.
const KIND = { 'v2 mockup': 0, 'v1 mockup': 1, design: 2, final: 0, reference: 3, skeleton: 4, 'brief only': 5 };
const RANK = { warning: 0, caution: 1, unknown: 2, queued: 3, ok: 4 };
const BY = {
  s: (a, b) => RANK[a.state] - RANK[b.state],
  page: (a, b) => (KIND[a.kind] ?? 9) - (KIND[b.kind] ?? 9) || a.local.localeCompare(b.local),
  at: (a, b) => (Date.parse(a.changed) || 0) - (Date.parse(b.changed) || 0),
};
const LIST = { sort: 'page', dir: 1, size: 50 }, L = { ...LIST, page: 1 };
const COLS = [['s', html`<span class="sr">State</span>`, 'g'], ['page', 'Page'], ['at', 'Changed', 'r'], [null, html`<span class="sr">Actions</span>`, 'act']];
const ranked = () => ROWS.filter(match).sort((a, b) => PRODUCTS.indexOf(a.product) - PRODUCTS.indexOf(b.product) || BY[L.sort](a, b) * L.dir || BY.page(a, b));
// Details times are cells too (design.md, Page contract): the shell fills the text and the exact local and UTC title.
const T = iso => iso ? html`<time class="rel" datetime="${iso}" data-long></time>` : '—';

function renderAnnunciator() {
  // No "all pages" lamp: the head counts the pages and a pressed lamp, pressed again, clears its filter. Open, below, is the
  // nearest thing (sd:7361): it is the filter bar's Open | Hidden, so it counts the rows not hidden, follows F.hidden, not F.f,
  // and has no clearing press, Open being the default. The other lamps count the rows the current view shows.
  const n = k => ROWS.filter(r => shown(r) && FILTERS[k].test(r)).length;
  const cell = (k, spec, state, pressed, val) => ({ button: true, state, pressed, attrs: html` data-filter="${k}"`, label: spec.lbl, tip: spec.tip,
    mark: state === 'caution' ? html`<span class="g-caution" aria-hidden="true">▲</span>` : I(spec.icon), val });
  const open = ROWS.filter(r => !r.hidden).length;
  put(document.getElementById('annunciator'), cells([
    cell('open', OPEN, 'ok', F.hidden === 'open', html`<b>${open}</b> ${markup.plural.word(open, 'row')}`),
    ...Object.keys(FILTERS).map(k => { const c = n(k); return cell(k, FILTERS[k], FILTERS[k].warn && c ? 'caution' : 'ok', F.f === k, html`<b>${c}</b> ${markup.plural.word(c, k === 'brief' ? 'product' : 'page')}`); })]));
}
function renderRows() {
  const rows = ranked();
  let last = '';
  put(document.getElementById('rows-head'), shell.list.sortHead(COLS, L));
  put(tbody, html`${rows.map(r => {
    const pr = D.products.find(p => p.name === r.product);
    const head = r.product !== last ? html`<tr class="prod" aria-hidden="true"><td colspan="4">${r.product}<span class="n">${markup.plural(pr.pages, 'page')}</span></td></tr>` : ''; last = r.product;
    const slash = r.local.lastIndexOf('/');
    const name = slash < 0 ? r.local : html`<span class="dir">${r.local.slice(0, slash + 1)}</span>${r.local.slice(slash + 1)}`;
    const sub = r.type === 'page' ? [r.kind, r.why || markup.plural(r.shots.length, 'screenshot'), r.subject].filter(Boolean).join(' · ') : `brief only · ${r.why}`;
    return html`${head}<tr data-id="${r.id}"${r.changed ? html` data-changed="${r.changed}"` : ''} aria-selected="${String(r.id === selected)}"${pickedIds.has(r.id) ? html` data-picked` : ''}>
    <td class="g"><span class="g-${r.state}" aria-hidden="true">${GLYPH[r.state]}</span><span class="sr">${r.state}</span></td>
    <td class="what"><button type="button" data-open="${r.id}"><span class="sr">${r.product}: </span>${name}<small>${sub}</small></button></td>
    <td class="at">${r.changed ? html`<time class="rel" datetime="${r.changed}"></time>` : '—'}</td>
    <td class="act">${shell.commands.rowActions(r.id, { icons: true })}</td></tr>`;
  })}`);
  const empty = document.getElementById('empty');
  empty.hidden = rows.length > 0; empty.textContent = F.hidden === 'aside' && !narrowed() ? `Nothing is hidden. ${STORE ? `${STORE}.` : 'Hide a row from its actions or Details.'}` : active() ? 'No page matches this filter. Clear it to see all pages.' : `No design pages found in ${D.root}/products.`;
  const pages = ROWS.filter(r => r.type === 'page').length;
  // The Pages tab carries the rows the ledger draws (sd:5524).
  shell.view.split('pages', ROWS.filter(fits).map(r => ({ area: areaOf(r) })));
  renderFilters();
  document.getElementById('sub').textContent = `${pages} pages in ${PRODUCTS.length} products`;
  document.getElementById('src').textContent = `${D.root} at ${D.head || 'no commit'}`;
}
// The filter bar (sd:5463), Activity's layout from shell.list: the state as a segment with its counts, the product as a
// pick, Open | Hidden with its counts at the left (sd:5753, sd:6701), a pressed lamp and the query as removable tokens, then Clear
// all. A lamp already filters by kind, so it has no chip.
const STATES = [['caution', 'needs a look'], ['ok', 'ok'], ['queued', 'brief only']];
function renderFilters() {
  const n = (k, v) => ROWS.filter(r => shown(r) && r[k] === v).length, list = shell.list;
  put(document.getElementById('filters'), list.fbar(html`${window.shell.aside.seg('hidden', 'Hidden', F.hidden, { open: ROWS.filter(r => !r.hidden).length, aside: ROWS.filter(r => r.hidden).length })}
    ${list.fseg('state', 'State', STATES.map(([s, w]) => ({ v: s, pressed: F.state === s, title: `${w}: ${n('state', s)}`,
    label: html`<span class="g-${s}" aria-hidden="true">${GLYPH[s]}</span><span class="n">${String(n('state', s))}</span><span class="sr"> ${w}</span>` })))}
    ${list.fseg('age', 'Changed', AGES.map(([v, w]) => ({ v, pressed: F.age === v, title: v ? `Changed in the last ${v} days` : 'Changed at any time', label: w })))}
    ${list.pick('product', 'Product', PRODUCTS.map(p => [p, p, n('product', p)]), F.product, { all: 'All products' })}
    ${F.f ? list.tok('f', F.f, FILTERS[F.f].lbl) : ''}${F.age ? list.tok('age', '', `Changed ${F.age} d`) : ''}${F.q ? list.tok('q', '', `“${F.q}”`) : ''}`, { clear: active() }));
}
function show(id) {
  const r = ROWS.find(x => x.id === id); if (!r) return;
  const pr = D.products.find(p => p.name === r.product);
  if (r.type === 'brief') {
    put(details, html`<p class="kind"><span class="g-queued" aria-hidden="true">◌</span> Product · brief only</p>
      <h2>${r.product}</h2>
      <dl><dt>Brief</dt><dd>${pr.brief || 'none'}</dd><dt>Status</dt><dd>${pr.status.replace(/`/g, '') || 'no Status line'}</dd><dt>Pages</dt><dd>0</dd></dl>
      <p class="why">The brief exists and no page is drawn yet. The classic tab lists no section for a product without a page, so this row is the only place it shows.</p>
      <h3>Act</h3>${shell.commands.bar(id)}
      ${pr.briefText ? html`<h3>Brief</h3><pre class="brief">${pr.briefText}</pre>${pr.briefCut ? html`<p class="why">The brief is longer than this. The rest is in ${pr.brief}.</p>` : ''}` : ''}`);
    shell.suggest([`What should the first ${r.product} page be?`, `Summarise the ${r.product} brief.`]);
  } else {
    const shot = r.shots.find(s => /1440/.test(s)) || r.shots[0];
    put(details, html`<p class="kind"><span class="g-${r.state}" aria-hidden="true">${GLYPH[r.state]}</span> Page · ${r.kind}</p>
      <h2>${r.local}</h2>
      <dl><dt>Product</dt><dd>${r.product}</dd><dt>Title</dt><dd>${r.title || '—'}</dd>
        <dt>Changed</dt><dd>${T(r.changed)} · ${r.sha || 'never committed'}</dd><dt>Commit</dt><dd>${r.subject || '—'}</dd>
        <dt>Size</dt><dd>${(r.bytes / 1024).toFixed(1)} KB</dd>
        <dt>Screenshots</dt><dd>${r.shots.length ? html`${r.shots.length}${shotStale(r) ? `, ${shotStale(r)} stale` : ', current'} · oldest ${T(r.shotChanged)} · ${r.shotSha || 'never committed'} (${(r.shotOldest || r.shots[0]).split('/').pop()})` : 'none'}</dd>
        <dt>Working tree</dt><dd>${r.dirty ? 'uncommitted change' : 'clean'}</dd></dl>
      ${r.why ? html`<p class="why">${r.why[0].toUpperCase() + r.why.slice(1) + '. '}${shotStale(r) && !r.dirty ? 'The page or a file it loads changed after that capture, so the picture may not match it. A retake clears it.' : ''}</p>` : ''}
      ${shot ? html`<figure class="shot"><img src="${UP + shot}" alt="Screenshot of ${r.local}" loading="lazy" width="${(r.shotSize?.[shot] || [1440])[0]}" height="${(r.shotSize?.[shot] || [0, 1000])[1]}"><figcaption>${shot.split('/').pop()} · ${T(r.shotTimes?.[shot])}</figcaption></figure>` : ''}
      <h3>Act</h3>${shell.commands.bar(id)}`);
    shell.suggest([`What changed in ${r.local} in ${r.sha || 'the working tree'}?`, 'Which pages need a new screenshot?']);
  }
  shell.commands.select(id);
  details.toggleAttribute('data-swap', true); requestAnimationFrame(() => details.removeAttribute('data-swap'));
}
function select(id, open) {
  selected = id; tbody.querySelectorAll('tr[data-id]').forEach(tr => tr.setAttribute('aria-selected', tr.dataset.id === id)); show(id);
  if (open) shell.openPane('tab-details');
}
function clearSelection() {
  selected = null; shell.commands.select(null);
  put(details, html`<p class="why">No row selected · no page is visible under this filter.</p>`);
}
// The selection stays if its row is visible, moves to the first visible row otherwise, and clears when none is (shell.reconcile).
function reconcile() {
  const was = selected;
  const id = shell.reconcile({ rows: tbody.querySelectorAll('tr[data-id]'), current: selected, select: id => select(id, false), clear: clearSelection });
  if (id && id === was) show(id);
}
// One name per filter (review 2026-09-29, item 18): the lamp and the palette entry both read FILTERS[k].lbl.
// The sort joins the filter in the URL when it is not the default, as shell.list.listQuery writes it.
function writeFilter() {
  const sort = L.sort !== LIST.sort || L.dir !== LIST.dir ? { sort: L.sort, dir: L.dir > 0 ? 'asc' : 'desc' } : {};
  shell.url({ ...(F.f && { f: F.f }), ...(F.state && { state: F.state }), ...(F.age && { age: F.age }), ...(F.product && { product: F.product }), ...(F.hidden !== 'open' && { hidden: window.shell.aside.param(F.hidden) }), ...(qText && { q: qText }), ...sort });
}
function update() {
  if (!D) return;
  renderAnnunciator(); renderRows(); reconcile();
}

// Commands (commands.md). sd:6678: Open as drawn is a command, so a row shows its icon and Details its button.
// History and Retake left the row menu with sd:5530; Read brief shows the brief.
// sd:5457: Hide or Unhide is every row's act. Read brief is not the row's act: the row's name opens the same Details.
const NO_CLI = 'no CLI: view state; the dashboard writes it (POST /api/designs/view)';
const view = (o, hidden) => shell.post('/api/designs/view', { id: o.id, hidden }).then(v => reading.reread().then(() => v));
// One Hide and one Unhide for each row type, a page and a brief-only product; the row shows the one that is on.
const hiding = on => [
  { id: 'design.hide', on, label: 'Hide', does: 'Hides this row from the list; Undo shows it again.', key: 'h', icon: 'eye-off', risk: 'undo', bulk: true, primary: () => true, when: o => o.hidden ? 'already hidden' : STORE || true,
    cli: () => NO_CLI, run: o => view(o, true).then(() => `Hidden: ${o.label}. Hidden lists it.`), undo: o => view(o, false) },
  { id: 'design.unhide', on, label: 'Unhide', does: 'Shows this row in the list again; Undo hides it.', key: 'h', icon: 'eye', risk: 'undo', bulk: true, primary: () => true, when: o => !o.hidden ? 'not hidden' : STORE || true,
    cli: () => NO_CLI, run: o => view(o, false).then(() => `Unhidden: ${o.label}`), undo: o => view(o, true) },
];
function registerCommands() {
  const C = shell.commands, REPO = () => D?.root || '~/repos/ui-design';
  C.register(
    // build: the brief's text comes in the ledger (designs.BRIEF_CHARS); Details shows it, the tab serving no Markdown.
    { id: 'design.brief', on: 'brief', label: 'Read brief', does: 'Shows the product\'s design brief in Details.', key: 'b', icon: 'file-text', risk: 'safe', executes: false,
      when: o => !!o.brief || 'this product has no brief', cli: o => `less ${REPO()}/${o.brief}`, run: o => { select(o.id, true); return `Brief of ${o.product} shown in Details`; } },
    { id: 'design.open', on: 'page', label: 'Open as drawn', does: 'Opens the drawn page in a new tab.', key: 'o', icon: 'arrow-up-right', risk: 'safe',
      secret: true, cli: o => `open ${location.origin}${UP + o.path}`, run: o => { window.open(UP + o.path, '_blank', 'noopener'); return `Opened in a new tab · ${o.label}`; } },
    ...hiding('page'), ...hiding('brief'),
  );
}
document.addEventListener('shell:open', e => { if (ROWS.some(r => r.id === e.detail)) select(e.detail, true); });
document.addEventListener('shell:picked', e => { pickedIds = new Set(e.detail); tbody.querySelectorAll('tr[data-id]').forEach(tr => tr.toggleAttribute('data-picked', pickedIds.has(tr.dataset.id))); });
let reading = null;
document.addEventListener('click', e => {
  const open = e.target.closest?.('tbody [data-open]'); if (open) { if (ROWS.some(r => r.id === open.dataset.open)) select(open.dataset.open, true); return; }
  const cell = e.target.closest?.('.annunciator .cell'); if (cell) {
    const k = cell.dataset.filter;
    if (k === 'open') F.hidden = 'open'; else F.f = F.f === k ? '' : k;
    writeFilter(); update(); return;
  }
  const tr = e.target.closest?.('tr[data-id]'); if (tr && !e.target.closest('button, a, time')) select(tr.dataset.id, false);
});
// The text filter is the shell's Shapeshift bar (sd:5539); ?q= keeps its words as typed.
const bar = document.getElementById('filters');
let qText = '';
bar.addEventListener('change', e => shell.list.pickChange(e, F, () => { writeFilter(); update(); }));
bar.addEventListener('click', e => {
  const b = e.target.closest('[data-fclear], [data-f], [data-aside]'); if (!b) return;
  if (b.dataset.fclear != null) Object.assign(F, { f: '', q: '', state: '', product: '', age: '', hidden: 'open' });
  else if (b.dataset.aside === 'hidden') F.hidden = b.dataset.v;
  else if (b.dataset.f === 'state') F.state = F.state === b.dataset.v ? '' : b.dataset.v;
  else if (b.dataset.f === 'age') F.age = b.dataset.v; // Any and the token (v is '') clear it
  else F[b.dataset.f] = '';
  if (!F.q && qText) { qText = ''; shell.filter(''); }
  writeFilter(); update();
});
document.getElementById('rows-head').addEventListener('click', e => { if (D && shell.list.sortBy(e, L)) { shell.list.keepFocus(e, renderRows); writeFilter(); } });
document.addEventListener('shell:filter', e => { if (e.detail.q === qText) return; qText = e.detail.q; F.q = qText.toLowerCase(); writeFilter(); update(); });
// The shell walks these rows on j / k and writes ?row= when show() selects.
window.PAGE_LIST = { rows: () => tbody.querySelectorAll('tr[data-id]'), current: () => selected, select: id => select(id, false) };

// Declared before shell.js runs: the badge, the palette's "This page" group and the key sheet read these.
// The badge is the read's own (sd:3446, designs.with_views): uncommitted pages, and pages with no or a stale screenshot.
function attention() {
  window.PAGE_ATTENTION = D && D.attention || { state: 'unknown', n: 0, what: 'designs not read' };
  shell.attention?.(window.PAGE_ATTENTION);
}
window.PAGE_ATTENTION = { state: 'unknown', n: 0, what: 'designs not read' };
window.PAGE_COMMANDS = [
  ...['stale', 'recent'].map(k => ({ label: `Filter: ${FILTERS[k].lbl}`, icon: 'filter', run: () => { F.f = k; writeFilter(); update(); } })),
];
window.PAGE_FILTER = { pages: 'pages' };

// ---------- Start (build: read /api/designs through shell.read, then draw) ----------
// The reader (read.js) holds the guards: of overlapping reads only the newest draws, a row the read no longer lists runs no
// command, and a failed read clears the rows, the rail and Details.
function adopt(doc) {
  D = doc;
  UP = D.served || UP;
  READ = Date.parse(D.read) || Date.now();
  document.body.dataset.observed = D.read; // shell time cells count from the reading, not from now
  // Products with drawn pages first, then brief-only ones; the first visible row is then a page, not an empty product.
  PRODUCTS = [...D.products].sort((a, b) => !a.pages - !b.pages || a.name.localeCompare(b.name)).map(p => p.name);
  ROWS = rowsOf(D);
  STORE = D.store && !D.store.available ? `Hide is off: ${D.store.reason}` : '';
  const objects = ROWS.map(r => ({ id: r.id, type: r.type, label: r.local, path: r.path || '', product: r.product, kind: r.kind, hidden: r.hidden,
    brief: D.products.find(p => p.name === r.product).brief }));
  return { objects, state: ROWS.length ? null : { kind: 'empty', title: 'No designs', source: '/api/designs', text: `No design pages found in ${D.root}/products.` } };
}
function clear() {
  D = null; ROWS = []; PRODUCTS = []; STORE = ''; delete document.body.dataset.observed;
  put(document.getElementById('annunciator'), html``); shell.view.count('pages', null); put(tbody, html``);
  put(document.getElementById('filters'), html``);
  document.getElementById('sub').textContent = 'Not read';
  document.getElementById('src').textContent = 'ui-design';
  put(details, html`<p class="why">The designs were not read. Reload retries it.</p>`);
}
document.addEventListener('DOMContentLoaded', () => {
  registerCommands();
  const p = new URLSearchParams(location.search);
  F.f = FILTERS[p.get('f')] ? p.get('f') : '';
  F.state = STATES.some(([s]) => s === p.get('state')) ? p.get('state') : '';
  F.age = AGES.some(([a]) => a && a === p.get('age')) ? p.get('age') : '';
  F.product = p.get('product') || ''; // a product the read does not name stays a pick option, so it can be lifted
  F.hidden = window.shell.aside.mode('hidden');
  if (p.get('q')) { qText = p.get('q').trim(); F.q = qText.toLowerCase(); }
  shell.list.listParams(p, L, { sorts: Object.keys(BY), size: LIST.size });
  put(document.getElementById('rows-head'), shell.list.sortHead(COLS, L)); // drawn before the read, so a failed one keeps the columns
  reading = shell.read({
    source: '/api/designs', what: 'the designs', adopt, clear,
    draw: () => { if (D) { renderAnnunciator(); renderRows(); } attention(); },
    current: () => selected,
    first: () => ranked()[0]?.id ?? null,
    select: id => (ranked().some(r => r.id === id) ? select(id, false) : reconcile()),
    unselect: clearSelection,
  });
  reading.load();
  // Read again (sd:5638): the shell's head button reads the designs again; sd:6697 dropped the Observed lamp.
  window.PAGE_AGAIN = { title: 'Read the designs again', run: () => reading.load() };
});
