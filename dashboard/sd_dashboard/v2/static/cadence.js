// Cadence (sd:2112): a view of Jobs; the Briefs page's strip until sd:15977. One lane per brief source over the range, one
// tick per brief at the time it was first filed, from /api/briefs (briefs_screen.document). A tick or a source opens on Briefs.
// The view reads when it first shows and on Read again. Every value is escaped through markup.js's html`…`.
(() => {
  const { html, put, plural, cells } = window.markup;
  const $ = id => document.getElementById(id), shown = () => window.shell.view.current() === 'cadence';
  const I = n => html`<svg class="i" aria-hidden="true"><use href="#i-${n}"/></svg>`;
  // A page script adds its views to the ones declared before it.
  window.PAGE_VIEWS = (window.PAGE_VIEWS || []).concat([{ id: 'cadence', label: 'Cadence' }]);
  const DAY_MS = 864e5, RANGES = { '24h': 1, '7d': 7, '30d': 30 }, hhmm = iso => iso.slice(11, 16);
  const NONE = { read: null, reader: { state: 'error' }, watch: '', briefs: [], sources: [] };
  let M = NONE, DAYS = [], reader = null;
  // 7d, not 24h, is the default: most sources write once a day, so 24h shows one tick per lane and no cadence.
  const asked = new URLSearchParams(location.search);
  let src = asked.getAll('src').filter(Boolean);
  let range = Object.hasOwn(RANGES, asked.get('range')) ? asked.get('range') : '7d';
  const ranged = () => M.briefs.filter(b => b.day >= DAYS[0] && b.day <= DAYS[DAYS.length - 1]);

  // Missed is unknown with the reason, never a count: no reader supplies the watchdog's digest. A capped read holds the newest
  // rows only, so a count reaching past its oldest day is a floor.
  function lamps() {
    const n = ranged().length, srcs = new Set(ranged().map(b => b.src)).size, got = M.reader.state !== 'error';
    const floor = M.reader.capped && M.briefs.length && M.briefs.every(b => b.day >= DAYS[0]);
    put($('annunciator-cadence'), cells([
      { state: got ? 'ok' : 'unknown', label: 'Briefs', mark: I('inbox'), val: got ? html`<span class="ph">${floor ? 'at least ' : ''}<b>${n}</b> in ${range === '24h' ? '24 hours' : `${RANGES[range]} days`}</span> · <span class="ph">${plural(srcs, 'source')}</span>` : html`<span class="ph"><b>not read</b></span>` },
      { state: 'unknown', attrs: html` title="${M.watch}"`, label: 'Missed', mark: I('siren'), val: html`<span class="ph"><b>unknown</b></span> · <span class="ph">no watchdog reader</span>` },
    ]));
  }

  // Hand-rolled SVG (patterns.md § Charts). A brief with no known time sits at noon of its day.
  const W = 700, H = 24;
  const x = b => ((Date.parse(b.at || b.day + 'T12:00:00Z') - Date.parse(DAYS[0] + 'T00:00:00Z')) / (DAYS.length * DAY_MS)) * W;
  function lanes() {
    const step = W / DAYS.length, label = DAYS.length <= 7 ? 1 : 5;
    const grid = html`${DAYS.map((d, i) => html`<line x1="${(i * step).toFixed(1)}" x2="${(i * step).toFixed(1)}" y1="0" y2="${H}"/>`)}<line x1="${W}" x2="${W}" y1="0" y2="${H}"/>`;
    const rows = M.sources.map(s => {
      const mine = ranged().filter(b => b.src === s);
      const ticks = mine.map(b => html`<rect class="tick" data-id="${b.id}" x="${(x(b) - 1.5).toFixed(1)}" y="4" width="3" height="${H - 8}"><title>${b.subj} · ${b.day} ${b.at ? hhmm(b.at) + 'Z' : 'time not known'}</title></rect>`);
      return html`<div class="lane"><button class="lane-btn" type="button" data-src="${s}" aria-pressed="${String(src.includes(s))}"><span class="nm">${s}</span><span class="n">${mine.length}</span></button><div class="track"><svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="${s}: ${plural(mine.length, 'brief')} in ${DAYS.length} days"><g class="grid">${grid}</g>${ticks}</svg></div></div>`;
    });
    const axis = html`<div class="lane"><span class="axis axis-label"></span><div class="axis"><svg viewBox="0 0 ${W} 16" preserveAspectRatio="none" aria-hidden="true">${DAYS.map((d, i) => i % label ? '' : html`<text x="${(i * step + 4).toFixed(1)}" y="12">${d.slice(8)}</text>`)}</svg></div></div>`;
    put($('lanes'), html`${rows}${axis}`);
    // Table fallback: counts per source per day.
    put($('cad-table'), html`<table><caption class="sr">Briefs per source and day</caption><thead><tr><th scope="col">Source</th>${DAYS.map(d => html`<th scope="col">${d.slice(5)}</th>`)}<th scope="col">Total</th></tr></thead><tbody>${M.sources.map(s => html`<tr><td>${s}</td>${DAYS.map(d => html`<td>${M.briefs.filter(b => b.src === s && b.day === d).length}</td>`)}<td>${ranged().filter(b => b.src === s).length}</td></tr>`)}</tbody></table>`);
  }
  function draw() {
    const end = Date.parse((M.read || new Date().toISOString()).slice(0, 10) + 'T00:00:00Z');
    DAYS = Array.from({ length: RANGES[range] }, (_, i) => new Date(end - (RANGES[range] - 1 - i) * DAY_MS).toISOString().slice(0, 10));
    put($('range-cad'), html`${Object.keys(RANGES).map(r => html`<button class="chip" type="button" data-r="${r}" aria-pressed="${String(r === range)}">${r}</button>`)}`);
    lamps(); lanes();
  }
  function adopt(doc) {
    const read = doc.reader || { state: 'error', reason: 'no reader in the answer' }, failed = read.state === 'error', source = read.source || '/api/briefs';
    const briefs = failed ? [] : doc.briefs || [];
    M = { read: doc.read, reader: read, briefs, watch: doc.watchdog?.available ? 'read' : doc.watchdog?.reason || 'no watchdog reader',
      sources: [...new Set(briefs.map(b => b.src))].sort((a, b) => a.localeCompare(b)) };
    // A link may name a source as it was before or after the read folded it, as briefs.js resolves a pick (sd:15969).
    src = [...new Set(src.map(s => M.sources.includes(s) ? s : briefs.find(b => b.series === s || b.series?.startsWith(`${s}, `))?.src ?? s))];
    return { objects: [], state: failed ? { kind: 'error', text: `The briefs were not read: ${read.reason}. Reload retries it.`, source }
      : !briefs.length ? { kind: 'empty', title: 'No briefs', text: 'The workflow database holds no routine brief.', source }
      : read.skipped || read.capped ? { kind: 'partial', text: `${read.skipped ? `${plural(read.skipped, 'row')} skipped: not a brief. ` : ''}${read.capped ? `Only the newest ${read.shown} briefs are read; an older day can look quiet.` : ''}`.trim(), source } : null };
  }

  $('range-cad').addEventListener('click', e => {
    const c = e.target.closest('.chip'); if (!c || !Object.hasOwn(RANGES, c.dataset.r)) return;
    range = c.dataset.r; draw();
    window.shell.url([...src.map(s => ['src', s]), ...(range === '7d' ? [] : [['range', range]])]);
  });
  $('lanes').addEventListener('click', e => {
    const t = e.target.closest('rect.tick'), b = e.target.closest('.lane-btn');
    if (t) location.href = `/briefs?row=${encodeURIComponent(t.dataset.id)}`;
    else if (b) location.href = `/briefs?src=${encodeURIComponent(b.dataset.src)}`;
  });
  // Nothing here is a selection: Details says where a tick opens, and no command of another view's row stays offered.
  const unselect = () => { window.shell.commands.select(null); put($('details'), html`<p class="why">Nothing to select here: a tick or a source opens on Briefs.</p>`); };
  document.addEventListener('shell:view', e => {
    if (e.detail.id !== 'cadence') return;
    window.PAGE_AGAIN = { title: 'Read the briefs again', run: () => reader.load() };
    unselect();
    if (reader) return;
    reader = window.shell.read({ source: '/api/briefs', what: 'the briefs', slot: 'state-cadence', active: shown,
      adopt, clear: () => { M = NONE; }, draw, current: () => null, first: () => null, select() {}, unselect });
    reader.load();
  });
})();
