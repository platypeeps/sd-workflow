// Facets (sd:16400): a view of Jobs, one row per installed job and one column per facet a standing job should state, from
// /api/jobs/schedules (job_facets.py reads the job's file). Cadence and status are launchd's, worded here with health.js's own
// functions, so this script loads after it. A dashed box is a gap, a glyph is something to look at. Read-only.
(() => {
  const { html, put, plural, cells } = window.markup;
  const $ = id => document.getElementById(id), shown = () => window.shell.view.current() === 'facets';
  window.PAGE_VIEWS = (window.PAGE_VIEWS || []).concat([{ id: 'facets', label: 'Facets' }]);
  window.PAGE_FILTER = { ...window.PAGE_FILTER, facets: 'job names and what they own' };
  // [id, name, the question it answers]; the table's columns follow this order, with the first one under the job's name.
  const FACETS = [['owns', 'Responsibility', 'What does the job own?'], ['scope', 'Scope', 'What may it touch?'],
    ['cadence', 'Cadence', 'When does it run?'], ['result', 'Key result', 'What does a good run leave behind?'],
    ['speaks', 'Engagement', 'When does it speak to you?'], ['term', 'Term', 'When do you review it?'],
    ['status', 'Status', 'Did it run?'], ['fails', 'Failure', 'What stops a run that hangs?'],
    ['spend', 'Spend', 'What may a run cost?'], ['proof', 'Proof', 'What shows that a run worked?']];
  const GLYPH = { caution: '▲', warning: '■', unknown: '▨' };
  // What each Show choice keeps; with a facet picked it asks that facet alone.
  const SHOW = { gap: s => s === 'gap', look: s => s in GLYPH }, KINDS = { ai: j => j.ai === true, script: j => j.ai === false };
  const asked = new URLSearchParams(location.search), one = (key, of) => (Object.hasOwn(of, asked.get(key)) ? asked.get(key) : '');
  const F = { kind: one('kind', KINDS), show: one('show', SHOW), facet: FACETS.some(f => f[0] === asked.get('facet')) ? asked.get('facet') : '',
    q: (asked.get('q') || '').trim().toLowerCase() }; // the shell's bar reads ?q= too
  let JOBS = [], known = false, selected = null, reader = null, read = '';

  function cadence(j) {
    const words = human(j.schedule), next = nextRun(j.schedule), at = next ? html`<time class="rel" datetime="${next}" data-future></time>` : '';
    return { state: 'ok', short: words, sub: at, text: next ? html`Runs ${words}. Next run ${at}.` : 'It has no schedule: it runs only when you start it.' };
  }
  function status(j) {
    const r = j.last_run?.state ? j.last_run : { state: 'unread', reason: 'not read' }, ended = r.state === 'finished';
    const at = ended || r.state === 'open' ? html`<time class="rel" datetime="${ended ? r.ended : r.started}"></time>` : '';
    const last = ended ? html`Its last run ended ${at} with exit ${r.exit}.` : at ? html`A run started ${at} and has no recorded end.` : `Its last run is not known: ${r.reason}.`;
    return { state: jobState(j), short: j.state, sub: at || 'no run stamp', text: html`${jobState(j) === 'ok' ? `Installed, ${j.state}. ` : ''}${last}` };
  }
  const wants = (j, show, facet) => FACETS.some(([id]) => (!facet || id === facet) && (show ? SHOW[show](j.facets[id].state) : j.facets[id].state !== 'ok'));
  const owns = j => (j.facets.owns.state === 'ok' ? j.facets.owns.text : ''); // j.about is cut short
  const listed = (f = F) => JOBS.filter(j => (!f.kind || KINDS[f.kind](j)) && (!(f.show || f.facet) || wants(j, f.show, f.facet))
    && (!f.q || `${j.name} ${owns(j)}`.toLowerCase().includes(f.q)));
  const n = f => listed({ ...F, ...f }).length;
  const filtering = () => !!(F.kind || F.show || F.facet || F.q);

  // A long path breaks after a separator, not inside a word.
  const paths = text => text.split(/(?<=[/._])(?=\w)/).map((part, i) => html`${i ? html`<wbr>` : ''}${part}`);
  const mark = f => f.state === 'ok' ? html`<span class="has">${f.short}</span>` : f.state === 'gap' ? html`<span class="hole">${f.short}</span>`
    : html`<span class="look"><span class="g-${f.state}" aria-hidden="true">${GLYPH[f.state]}</span> ${f.short}</span>`;

  // A job's comment can fill the pane: Details show three lines of it, and all of it on a press.
  const whole = text => text.length < 160 ? text : html`<details class="whole"><summary><span class="words">${text}</span><span class="more linkbtn"></span></summary></details>`;

  function lamps() {
    const all = { kind: '', facet: '', q: '' }, look = n({ ...all, show: 'look' }), gap = n({ ...all, show: 'gap' });
    const of = c => html`<span class="ph"><b>${c}</b> of ${plural(JOBS.length, 'job')}</span>`;
    put($('annunciator-facets'), cells(!JOBS.length ? [{ state: known ? '' : 'unknown', label: 'Jobs', val: html`<span class="ph"><b>${known ? 'none installed' : 'not read'}</b></span>` }] : [
      { state: look ? 'caution' : 'ok', label: 'To look at', button: true, pressed: F.show === 'look', attrs: html` data-f="show" data-v="look"`, val: of(look), tip: 'Jobs with a passed or unreadable review date, a failed run, no time limit, every permission check off, a file that was not read or the runner refuses, or a proof that is not known' },
      { label: 'With gaps', button: true, pressed: F.show === 'gap', attrs: html` data-f="show" data-v="gap"`, val: of(gap), tip: 'Jobs with one facet or more that nothing states' },
    ]));
  }
  // One line per facet over the jobs of the picked kind: how many state it, and a press lists the ones that do not.
  function strip() {
    const jobs = JOBS.filter(j => !F.kind || KINDS[F.kind](j));
    put($('facet-strip'), html`${FACETS.map(([id, name, ask]) => {
      const has = jobs.filter(j => j.facets[id].state === 'ok').length, open = jobs.length - has;
      return html`<li><button type="button" data-f="facet" data-v="${id}" aria-pressed="${String(F.facet === id)}" title="${ask}"><span class="nm">${name}</span><svg aria-hidden="true"><rect class="all" width="100%" height="100%"/><rect class="has" width="${(100 * has / (jobs.length || 1)).toFixed(1)}%" height="100%"/></svg><span class="n">${has} of ${jobs.length}<span class="sr"> state it</span></span><span class="open">${open ? `${open} open` : ''}</span></button></li>`;
    })}`);
  }
  function filters() {
    const L = window.shell.list, seg = (key, name, opts) => L.fseg(key, name, opts.map(([v, label]) => ({ v, pressed: F[key] === v, label: html`${label} <span class="n">${n({ [key]: v })}</span>` })));
    put($('filters-facets'), L.fbar(html`${seg('kind', 'Kind', [['', 'all jobs'], ['ai', 'AI'], ['script', 'scripts']])}${seg('show', 'Show', [['', 'any'], ['gap', 'gaps'], ['look', 'to look at']])}${
      F.facet ? L.tok('facet', F.facet, `${FACETS.find(f => f[0] === F.facet)[1]} open`) : ''}${F.q ? L.tok('q', '', `“${F.q}”`) : ''}`, { clear: filtering() }));
  }
  function rows() {
    const list = listed();
    put($('facets-count'), html`${window.shell.list.count(list.length, JOBS.length, 'job')}`);
    put($('facets-rows'), html`${list.length ? list.map(j => html`<tr data-id="${j.id}" aria-selected="${String(j.id === selected)}"><td class="job"><b>${j.name}</b><span class="sub">${j.facets.owns.state === 'ok' ? paths(j.about) : mark(j.facets.owns)}</span></td>${
      FACETS.slice(1).map(([id, name]) => { const f = j.facets[id]; return html`<td class="${f.state}" data-facet="${id}" data-label="${name}"${f.sort != null ? html` data-sort-value="${f.sort}"` : ''}>${mark(f)}${f.sub ? html`<span class="sub">${f.sub}</span>` : ''}</td>`; })}</tr>`)
      : JOBS.length ? html`<tr><td colspan="${FACETS.length}" class="empty">No job matches. Clear all shows every job.</td></tr>` : ''}`);
  }
  // The rail's count: none until a read succeeded, as an unread list is not an empty one.
  const count = () => window.shell.view.count('facets', known ? listed().length : null);
  function draw() { lamps(); strip(); filters(); rows(); count(); }

  const unselect = () => { selected = null; window.shell.commands.select(null); put($('details'), html`<p class="why">Select a job to see its facets.</p>`); };
  // The selection is a job the filter lists: another id selects the first one left, or none (design.md, Page contract).
  function select(asked, open) {
    const list = listed(), j = list.find(x => x.id === asked) || list[0];
    if (!j) { unselect(); return; }
    const id = selected = j.id;
    $('facets-rows').querySelectorAll('tr[data-id]').forEach(tr => tr.setAttribute('aria-selected', String(tr.dataset.id === id)));
    const at = encodeURIComponent(j.name), left = FACETS.filter(([f]) => j.facets[f].state !== 'ok').length;
    put($('details'), html`<p class="kind">${j.ai === null ? 'Job' : j.ai ? 'AI job' : 'Script job'} · ${left ? `${left} of ${FACETS.length} facets open` : 'every facet stated'}</p><h2>${j.name}</h2>
      <p class="tally"><a href="/jobs?row=cron:${at}#view=jobs">Its schedule</a><a href="/jobs?job=${at}#view=reports">Its reports</a></p>
      <dl class="facet-list">${FACETS.map(([f, name, ask]) => html`<dt title="${ask}">${name}</dt><dd>${j.facets[f].state === 'ok' ? '' : html`${mark(j.facets[f])} `}${f === 'owns' ? whole(j.facets[f].text) : j.facets[f].text}</dd>`)}</dl>`);
    window.shell.commands.select(id);
    if (open && id === asked) window.shell.openPane('tab-details');
  }

  const address = () => window.shell.url(['kind', 'show', 'facet', 'q'].filter(k => F[k]).map(k => [k, F[k]]));
  function update() {
    draw(); address();
    if (!listed().some(j => j.id === selected)) select(selected);
  }
  function clearAll() {
    if (!shown() || !filtering()) return false;
    const typed = F.q;
    Object.assign(F, { kind: '', show: '', facet: '', q: '' });
    if (typed) window.shell.filter('');
    update();
    return true;
  }
  function press(e) {
    if (e.target.closest('[data-fclear]')) { clearAll(); return; }
    const b = e.target.closest('[data-f]'); if (!b) return;
    const { f, v } = b.dataset, host = e.currentTarget;
    if (f === 'q') { F.q = ''; window.shell.filter(''); } else F[f] = F[f] === v ? '' : v;
    update();
    host?.querySelector?.(`[data-f="${f}"][data-v="${v}"]`)?.focus(); // the redraw replaced the pressed control
  }

  // The page's views share one clock: the times here count from this view's own reading.
  const clock = () => { if (!shown()) return; if (read) document.body.dataset.observed = read; else delete document.body.dataset.observed; };
  // What an answer does not hold whole is not read: one bad facet, or one bad entry, leaves the others.
  const facet = make => { try { const f = make(); if ((f.state === 'ok' || f.state === 'gap' || Object.hasOwn(GLYPH, f.state)) && [f.short, f.text].every(t => t && (typeof t === 'string' || t.text != null))) return f; } catch { /* not whole */ }
    return { state: 'unknown', short: 'not read', sub: '', text: 'Not read: the answer does not hold it.', sort: '' }; };
  const job = j => ({ ...j, id: `facets:${j.name}`, ai: typeof j.ai === 'boolean' ? j.ai : null, about: typeof j.about === 'string' ? j.about : '',
    facets: Object.fromEntries(FACETS.map(([id]) => [id, facet(() => (id === 'cadence' ? (j.schedule === null || Array.isArray(j.schedule)) && cadence(j) : id === 'status' ? status(j) : j.facets[id]))])) });
  function adopt(doc) {
    const s = doc.schedules || {}, source = '/api/jobs/schedules', all = Array.isArray(s.jobs) ? s.jobs : null;
    JOBS = (all || []).filter(j => j && typeof j.name === 'string' && j.name).map(job);
    const bad = (all || []).length - JOBS.length;
    known = !!all && (!bad || JOBS.length > 0); read = doc.read || ''; clock();
    // What wants a look leads, then the jobs with the most gaps.
    const rank = j => FACETS.reduce((sum, [id]) => sum + (j.facets[id].state === 'ok' ? 0 : j.facets[id].state === 'gap' ? 1 : 100), 0);
    JOBS.sort((a, b) => rank(b) - rank(a) || a.name.localeCompare(b.name));
    return { objects: JOBS.map(j => ({ id: j.id, type: 'job facets', label: j.name })),
      state: !known ? { kind: 'error', text: `The jobs were not read: ${s.error || (bad ? 'the answer held no job this page can read' : 'the answer held no jobs')}. Reload retries it.`, source }
        : bad ? { kind: 'partial', text: `${plural(bad, 'entry', 'entries')} of the answer ${plural.word(bad, 'is', 'are')} no job this page can read. The other jobs are below.`, source } : JOBS.length ? null : { kind: 'empty', title: 'No jobs', text: 'No scheduled job is installed on this machine.', source } };
  }
  for (const id of ['annunciator-facets', 'facet-strip', 'filters-facets']) $(id).addEventListener('click', press);
  $('facets-rows').addEventListener('click', e => { const tr = e.target.closest('tr[data-id]'); if (tr) select(tr.dataset.id, true); });
  document.addEventListener('shell:open', e => { if (shown() && listed().some(j => j.id === e.detail)) select(e.detail, true); });
  document.addEventListener('shell:filter', e => { const q = e.detail.q.toLowerCase(); if (e.detail.view === 'facets' && q !== F.q) { F.q = q; update(); } });
  // A link that names a filter of this view opens it, unless #view= names another view; the shell's first shell:view follows.
  // The shell's bar gave the link's text to the view the page opened on: it moves here.
  document.addEventListener('DOMContentLoaded', () => {
    if (shown() || /^#view=/.test(location.hash) || !(F.kind || F.show || F.facet)) return;
    window.shell.filter(''); window.shell.view.show('facets'); window.shell.filter(asked.get('q') || '');
  });
  document.addEventListener('shell:view', e => {
    if (e.detail.id !== 'facets') { if (!reader) count(); return; }
    window.PAGE_AGAIN = { title: 'Read the jobs again', run: () => reader.load() };
    window.PAGE_LIST = { when: shown, rows: () => $('facets-rows').querySelectorAll('tr[data-id]'), current: () => selected, select: id => select(id), clear: clearAll };
    clock(); address(); // another view of the page wrote its own query
    if (reader) { select(selected); reader.load(); return; } // a retry on Schedules may have changed a row
    reader = window.shell.read({ source: '/api/jobs/schedules', what: 'the jobs', slot: 'state-facets', active: shown,
      adopt, clear: () => { JOBS = []; known = false; read = ''; clock(); }, draw, current: () => selected, first: () => listed()[0]?.id, select, unselect });
    reader.load();
  });
})();
