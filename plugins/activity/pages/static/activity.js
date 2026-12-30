// Activity (sd:2111): the design source's products/system/designs/v2/activity.js at d82daa1, ported. Each change from the
// reference is marked "build:". The events are /api/activity (activity_screen.py), never sample data. A command that executes
// posts to the route v1 already answers, and its toast comes after the write lands, not before.
const { html, put, plural, cells } = window.markup;
// The shell's view switch (shell.js, view block): the Timeline alone. pack sd:7681: the lane chart that was the Cadence
// view is Today's Timeline now, one lane per kind under Today's own lanes.
window.PAGE_AREAS = 'timeline';
window.PAGE_VIEWS = [{ id: 'timeline', label: 'Events' }, { id: 'day', label: 'Day' }];
// The shell's Shapeshift bar (sd:5539) filters the timeline through shell:filter.
// The Day view's chart takes no filter, so there the bar offers capture and ask alone.
window.PAGE_FILTER = { timeline: 'the timeline', day: '' };
addEventListener('DOMContentLoaded', () => {
  const { ICON, toast, suggest, openPane } = window.shell;
  const C = window.shell.commands;
  const $ = id => document.getElementById(id);

  // build: the sources are the document's. The design's Deploys and Mail are left out: nothing records either (sd:2212).
  const CORE_KINDS = [
    { id: 'merge', name: 'Merges', icon: 'git-pull-request', src: 'sd-ship delivery notes' },
    { id: 'run', name: 'Runs', icon: 'play', src: 'runner builds and launchd jobs' },
    // build: a review is the one its merge carried, from the delivery note (sd:2211); one that never shipped is not recorded.
    { id: 'review', name: 'Reviews', icon: 'bot', src: 'sd-ship delivery notes: the review each merge carried' },
    { id: 'command', name: 'Commands', icon: 'terminal', src: 'the execution journal: notes of kind exec' },
    // sd:15772: each message the notification hook sent, and through which channel (ntfy, a plugin's own).
    { id: 'notify', name: 'Notifications', icon: 'bell-ring', src: 'the messages sd notify sent, by channel' },
  ];
  // sd:16126: the document names one more kind per plugin page that has events. Its id starts with page:, and `page` marks it.
  let KINDS = CORE_KINDS;
  const SOURCES = { merge: ['merge'], run: ['run', 'job'], review: ['review'], command: ['command'], notify: ['notify'] };
  const GLYPH = { ok: '●', caution: '▲', warning: '■', queued: '◌', unknown: '▨' };
  const kindOf = id => KINDS.find(k => k.id === id);
  const kindWord = id => kindOf(id)?.page ? kindOf(id).name : id;
  const hhmm = iso => iso.slice(11, 16);
  const ago = iso => { const m = Math.round((OBSERVED - Date.parse(iso)) / 60000); return m < 60 ? `${m}m ago` : `${Math.round(m / 60)}h ago`; };
  // The document holds the 24 hours, or the 7 days a ?range=7d link asks for (Today's Timeline, pack sd:7681), and, for the
  // journal, older records too; the document's range is the window.
  const inWindow = e => Date.parse(e.at) >= RANGE.from;

  // ---------- Data (build) ----------
  let DOC = null, EVENTS = [], OBSERVED = Date.now(), RANGE = { from: OBSERVED - 864e5, to: OBSERVED }, REPOS = [];
  // A kind is unknown when every source behind it failed to read this time: unknown is not zero.
  const unknownWhy = k => {
    if (!DOC) return 'not read yet';
    const src = SOURCES[k] || [k];
    return src.every(s => DOC.sources[s]) ? src.map(s => DOC.sources[s]).join('; ') : '';
  };
    // build: the reader (read.js, sd:2418; adopted by sd:2489) holds the guards. Of overlapping reads only the newest draws;
  // an event the read no longer lists loses its pick and runs no command; a failed load leaves no row, object or observed
  // time from the last one; and a failed reread after a write keeps the rows and says the write landed.
  const activity = window.shell.read({
    source: () => F.range === '7d' ? '/api/activity?range=7d' : '/api/activity', what: 'the events',
    adopt: doc => {
      KINDS = [...CORE_KINDS, ...(doc.pages || []).map(p => ({ ...p, page: true }))];
      F.kind.forEach(k => { if (!kindOf(k)) F.kind.delete(k); }); // an address that names a page no plugin has now
      DOC = doc; EVENTS = doc.events; OBSERVED = Date.parse(doc.read); RANGE = { from: Date.parse(doc.from), to: Date.parse(doc.to) };
      document.body.dataset.observed = doc.read;
      REPOS = Object.entries(EVENTS.reduce((a, e) => (e.repo && (a[e.repo] = (a[e.repo] || 0) + 1), a), {})).sort((a, b) => b[1] - a[1]);
      const ids = new Set(EVENTS.map(e => e.id));
      Object.keys(OUTPUT).forEach(id => { if (!ids.has(id)) delete OUTPUT[id]; });
      const failed = Object.entries(doc.sources).filter(([, why]) => why);
      return { objects: EVENTS.map(objectOf),
        state: failed.length ? { kind: 'partial', text: failed.map(([s, why]) => `${kindWord(s)}: ${why}`).join(' · '), source: '/api/activity' }
          : !EVENTS.some(inWindow) ? { kind: 'empty', text: `No merge, run, review or command in the last ${F.range === '7d' ? '7 days' : '24 hours'}.` } : null };
    },
    clear: () => { DOC = null; EVENTS = []; REPOS = []; Object.keys(OUTPUT).forEach(id => delete OUTPUT[id]); delete document.body.dataset.observed; },
    draw: () => update(),
    // update() has already reconciled the selection against the rows the filters show, so the reader settles on that
    // one: a ?row= the filters hide gives way to the first shown row, as a hidden row does on every redraw.
    current: () => selected,
    first: () => selected,
    select: (id, opened) => { const shown = selected; if (shown) select(shown, opened && shown === id); else unselect(); },
    unselect: () => unselect(),
  });
  // Read again reads the wall too, while the Events view shows it (sd:15866), and the Day view's earlier day (sd:15868).
  const load = () => {
    if (window.shell.view.current() === 'timeline') wallRead();
    SWIM.week = null; SWIM.why = ''; SWIM.seq++;
    if (window.shell.view.current() === 'day' && SWIM.back && F.range !== '7d') dayWeek();
    return activity.load();
  }, reread = () => activity.reread();
  // Read again (sd:5638): the shell's head button reads the events again.
  window.PAGE_AGAIN = { title: 'Read the events again', run: load };

  // ---------- State (mirrored in the URL) ----------
  const F = { kind: new Set(), repo: new Set(), state: '', q: '', range: '24h' }; // 7d is a read of its own; all, every event read and the journal's older records too, only a link sets (palette.py)
  const RANGES = ['1h', '24h', '7d'];
  let page = 1, size = 50, selected = null, seek = null; // seek: the row a link names, until the events are read
  function readURL() {
    const p = new URLSearchParams(location.search);
    // A kind the page does not draw (an old link's deploy or mail) is dropped, or it would hide every row.
    (p.get('kind') || '').split(',').filter(v => kindOf(v) || v.startsWith('page:')).forEach(v => F.kind.add(v));
    (p.get('repo') || '').split(',').filter(Boolean).forEach(v => F.repo.add(v));
    F.state = p.get('state') || ''; F.q = p.get('q') || ''; F.range = [...RANGES, 'all'].includes(p.get('range')) ? p.get('range') : '24h';
    const asked = Number(p.get('page'));
    page = Number.isInteger(asked) && asked > 0 ? asked : 1; // a page is a positive integer; anything else is the first page
    size = [25, 50, 100, 200].includes(+p.get('size')) ? +p.get('size') : 50;
    selected = window.shell.row() || null;
    seek = p.get('page') ? null : selected;
  }
  function writeURL() {
    const p = new URLSearchParams();
    if (F.kind.size) p.set('kind', [...F.kind].join(','));
    if (F.repo.size) p.set('repo', [...F.repo].join(','));
    if (F.state) p.set('state', F.state);
    if (F.q) p.set('q', F.q);
    if (F.range !== '24h') p.set('range', F.range);
    if (page > 1) p.set('page', page);
    if (size !== 50) p.set('size', size);
    window.shell.url(p); // build: the shell keeps ?row=
  }
  const since = () => F.range === '1h' ? OBSERVED - 36e5 : 0;
  const active = () => F.kind.size + F.repo.size + (F.state ? 1 : 0) + (F.q ? 1 : 0) + (F.range !== '24h' ? 1 : 0);
  const match = e => window.shell.view.inArea(e) && fits(e);
  const fits = e => (!F.kind.size || F.kind.has(e.k)) && (!F.repo.size || F.repo.has(e.repo)) && (!F.state || e.s === F.state) && (F.range === 'all' || Date.parse(e.at) >= (since() || RANGE.from)) &&
    (!F.q || `${e.what} ${e.repo || ''} ${e.ref} ${e.detail || ''}`.toLowerCase().includes(F.q.toLowerCase())); // ?q= keeps its case

  document.addEventListener('shell:view', () => { page = 1; if (DOC) update(); });

  // ---------- Annunciator ----------
  // Rail badge (shell.js): the read's own, the loudest state in the 24 h window (sd:3446, activity_screen._attention).
  function pageAttention() {
    window.shell.attention?.(DOC && DOC.attention || { state: 'unknown', n: 0, what: 'events' });
  }
  function renderAnnunciator() {
    pageAttention();
    // The lamps count the timeline's Range (1h, 24h, All): a 24-hour page said "55 in the journal" of weeks-old records.
    const inRange = e => F.range === 'all' || Date.parse(e.at) >= (since() || RANGE.from);
    const shown = EVENTS.filter(inRange);
    const n = (k, s) => shown.filter(e => e.k === k && (!s || e.s === s)).length;
    const worst = k => unknownWhy(k) ? 'unknown' : n(k, 'warning') ? 'warning' : n(k, 'caution') ? 'caution' : 'ok';
    // A lamp and its Kind chip are one control (design.md § Interaction rules): pressed is F.kind.
    // build: a kind whose read failed is a lamp that cannot be pressed: it has no answer to filter.
    const cell = (k, val) => unknownWhy(k.id)
      ? { state: 'unknown', attrs: html` data-kind="${k.id}"`, label: k.name, mark: ICON(k.icon), val: html`<span class="ph"><b>unknown</b></span> · <span class="ph">not read</span>` }
      : { button: true, state: worst(k.id), pressed: F.kind.has(k.id), attrs: html` data-kind="${k.id}"`, label: k.name, mark: ICON(k.icon), val };
    // Runs mixes two sources: a job carries `job`, a build carries `status`; count each by its own field.
    const asg = shown.filter(e => e.k === 'run' && e.status);
    const jobsFailed = shown.filter(e => e.k === 'run' && e.job && e.s === 'warning').length;
    const VAL = {
      merge: html`<span class="ph"><b>${n('merge')}</b> merged</span> · <span class="ph">${plural(new Set(shown.filter(e => e.k === 'merge').map(e => e.repo)).size, 'repo')}</span>`,
      run: html`<span class="ph"><b>${jobsFailed}</b> jobs failed</span> · <span class="ph">${asg.filter(e => e.status === 'blocked').length} of ${asg.length} runs blocked</span>`,
      command: html`<span class="ph"><b>${n('command', 'warning')}</b> failed</span> · <span class="ph">${n('command')} ${F.range === 'all' ? 'in the journal' : F.range === '1h' ? 'in 1 h' : F.range === '7d' ? 'in 7 d' : 'in 24 h'}</span>`,
      notify: html`<span class="ph"><b>${n('notify', 'ok')}</b> sent</span> · <span class="ph">${n('notify', 'warning')} not delivered</span>`,
      // build: the design's "want changes · approve" has no source; a delivery records clean or adjudicated (sd:2211).
      review: html`<span class="ph"><b>${n('review', 'caution')}</b> adjudicated</span> · <span class="ph">${n('review', 'ok')} clean</span>${DOC?.review_unrecorded ? html` · <span class="ph">${plural(DOC.review_unrecorded, 'merge')} unrecorded</span>` : ''}`,
    };
    // sd:6697: no Observed cell; the shell's Read again is the page's one re-read.
    put($('annunciator'), cells(KINDS.map(k => cell(k, VAL[k.id] || html`<span class="ph"><b>${n(k.id)}</b> ${n(k.id) === 1 ? 'event' : 'events'}</span> · <span class="ph">${n(k.id, 'warning')} failed</span>`))));
  }
  $('annunciator').addEventListener('click', e => {
    const c = e.target.closest('button.cell'); if (!c) return;
    const k = c.dataset.kind;
    F.kind.has(k) ? F.kind.delete(k) : F.kind.add(k); page = 1; update(); window.shell.view.show('timeline'); // adds to the kind filter
  });

  // ---------- Filters: one bar (state, range, repo, the picked tokens, Clear all) ----------
  // A lamp already toggles each kind, so the bar draws no kind chips; a picked kind shows as a removable token.
  // sd:5463: the shell draws the bar (shell.list.fbar), as on every table page; the count sits on the Timeline title line.
  const STATES = [['warning', '■', 'failed'], ['caution', '▲', 'caution'], ['ok', '●', 'ok']];
  const pop = $('repo-pop'), repoQ = $('repo-q'), repoList = $('repo-list');
  let cursor = 0; // the active option in the repo list, for the arrow keys and Enter
  pop.hidden = true; // the list starts closed, whatever a restored page left
  function renderFilters() {
    const shown = EVENTS.filter(match).length;
    const count = s => String(EVENTS.filter(e => e.s === s).length);
    const { fseg, range, tok, fbar } = window.shell.list, held = document.activeElement?.id;
    put($('filters'), fbar(html`${fseg('state', 'State', STATES.map(([s, g, w]) => ({ v: s, pressed: F.state === s, title: `${w}: ${count(s)}`,
      label: html`<span class="g-${s}" aria-hidden="true">${g}</span><span class="n">${count(s)}</span><span class="sr"> ${w}</span>` })))}
      ${range('range', F.range === 'all' ? [...RANGES, 'all'] : RANGES, F.range)}
      ${REPOS.length || F.repo.size ? html`<button type="button" class="pick" id="repo-btn" aria-haspopup="listbox" aria-expanded="${String(!pop.hidden)}" aria-controls="repo-pop">Repo${F.repo.size ? html` <span class="n">· ${String(F.repo.size)}</span>` : ''}</button>` : ''}
      ${[...F.kind].map(k => tok('kind', k, kindOf(k)?.name || k))}${[...F.repo].map(r => tok('repo', r, r))}${F.q ? tok('q', '', `“${F.q}”`) : ''}`, { clear: active() }));
    if (held === 'f-range') $(held).focus(); // a 7-day read redraws the bar after the pick
    window.shell.view.split('timeline', EVENTS.filter(fits));
  }
  $('filters').addEventListener('change', e => { const was = F.range;
    window.shell.list.pickChange(e, F, () => { page = 1; was === '7d' || F.range === '7d' ? load() : update(); }); });
  $('filters').addEventListener('click', e => {
    if (e.target.closest('[data-fclear]')) return clearAll();
    if (e.target.closest('#repo-btn')) return pop.hidden ? openRepos() : closeRepos(true);
    const c = e.target.closest('[data-f]'); if (!c) return;
    const { f, v } = c.dataset;
    if (f === 'kind' || f === 'repo') F[f].has(v) ? F[f].delete(v) : F[f].add(v);
    if (f === 'state') F.state = F.state === v ? '' : v;
    if (f === 'q') { F.q = ''; window.shell.filter(''); }
    page = 1; update();
  });
  function clearAll() { const was = F.range; F.kind.clear(); F.repo.clear(); F.state = ''; F.q = ''; F.range = '24h'; window.shell.filter(''); page = 1; was === '7d' ? load() : update(); }

  // The repo picker: a listbox under the Repo button, every repo with its count, most events first. Typing filters it;
  // the arrows move, Enter or a tap picks, Esc closes and gives focus back to the button. A picked repo with no events
  // (an address from another day) stays in the list, so it can be unpicked.
  function repoOptions() {
    const q = repoQ.value.trim().toLowerCase(), all = new Map(REPOS);
    F.repo.forEach(r => { if (!all.has(r)) all.set(r, 0); });
    return [...all].filter(([r]) => !q || r.toLowerCase().includes(q));
  }
  function renderRepos() {
    const opts = repoOptions();
    cursor = Math.max(0, Math.min(cursor, opts.length - 1));
    put(repoList, opts.length ? html`${opts.map(([r, n], i) => html`<li role="option" id="repo-opt-${String(i)}" data-repo="${r}" aria-selected="${String(F.repo.has(r))}"${i === cursor ? html` data-active=""` : ''}><span class="ck" aria-hidden="true">✓</span><span class="nm">${r}</span><span class="n">${String(n)}</span></li>`)}`
      : html`<li class="none" role="presentation">No repo matches “${repoQ.value.trim()}”</li>`);
    if (opts.length) repoQ.setAttribute('aria-activedescendant', `repo-opt-${cursor}`); else repoQ.removeAttribute('aria-activedescendant');
    repoList.querySelector('[data-active]')?.scrollIntoView?.({ block: 'nearest' });
  }
  const touch = () => matchMedia('(pointer: coarse)').matches; // a tap does not raise the keyboard
  function openRepos() {
    repoQ.value = ''; cursor = 0; pop.hidden = false;
    const btn = $('repo-btn');
    if (btn && btn.offsetParent) { pop.style.setProperty('--pop-x', `${btn.offsetLeft}px`); pop.style.setProperty('--pop-y', `${btn.offsetTop + btn.offsetHeight + 4}px`); }
    renderRepos(); renderFilters();
    if (!touch()) repoQ.focus();
  }
  // A press outside closes in place: a redraw on pointerdown would swap the token under the pointer and lose its click.
  function closeRepos(focus) {
    if (pop.hidden) return;
    pop.hidden = true;
    if (!focus) return $('repo-btn')?.setAttribute('aria-expanded', 'false');
    renderFilters(); $('repo-btn')?.focus();
  }
  function pickRepo(r) { F.repo.has(r) ? F.repo.delete(r) : F.repo.add(r); page = 1; update(); renderRepos(); }
  repoQ.addEventListener('input', () => { cursor = 0; renderRepos(); });
  repoList.addEventListener('click', e => { const o = e.target.closest('[role="option"]'); if (!o) return; pickRepo(o.dataset.repo); if (!touch()) repoQ.focus(); });
  // Keys stop here, so the shell's Esc (clear the filter) and Enter do not also run.
  pop.addEventListener('keydown', e => {
    const opts = repoOptions();
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); return closeRepos(true); }
    if (e.key === 'Tab') return closeRepos(false);
    if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && opts.length) {
      e.preventDefault(); cursor = (cursor + (e.key === 'ArrowDown' ? 1 : -1) + opts.length) % opts.length; return renderRepos();
    }
    if (e.key === 'Enter' && opts.length) { e.preventDefault(); e.stopPropagation(); pickRepo(opts[cursor][0]); }
  });
  // Esc on the Repo button itself closes the list too; a press outside the bar and the list closes it.
  $('filters').addEventListener('keydown', e => { if (e.key === 'Escape' && !pop.hidden) { e.preventDefault(); e.stopPropagation(); closeRepos(true); } });
  document.addEventListener('pointerdown', e => { if (!pop.hidden && !e.target.closest?.('#repo-pop, #repo-btn')) closeRepos(false); });

  // ---------- Timeline ----------
  const tbody = $('rows');
  const whereOf = e => e.k === 'command' || e.k === 'run' ? (e.item ? `sd:${e.item}` : e.job || e.ref || '') : e.ref || '';
  function renderRows() {
    const all = EVENTS.filter(match);
    // A link that names a row and no page opens on that row's page: Today's timeline lists more events than one page holds.
    if (seek && EVENTS.length) { page = Math.floor(Math.max(0, all.findIndex(e => e.id === seek)) / size) + 1; seek = null; }
    const pages = Math.max(1, Math.ceil(all.length / size)); page = Math.min(page, pages);
    const rows = all.slice((page - 1) * size, page * size);
    const perHour = all.reduce((a, e) => (a[e.at.slice(0, 13)] = (a[e.at.slice(0, 13)] || 0) + 1, a), {});
    let last = '';
    put(tbody, html`${rows.map(e => {
      const h = e.at.slice(0, 13), band = h !== last ? html`<tr class="hour" aria-hidden="true"><td colspan="6">${h.slice(11)}:00 UTC · ${new Date(e.at).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' })}<span class="n">${plural(perHour[h], 'event')}</span></td></tr>` : ''; last = h;
      const sub = e.k === 'merge' ? e.repo : e.detail;
      return html`${band}<tr data-id="${e.id}" data-changed="${e.at}" aria-selected="${String(e.id === selected)}">
        <td class="t"><time datetime="${e.at}" title="${ago(e.at)}">${hhmm(e.at)}</time></td>
        <td class="g g-${e.s}">${GLYPH[e.s] || GLYPH.unknown}<span class="sr">${e.s}</span></td>
        <td class="k">${ICON(kindOf(e.k).icon)}${kindWord(e.k)}</td>
        <td class="what"><button type="button">${e.what}<small>${sub || ''}</small></button></td>
        <td class="ref">${whereOf(e)}</td>
        <td class="act">${C.rowActions(e.id)}</td></tr>`;
    })}`);
    const empty = $('empty');
    empty.hidden = !!all.length || !EVENTS.some(inWindow);
    put(empty, all.length || !EVENTS.some(inWindow) ? html`` : html`No event matches these filters. <button class="linkbtn" type="button" data-clear>Clear all</button>`);
    const a = all.length ? (page - 1) * size + 1 : 0, z = Math.min(page * size, all.length);
    put($('pager'), html`<span>${a}–${z} of ${all.length}</span>
      <div class="chips" role="group" aria-label="Page">${page > 1 ? html`<button class="chip" type="button" data-p="${String(page - 1)}">${ICON('chevron-left')}Previous</button>` : ''}${page < pages ? html`<button class="chip" type="button" data-p="${String(page + 1)}">Next${ICON('chevron-right')}</button>` : ''}</div>
      <div class="chips" role="group" aria-label="Rows per page">${[25, 50, 100, 200].map(n => html`<button class="chip" type="button" data-size="${String(n)}" aria-pressed="${String(n === size)}">${n}</button>`)}</div>`);
    put($('sub'), html`${plural(EVENTS.filter(inWindow).length, 'event')} across the fleet · last ${F.range === '7d' ? '7 days' : '24 hours'} to ${new Date(OBSERVED).toISOString().slice(11, 16)} UTC, ${new Date(OBSERVED).toLocaleDateString('en-GB', { day: 'numeric', month: 'long', timeZone: 'UTC' })}`);
    // The journal note shows only what the timeline misses: skipped exec notes and ones past the read cap (sd:2183).
    const skipped = Object.values(DOC?.journal_skipped || {}).reduce((a, n) => a + n, 0);
    $('journal-note').hidden = !skipped && !DOC?.journal_unread;
    put($('journal-note'), html`${skipped ? `${plural(skipped, 'exec note')} no known writer left ${skipped === 1 ? 'is' : 'are'} skipped.` : ''}${skipped && DOC?.journal_unread ? ' ' : ''}${DOC?.journal_unread ? `The journal reads the latest ${String(DOC.journal_cap)} exec notes; ${String(DOC.journal_unread)} older are not read.` : ''}`);
    const undated = DOC?.undated || [];
    const leftOut = KINDS.filter(k => k.left_out).map(k => `${k.name}: ${k.left_out}. `).join('');
    $('undated').hidden = !undated.length && !leftOut;
    put($('undated'), html`${leftOut}${undated.length ? html`${undated.join(', ')} failed or ${undated.length === 1 ? 'was' : 'were'} interrupted with no readable log time, so ${undated.length === 1 ? 'it has' : 'they have'} no place on this timeline. Management lists every job's state.` : ''}`);
  }
  $('empty').addEventListener('click', e => { if (e.target.closest('[data-clear]')) clearAll(); });
  $('pager').addEventListener('click', e => {
    const c = e.target.closest('.chip'); if (!c) return;
    if (c.dataset.p) page = +c.dataset.p;
    if (c.dataset.size) { size = +c.dataset.size; page = 1; }
    update();
  });
  tbody.addEventListener('click', e => { const tr = e.target.closest('tr[data-id]'); if (tr) select(tr.dataset.id, true); });

  // ---------- Wins wall (sd:15866) ----------
  // What landed on each day of the last 53 weeks, from /api/activity/wins: one square a day, its depth the day's count in
  // four steps, the quartiles of the days that had a landing, which the key prints. Squares stay neutral: the Area pick
  // narrows the wall to one area, and the readout names each area's count. The wall is one control, not 371: a press picks
  // the day under the pointer, the two step buttons and the arrow keys move the pick, and the readout says the day.
  // A day before the oldest note has no record, which is hatched and never a day with nothing.
  const WALL = { doc: null, why: '', pick: null, seq: 0, seen: null, burst: 0, ring: false, items: null };
  const zoneHere = () => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'; } catch (_) { return 'UTC'; } };
  const dayAdd = (iso, n) => new Date(Date.parse(`${iso}T00:00:00Z`) + n * 864e5).toISOString().slice(0, 10);
  const DAY_NAME = new Intl.DateTimeFormat('en-GB', { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
  const DAY_SHORT = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
  const MONTH = new Intl.DateTimeFormat('en-GB', { month: 'short', timeZone: 'UTC' });
  const dayName = (iso, how = DAY_NAME) => how.format(new Date(`${iso}T00:00:00Z`));
  // A time of day in a named zone, as 14:05.
  const clock = (iso, zone) => new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone: zone }).format(new Date(iso));
  const areaLabel = id => (window.shell.view.areas?.() || []).find(a => a.id === id)?.label || id;
  const wallN = iso => { const d = WALL.doc.days[iso], a = window.shell.view.area(); return !d ? 0 : a ? d.areas[a] || 0 : d.n; };
  const wallSplit = iso => { const d = WALL.doc.days[iso], a = window.shell.view.area();
    return !d ? '' : Object.entries(d.areas).filter(([k]) => !a || k === a).sort((x, y) => y[1] - x[1]).map(([k, n]) => `${areaLabel(k)} ${n}`).join(', '); };
  // The first day with a record: the wall's first Monday, or the day of the oldest note when that is later.
  const wallFrom = () => WALL.doc.first && WALL.doc.first > WALL.doc.from ? WALL.doc.first : WALL.doc.from;
  const unknown = (what, why) => html`<p class="unknown"><span class="g-unknown" aria-hidden="true">${GLYPH.unknown}</span> <b>${what}:</b> ${why}. Read again tries again.</p>`;
  // A button that turns off under the focus would strand the keyboard, so the focus moves to its neighbour first.
  const turnOff = (b, on, to) => { if (on && document.activeElement === b) to.focus(); b.disabled = on; };
  // Of overlapping reads only the newest draws. A read that shows more landings today than the one before rings today's
  // square once and says how many; the first read and a failed one ring nothing.
  async function wallRead() {
    const seq = ++WALL.seq;
    let doc = null, why = '';
    try { doc = await window.shell.getJSON(`/api/activity/wins?zone=${encodeURIComponent(zoneHere())}`); }
    catch (err) { why = err.message || 'no answer'; }
    if (seq !== WALL.seq) return;
    WALL.doc = doc; WALL.why = why; WALL.items = null; WALL.burst = 0;
    if (doc) {
      const today = doc.days[doc.to]?.n || 0;
      if (WALL.seen && WALL.seen.day === doc.to && today > WALL.seen.n) WALL.burst = today - WALL.seen.n;
      WALL.seen = { day: doc.to, n: today };
      if (!WALL.pick || WALL.pick > doc.to || WALL.pick < wallFrom()) WALL.pick = doc.to;
    }
    WALL.ring = WALL.burst > 0;
    wallDraw();
  }
  function wallDraw() {
    const doc = WALL.doc, state = $('wall-state'), read = $('wall-read');
    put($('wall-live'), WALL.burst ? html`${WALL.burst} landed since the last read.` : html``);
    const told = m => { state.hidden = false; read.hidden = true; put($('wall-sum'), html``); put($('wall-fig'), html``); put(state, m); };
    if (!doc) return told(unknown('The wall was not read', WALL.why));
    const a = window.shell.view.area(), lo = wallFrom(), days = [];
    for (let d = lo; d <= doc.to; d = dayAdd(d, 1)) days.push(d);
    const counts = days.map(wallN), total = counts.reduce((s, n) => s + n, 0), had = counts.filter(Boolean).sort((x, y) => x - y);
    if (!total) return told(html`<p class="empty"><b>${a ? `Nothing landed in ${areaLabel(a)} in the last 53 weeks.` : 'Nothing landed yet.'}</b> A day gets a square when an item lands.</p>`);
    state.hidden = true; read.hidden = false;
    // A day's step is the quartile its count falls in, so a year of busy days still shows four depths.
    const Q = [1, 2, 3].map(k => had[Math.floor(had.length * k / 4)]);
    const depth = n => !n ? 0 : 1 + (n > Q[0]) + (n > Q[1]) + (n > Q[2]);
    // Streaks: days in a row with a landing. The current one ends today, or yesterday while today has none yet.
    let longest = 0, run = 0, current = 0, i = counts.length - 1;
    counts.forEach(n => { run = n ? run + 1 : 0; longest = Math.max(longest, run); });
    if (!counts[i]) i--;
    for (; i >= 0 && counts[i]; i--) current++;
    const days_ = n => n === 1 ? 'day' : 'days';
    put($('wall-sum'), html`<span class="num">${total}</span> ${total === 1 ? 'item' : 'items'} on <span class="num">${had.length}</span> ${days_(had.length)} since <time datetime="${lo}">${dayName(lo, DAY_SHORT)}</time>, ${a ? areaLabel(a) : 'all areas'}, days in ${doc.zone}`);
    put($('wall-fig'), html`<div><dt>Current streak</dt><dd>${current}<small> ${days_(current)}</small></dd></div><div><dt>Longest</dt><dd>${longest}<small> ${days_(longest)}</small></dd></div>`);
    // The grid: a column a week from its Monday, 53 of them, or the last 26 on a narrow page. It never grows past its own
    // size, so a square stays a square and the labels stay 13 px.
    const weeks = innerWidth < 720 ? 26 : 53, pitch = 13, cell = 10.5, left = 30, top = 16, W = left + weeks * pitch, H = top + 7 * pitch;
    const col0 = dayAdd(doc.from, (53 - weeks) * 7), marks = [], over = [], labels = [];
    let month = '', lastX = -99;
    for (let c = 0; c < weeks; c++) for (let r = 0; r < 7; r++) {
      const d = dayAdd(col0, c * 7 + r), x = left + c * pitch, y = top + r * pitch;
      if (d > doc.to) break;
      if (d.slice(8) === '01' && d.slice(0, 7) !== month && x - lastX >= 30 && x < W - 24) { labels.push(html`<text x="${x}" y="11">${dayName(d, MONTH)}</text>`); month = d.slice(0, 7); lastX = x; }
      const n = d < lo ? null : wallN(d);
      marks.push(n === null ? html`<rect class="norec" data-day="${d}" fill="url(#wall-hatch)" x="${x}" y="${y}" width="${cell}" height="${cell}" rx="2"><title>${dayName(d)}: no record</title></rect>`
        : html`<rect class="d${depth(n)}" data-day="${d}" x="${x}" y="${y}" width="${cell}" height="${cell}" rx="2"><title>${dayName(d)}: ${n} landed</title></rect>`);
      if (d === doc.to) over.push(html`<rect class="now" x="${x - 1}" y="${y - 1}" width="${cell + 2}" height="${cell + 2}" rx="3"/>${WALL.ring ? html`<rect class="burst-ring" x="${x}" y="${y}" width="${cell}" height="${cell}" rx="2"/>` : ''}`);
      if (d === WALL.pick) over.push(html`<rect class="pick" x="${x - 1.5}" y="${y - 1.5}" width="${cell + 3}" height="${cell + 3}" rx="3"/>`);
    }
    WALL.ring = false; // the ring is the read's: a redraw for a pick does not ring again
    put($('wall-grid'), html`<svg class="wall" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" aria-label="Items landed per day, the last ${weeks} weeks. The table under the wall holds the same counts.">
      <defs><pattern id="wall-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><line class="hatch-line" x1="0" y1="0" x2="0" y2="6"/></pattern></defs>
      ${[['Mon', 0], ['Wed', 2], ['Fri', 4]].map(([name, r]) => html`<text x="0" y="${top + r * pitch + cell - 1}">${name}</text>`)}${labels}${marks}${over}</svg>`);
    const sw = look => html`<svg class="wall" width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><rect class="${look}" x="0.5" y="0.5" width="11" height="11" rx="2"${look === 'norec' ? html` fill="url(#wall-hatch)"` : ''}/></svg>`;
    const steps = [[1, 1, Q[0]], [2, Q[0] + 1, Q[1]], [3, Q[1] + 1, Q[2]]].filter(([, from, to]) => from <= to);
    put($('wall-key'), html`<li>${sw('d0')} none</li>${steps.map(([k, from, to]) => html`<li>${sw(`d${k}`)} ${from === to ? from : `${from} to ${to}`}</li>`)}${had[had.length - 1] > Q[2] ? html`<li>${sw('d4')} ${Q[2] + 1} or more</li>` : ''}${lo > col0 ? html`<li>${sw('norec')} before the first record</li>` : ''}`);
    const n = wallN(WALL.pick), prev = $('wall-prev'), next = $('wall-next'), show = $('wall-show');
    put($('wall-said'), html`<span class="day"><time datetime="${WALL.pick}">${dayName(WALL.pick)}</time></span> <span><span class="num">${n}</span> landed</span> <span class="split">${wallSplit(WALL.pick)}</span>`);
    turnOff(prev, WALL.pick <= lo, next); turnOff(next, WALL.pick >= doc.to, prev);
    show.disabled = !n; put(show, n ? html`Show the ${n === 1 ? 'item' : `${n} items`}` : html`No item to show`);
    put($('wall-table'), html`<table class="ledger"><caption class="sr">Items landed per day, newest first. A day not listed had no landing${lo > doc.from ? `; the record starts on ${dayName(lo, DAY_SHORT)}` : ''}.</caption>
      <thead><tr><th scope="col">Day</th><th scope="col">Landed</th><th scope="col">By area</th></tr></thead>
      <tbody>${days.filter((d, k) => counts[k]).reverse().map(d => html`<tr><td><time datetime="${d}">${dayName(d)}</time></td><td class="num">${wallN(d)}</td><td>${wallSplit(d)}</td></tr>`)}</tbody></table>`);
    wallItems();
  }
  // The picked day's items, once Show has read them: a list under the wall, each a link to its item. Another day folds it.
  function wallItems() {
    const box = $('wall-day'), it = WALL.items;
    box.hidden = !it || it.day !== WALL.pick;
    if (box.hidden) return put(box, html``);
    if (it.why) return put(box, unknown(`The items of ${dayName(it.day)} were not read`, it.why));
    const a = window.shell.view.area();
    put(box, html`<h3 id="wall-day-h">Landed on ${dayName(it.day)}, times in ${WALL.doc.zone}</h3>
      <table class="ledger" aria-labelledby="wall-day-h"><thead><tr><th scope="col">Time</th><th scope="col">Item</th><th scope="col">Title</th><th scope="col">Repository</th></tr></thead>
      <tbody>${it.rows.filter(r => !a || r.area === a).map(r => html`<tr><td class="t"><time datetime="${r.at}">${clock(r.at, WALL.doc.zone)}</time></td><td><a href="${window.shell.itemHref(r.id)}">sd:${r.id}</a></td><td>${r.title}</td><td class="ref">${r.repo || ''}</td></tr>`)}</tbody></table>`);
  }
  async function wallShow() {
    if (!WALL.doc) return;
    const day = WALL.pick, seq = WALL.seq;
    let found;
    try { found = { day, rows: (await window.shell.getJSON(`/api/activity/wins?day=${day}&zone=${encodeURIComponent(WALL.doc.zone)}`)).items || [] }; }
    catch (err) { found = { day, rows: [], why: err.message || 'no answer' }; }
    if (seq !== WALL.seq) return;
    WALL.items = found; wallItems();
  }
  // A press on a day with no record, or past the ends, picks nothing; a key or a step button stops at the ends.
  function wallPick(day) { if (!WALL.doc || day < wallFrom() || day > WALL.doc.to || day === WALL.pick) return; WALL.pick = day; wallDraw(); }
  const wallStep = n => { if (!WALL.doc) return; const to = dayAdd(WALL.pick, n); wallPick(to < wallFrom() ? wallFrom() : to > WALL.doc.to ? WALL.doc.to : to); };
  $('wall-grid').addEventListener('click', e => { const r = e.target.closest('[data-day]'); if (r) wallPick(r.dataset.day); });
  $('wall-prev').addEventListener('click', () => wallStep(-1));
  $('wall-next').addEventListener('click', () => wallStep(1));
  $('wall-show').addEventListener('click', wallShow);
  $('wall-readout').addEventListener('keydown', e => {
    const n = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7 }[e.key];
    if (n) { e.preventDefault(); wallStep(n); }
  });
  document.addEventListener('shell:area', () => { if (WALL.doc) wallDraw(); });
  // The wall sits over the Events view alone: it shows, and is first read, when that view shows. The shell's first
  // shell:view fires before this script listens, so the page start below asks the shell which view shows.
  const wallView = () => { const on = window.shell.view.current() === 'timeline'; $('wall-band').hidden = !on; if (on && !WALL.seq) wallRead(); };
  document.addEventListener('shell:view', wallView);

  // ---------- Day view (sd:15868) ----------
  // The runs of one day on a time axis: a lane per repository, by its first start, and a bar per build from its start to
  // its end, or to the read. Bars at once stack in rows. The data is the run events the page already read; a day before
  // today reads the 7-day range of the same route once. A bar's state is the event's, and an ended one says landed only
  // when its item has a merge that day, as a teammate run always ends done. The due time, start plus budget, is a line;
  // past it the bar is hatched. A bar 28 px wide or more links its item; a narrower one keeps its true width, and the
  // table under the chart reaches it.
  const SWIM = { back: 0, week: null, why: '', seq: 0, reading: 0 };
  const PARTS = {};
  // The wall-clock time an instant reads in a zone, as the UTC milliseconds that read the same.
  const wallClock = (ms, zone) => {
    const f = PARTS[zone] || (PARTS[zone] = new Intl.DateTimeFormat('en-CA', { timeZone: zone, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' }));
    const p = {}; f.formatToParts(new Date(ms)).forEach(x => { p[x.type] = x.value; });
    return Date.UTC(+p.year, p.month - 1, +p.day, +p.hour, +p.minute, +p.second);
  };
  const dayIn = (ms, zone) => new Date(wallClock(ms, zone)).toISOString().slice(0, 10);
  // The instant a zone's day starts: midnight UTC less the zone's offset, read again once where the offset changes.
  const dayStart = (iso, zone) => { const m = Date.parse(`${iso}T00:00:00Z`), at = m - (wallClock(m, zone) - m); return at - (wallClock(at, zone) - m); };
  const px = n => Math.round(n * 100) / 100;
  // One 7-day read at a time: `reading` is the read in flight, which a Read again (a new seq) retires.
  async function dayWeek() {
    const seq = SWIM.reading = ++SWIM.seq;
    let doc = null, why = '';
    try { doc = await window.shell.getJSON('/api/activity?range=7d'); } catch (err) { why = err.message || 'no answer'; }
    if (seq !== SWIM.seq) return;
    SWIM.week = doc; SWIM.why = why; dayDraw();
  }
  // Six days back is the first whole day the 7-day read holds.
  function dayStep(n) {
    const back = Math.min(6, Math.max(0, n === 0 ? 0 : SWIM.back - n));
    if (back === SWIM.back) return;
    SWIM.back = back;
    if (back && F.range !== '7d' && !SWIM.week && SWIM.reading !== SWIM.seq) dayWeek();
    dayDraw();
  }
  function dayDraw() {
    if (window.shell.view.current() !== 'day') return; // drawn only while it shows
    if (SWIM.back && F.range !== '7d' && !SWIM.week && !SWIM.why && SWIM.reading !== SWIM.seq) dayWeek(); // a read from Events dropped it
    const zone = DOC?.zone || zoneHere(), today = dayIn(DOC ? OBSERVED : Date.now(), zone), day = dayAdd(today, -SWIM.back);
    const doc = !SWIM.back || F.range === '7d' ? DOC : SWIM.week, state = $('day-state'), read = $('day-read');
    put($('day-h'), html`Runs of <time datetime="${day}">${dayName(day)}</time>`);
    turnOff($('day-prev'), SWIM.back >= 6, $('day-today')); turnOff($('day-next'), !SWIM.back, $('day-prev'));
    $('day-today').ariaPressed = String(!SWIM.back);
    const told = m => { state.hidden = false; read.hidden = true; put($('day-sum'), html``); put(state, m); };
    if (!doc) return told(DOC && !SWIM.why ? html`<p class="empty">Reading the runs of ${dayName(day)}…</p>`
      : unknown(`The runs of ${dayName(day)} were not read`, SWIM.why || 'the events were not read'));
    if (doc.sources.run) return told(unknown(`The runs of ${dayName(day)} were not read`, doc.sources.run));
    const t0 = dayStart(day, zone), t1 = dayStart(dayAdd(day, 1), zone), now = Date.parse(doc.read);
    const inDay = e => { const t = Date.parse(e.at); return t >= t0 && t < t1; };
    const merges = doc.events.filter(e => e.k === 'merge' && inDay(e)), jobs = doc.events.filter(e => e.job && inDay(e));
    const landed = new Set(merges.map(e => e.item));
    const runs = doc.events.filter(e => e.k === 'run' && e.n && e.started).map(e => {
      const from = Date.parse(e.started), to = e.ended ? Date.parse(e.ended) : now, due = e.due ? Date.parse(e.due) : null;
      const kind = e.status === 'failed' ? 'failed' : e.status === 'blocked' ? 'blocked' : !e.ended ? 'running' : landed.has(e.item) ? 'landed' : 'ended';
      return { e, from, to, due, kind, late: due !== null && to > due, repo: e.repo || 'no repository' };
    }).filter(r => r.from < t1 && r.to >= t0).sort((a, b) => a.from - b.from || a.e.n - b.e.n);
    if (!runs.length) return told(html`<p class="empty"><b>No run on ${dayName(day)}.</b> A build draws a bar from its start to its end.</p>`);
    state.hidden = true; read.hidden = false;
    const at = iso => clock(iso, zone), over = runs.filter(r => r.late).length, failed = runs.filter(r => r.kind === 'failed').length, won = runs.filter(r => r.kind === 'landed').length;
    const lanes = []; runs.forEach(r => { let lane = lanes.find(l => l.name === r.repo); if (!lane) lanes.push(lane = { name: r.repo, runs: [], rows: [] }); lane.runs.push(r); });
    const num = n => html`<span class="num">${n}</span>`;
    put($('day-sum'), html`${num(runs.length)} ${runs.length === 1 ? 'run' : 'runs'} in ${num(lanes.length)} ${lanes.length === 1 ? 'repository' : 'repositories'}${won ? html`, ${num(won)} landed` : ''}${
      failed ? html`, <span class="g g-warning" aria-hidden="true">${GLYPH.warning}</span> ${num(failed)} failed` : ''}${
      over ? html`, <span class="g g-caution" aria-hidden="true">${GLYPH.caution}</span> ${num(over)} over budget` : ''}, times in ${zone}`);
    // The axis: the whole hours the day used, runs, due times and marks, eight at least.
    const hour = 36e5, last = Math.round((t1 - t0) / hour), times = runs.flatMap(r => [r.from, r.to, ...(r.due === null ? [] : [r.due])]).concat(merges.concat(jobs).map(e => Date.parse(e.at)));
    let h0 = Math.max(0, Math.floor((Math.min(...times) - t0) / hour)), h1 = Math.min(last, Math.ceil((Math.max(...times) - t0) / hour));
    if (h1 - h0 < 8) { h1 = Math.min(last, h0 + 8); h0 = Math.max(0, h1 - 8); }
    // The lane names sit left of the plot, or over their lane where the chart is narrow.
    const W = Math.max(320, Math.floor($('day-chart').clientWidth || 718)), left = W < 560 ? 0 : 124, right = 8, top = 20, head = left ? 0 : 18;
    const bar = window.matchMedia?.('(pointer: coarse)').matches ? 32 : 28, step = bar + 4, plot = W - left - right;
    const x = ms => left + plot * (Math.min(Math.max(ms, t0 + h0 * hour), t0 + h1 * hour) - t0 - h0 * hour) / ((h1 - h0) * hour);
    const marks = [], grid = [], every = plot / (h1 - h0) >= 34 ? 1 : 2;
    let y = top;
    lanes.forEach(lane => {
      marks.push(html`<line class="lane-sep" x1="0" y1="${y}" x2="${W}" y2="${y}"/><text class="lane" x="0" y="${y + (left ? 21 : 13)}">${lane.name}</text>`);
      lane.runs.forEach(r => {
        const x0 = x(r.from), x1 = x(r.to), w = Math.max(x1 - x0, 2);
        let row = lane.rows.findIndex(end => end <= x0 - 2); if (row < 0) row = lane.rows.length;
        lane.rows[row] = x0 + w;
        const yy = y + head + 2 + row * step, e = r.e, glyph = r.late || r.kind === 'blocked' ? GLYPH.caution : r.kind === 'landed' ? GLYPH.ok : r.kind === 'failed' ? GLYPH.warning : GLYPH.queued;
        const solid = r.late ? x(Math.max(r.due, r.from)) - x0 : w; // the label stays off the hatch
        const said = `${e.ref} ${e.what}, ${at(e.started)} to ${e.ended ? at(e.ended) : 'now'}, ${r.kind}${r.late ? `, over budget since ${at(e.due)}` : ''}`;
        const drawn = html`<title>${said}</title><rect class="bar ${r.kind}" x="${px(x0)}" y="${yy}" width="${px(w)}" height="${bar}" rx="3"/>${
          r.late ? html`<rect class="late" x="${px(x(Math.max(r.due, r.from)))}" y="${yy}" width="${px(x1 - x(Math.max(r.due, r.from)))}" height="${bar}"/>` : ''}${
          solid >= 18 ? html`<text class="${r.kind === 'failed' ? 'onwarn' : 'ink'}" x="${px(x0 + 6)}" y="${yy + bar / 2 + 4.5}">${solid >= 78 ? `${glyph} ${e.ref}` : glyph}</text>` : ''}`;
        marks.push(w >= 28 && e.item ? html`<a href="${window.shell.itemHref(e.item)}">${drawn}</a>` : html`<g>${drawn}</g>`);
        // The due line is drawn while it still says something: on a run in progress, and on one that ran past it.
        if (r.due !== null && (r.late || !e.ended) && r.due >= t0 + h0 * hour && r.due <= t0 + h1 * hour) marks.push(html`<line class="due" x1="${px(x(r.due))}" y1="${yy - 2}" x2="${px(x(r.due))}" y2="${yy + bar + 2}"><title>${e.ref} due ${at(e.due)}</title></line>`);
      });
      y += head + lane.rows.length * step;
    });
    [['Landed', merges], ['Jobs', jobs]].forEach(([name, list]) => {
      marks.push(html`<line class="lane-sep" x1="0" y1="${y}" x2="${W}" y2="${y}"/><text class="lane" x="0" y="${y + (left ? 21 : 13)}">${name}</text>`);
      [...list].sort((a, b) => Date.parse(a.at) - Date.parse(b.at)).forEach(e => marks.push(html`<line class="${e.failed ? 'tickm failed' : 'tickm'}" x1="${px(x(Date.parse(e.at)))}" y1="${y + head + 6}" x2="${px(x(Date.parse(e.at)))}" y2="${y + head + step - 6}"><title>${at(e.at)} ${e.what}</title></line>`));
      y += head + step;
    });
    const H = y + 6;
    for (let h = h0; h <= h1; h++) {
      const gx = px(left + plot * (h - h0) / (h1 - h0));
      grid.push(html`<line class="gridl" x1="${gx}" y1="${top}" x2="${gx}" y2="${H - 6}"/>${(h - h0) % every ? '' : html`<text x="${gx}" y="12" text-anchor="${h === h1 ? 'end' : h === h0 && !left ? 'start' : 'middle'}">${String(h % 24).padStart(2, '0')}</text>`}`);
    }
    const nowLine = !SWIM.back && now >= t0 + h0 * hour && now <= t0 + h1 * hour ? html`<line class="nowl" x1="${px(x(now))}" y1="${top - 4}" x2="${px(x(now))}" y2="${H - 6}"><title>now, ${at(doc.read)}</title></line>` : '';
    put($('day-chart'), html`<svg class="swim" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" aria-label="Runs of ${dayName(day)} by repository, ${String(h0).padStart(2, '0')}:00 to ${String(h1 % 24).padStart(2, '0')}:00. The table under the chart holds the same runs.">
      <defs><pattern id="swim-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><line class="hatch-late" x1="0" y1="0" x2="0" y2="6"/></pattern></defs>
      ${grid}${marks}${nowLine}</svg>`);
    const when = iso => html`<time datetime="${iso}">${at(iso)}</time>`;
    put($('day-table'), html`<table class="ledger"><caption class="sr">The runs of ${dayName(day)}, by repository, times in ${zone}.</caption>
      <thead><tr><th scope="col">Repository</th><th scope="col">Item</th><th scope="col">Title</th><th scope="col">Role</th><th scope="col">Start</th><th scope="col">End</th><th scope="col">Outcome</th></tr></thead>
      <tbody>${lanes.flatMap(l => l.runs).map(r => html`<tr><td>${r.repo}</td><td>${r.e.item ? html`<a href="${window.shell.itemHref(r.e.item)}">${r.e.ref}</a>` : r.e.ref}</td><td>${r.e.what}</td><td>${r.e.role}</td><td>${when(r.e.started)}</td><td>${
        r.e.ended ? when(r.e.ended) : r.e.due ? html`due ${when(r.e.due)}` : '—'}</td><td>${r.kind}${r.late ? ', over budget' : ''}</td></tr>`)}</tbody></table>
      ${merges.length + jobs.length ? html`<table class="ledger"><caption class="sr">What landed and which jobs ran on ${dayName(day)}.</caption>
      <thead><tr><th scope="col">Time</th><th scope="col">Mark</th><th scope="col">What</th></tr></thead>
      <tbody>${merges.concat(jobs).sort((a, b) => Date.parse(a.at) - Date.parse(b.at)).map(e => html`<tr><td>${when(e.at)}</td><td>${e.job ? e.failed ? 'job failed' : 'job' : 'landed'}</td><td>${e.what}</td></tr>`)}</tbody></table>` : ''}`);
  }
  $('day-prev').addEventListener('click', () => dayStep(-1));
  $('day-next').addEventListener('click', () => dayStep(1));
  $('day-today').addEventListener('click', () => dayStep(0));
  document.addEventListener('shell:view', dayDraw);

  function update() {
    renderAnnunciator(); renderFilters(); renderRows(); writeURL(); dayDraw();
    // Selection follows the filter (design.md, Page contract): a hidden row gives way to the first visible one.
    const kept = window.shell.reconcile({ rows: tbody.querySelectorAll('tr[data-id]'), current: selected, select: id => select(id, false), clear: unselect });
    if (kept !== undefined) selected = kept;
  }
  // Rows still shown with nothing selected means a reread after a write failed: the reader retired their objects.
  function unselect() {
    selected = null;
    put(details, html`<p class="why">${!DOC ? 'Activity was not read, so nothing is selected.'
      : window.shell.view.current() === 'day' ? 'The Day view selects no event: a bar or a table row opens its item.' : EVENTS.some(match) ? 'The events were not read again after the change, so nothing is selected. Reload reads them.'
      : 'No event matches the filters, so nothing is selected.'}</p>`);
  }

  // ---------- Details ----------
  const details = $('details');
  const OUTPUT = {}; // build: an execution's output, read by command.output, shown under its facts
  function swap() { details.setAttribute('data-swap', ''); requestAnimationFrame(() => details.removeAttribute('data-swap')); }
  const utc = iso => iso ? `${iso.slice(0, 16).replace('T', ' ')} UTC` : '—';
  function facts(e) {
    const f = { When: utc(e.at) };
    if (e.k === 'merge') Object.assign(f, { Repo: `${e.owner}/${e.repo}`, 'Pull request': e.ref, Item: e.item ? `sd:${e.item}` : '—', Commit: e.commit });
    // build: the design's Verdict and Summary, from the delivery note; When is the merge's, as the review's own is not recorded.
    if (e.k === 'review') Object.assign(f, { When: `${utc(e.at)} · the merge it let through`, Repo: `${e.owner}/${e.repo}`, 'Pull request': e.ref,
      Item: e.item ? `sd:${e.item}` : '—', 'Reviewed by': e.reviewers.join(', ') + (e.asked ? ` · ${e.asked}` : ''), Requested: e.requested || 'no provider named', Verdict: e.verdict,
      'Reviewed head': e.head || 'not recorded' });
    if (e.k === 'run' && e.n) Object.assign(f, { Build: `#${e.n}`, Item: e.item ? `sd:${e.item}` : '—', Role: e.role, Provider: e.provider || '—', Status: e.status, Started: utc(e.started), Ended: utc(e.ended) });
    if (e.k === 'run' && e.job) Object.assign(f, { Job: e.job, 'Last run': e.rc, Detail: e.detail });
    if (e.k === 'notify') Object.assign(f, { Message: e.body || '—', ...Object.fromEntries(Object.entries(e.channels || {}).map(([c, said]) => [`Channel ${c}`, said])),
      ...(Object.keys(e.channels || {}).length ? {} : { Channel: 'not recorded: sent before the hook kept channels' }), Key: e.ref });
    if (e.k === 'command') Object.assign(f, { Note: String(e.note), Item: e.item ? `sd:${e.item} · ${e.title || ''}` : '—', Command: e.command, Scope: e.scope || 'not recorded',
      Started: utc(e.started), Ended: utc(e.ended), Exit: e.exit == null ? (e.ended ? 'none recorded' : 'still running') : String(e.exit), Session: e.who || '—',
      Output: e.source === 'runner' ? 'in the retained clone (a runner record)' : e.expired ? `expired ${e.expired}` : 'Show output reads it' });
    if (kindOf(e.k).page) Object.assign(f, { Detail: e.detail || '—', ...(e.url ? { Link: html`<a href="${e.url}" target="_blank" rel="noopener noreferrer">${e.url}</a>` } : {}) });
    f.Source = e.src;
    return f;
  }
  function show(id) {
    const e = EVENTS.find(v => v.id === id); if (!e) return;
    tbody.querySelectorAll('tr[data-id]').forEach(tr => tr.setAttribute('aria-selected', String(tr.dataset.id === id)));
    const k = kindOf(e.k), out = OUTPUT[id];
    put(details, html`<p class="kind"><span class="g-${e.s}" aria-hidden="true">${GLYPH[e.s] || GLYPH.unknown}</span> ${k.page ? k.name : k.name.replace(/s$/, '')} · ${e.s}</p>
      <h2>${e.what}</h2>
      <dl>${Object.entries(facts(e)).map(([a, b]) => html`<dt>${a}</dt><dd>${b}</dd>`)}</dl>
      <h3>Act</h3>${C.bar(id)}
      ${out ? html`<h3>Output</h3>${out.error ? html`<p class="why">${out.error}</p>` : html`<p class="why">${out.state}${out.expired ? ' · the prune removed the output file' : ''}</p><pre class="cli"><code>${out.output || '(no output)'}</code></pre>`}` : ''}
      ${e.k === 'run' && e.status === 'blocked' ? html`<p class="why">Blocked means the runner stopped and wants a decision. The reason is in the build log: <code>sd builds get ${String(e.n)}</code>.</p>` : ''}`);
    C.select(id);
    suggest([k.page ? `Why did this happen: ${e.what}?` : `Why did this ${e.k} happen?`, 'What else changed in this hour?', e.repo ? `Show all activity in ${e.repo}` : 'Rank what I should look at first']);
    swap();
  }
  function select(id, open) { selected = id; show(id); if (open) openPane('tab-details'); }

  // ---------- Commands (products/system/commands.md): declared once, rendered by the shell ----------
  // build: an event's object carries what its commands need from the document: the pull request, the build and its queue
  // revision, the job and its revision and retry capability, the execution record.
  const TYPE = { merge: 'pull request', review: 'review', command: 'command' };
  function objectOf(e) { return { ...e, id: e.id, type: e.k === 'run' ? (e.job ? 'job' : 'build') : TYPE[e.k], label: e.what, event: e.id }; }
  const ev = o => EVENTS.find(e => e.id === o.event) || o;
  // A command's run returns landing(...): the shell's run contract (shell.js, bulk:start) waits for the write, toasts its
  // text, and offers Undo only for what landed, for a bulk group too. A landed write rereads (the reader's write barrier); a
  // refused one loads the document again, so a retry sends the revision the read brought. Undo is spent once and reverses
  // this write only.
  // A 409, or a write with no answer (no status: it may have landed, pack sd:9485), loads again; the latter is unknown.
  const again = err => { if (err && !err.status) err.unknown = true; if (err && (err.stale || err.unknown)) load(); throw err; };
  function landing(promise, text, inverse) {
    return promise.then(v => {
      let spent = false;
      const undo = inverse && (() => { if (spent) return Promise.resolve(false); spent = true;
        return inverse(v).then(() => true, again); });
      return { text: text(v), undo };
    }, again);
  }
  // The command's undo: the shell passes what the run answered.
  const undoOf = (o, r) => r && r.undo ? r.undo() : false;
  // build: "Open item" goes to the item on Tasks, by the shell's section map (no page names another page's address).
  const openItem = item => window.shell.openItem(item);
  C.register(
    window.commands.openPullRequest({ pr: o => ({ repo: `${o.owner}/${o.repo}`, number: o.pr, url: o.url }) }),
    { id: 'pr.item', on: 'pull request', label: 'Open item', does: 'Opens the work item this delivery names.', key: 'i', risk: 'safe', when: o => !!o.item || 'the delivery names no work item', cli: o => `sd task show ${o.item}`, run: o => openItem(o.item) },
    // build: the design's review.open; its review.lane re-runs a review, which a recorded one cannot ask for, so it is left out.
    window.commands.openPullRequest({ on: 'review', pr: o => ({ repo: `${o.owner}/${o.repo}`, number: o.pr, url: o.url }) }),
    { id: 'review.item', on: 'review', label: 'Open item', does: 'Opens the work item this review names.', key: 'i', risk: 'safe', when: o => !!o.item || 'the delivery names no work item', cli: o => `sd task show ${o.item}`, run: o => openItem(o.item) },
    window.commands.showBuild(),
    { id: 'asg.item', on: 'build', label: 'Open item', does: 'Opens the work item this build works on.', key: 'i', risk: 'safe', when: o => !!o.item || 'the build names no item', cli: o => `sd task show ${o.item}`, run: o => openItem(o.item) },
    // Retry (commands.js): it posts /api/jobs/<job>/retry with the job's revision, as Operations > Jobs does; launchd starts
    // the run.
    window.commands.retry({ job: o => ({ name: o.job, service: o.service, failed: ev(o).failed, exit: ev(o).exit, capability: ev(o).retry }), run: retry }),
    // Show log (commands.js) prints the job's log in Details (sd:5886).
    window.commands.showLog({ job: o => ({ name: o.job }) }),
    // build (sd:3391): Reconcile outcome, from v1 Operations > Commands, which this page replaces. It posts
    // /api/palette/<note>/reconcile, which observes the target and never replays the command; no sd verb does it, so it has no
    // line to copy. It is the primary act on an unfinished palette record, so it registers ahead of Show output.
    { id: 'command.reconcile', on: 'command', label: 'Reconcile', does: 'Checks how the run ended and records it; it never reruns it.', key: 'r', risk: 'safe',
      // A page's command (sd:5541) is the dashboard's to end: it reads the run, or ends it unknown when it restarts.
      primary: o => ev(o).source === 'palette' && !ev(o).ended,
      when: o => ev(o).source === 'runner' ? "a runner record is the runner's to finish; no palette request waits on it"
        : ev(o).source === 'dashboard' ? 'a page\'s command is the dashboard\'s to finish; it records how the run ended'
        : ev(o).ended ? 'the run ended; its outcome is recorded' : true,
      run: o => landing(reconcile(o), out => out.unknown
        || `Outcome of note ${o.note} recorded · ${out.exit_code == null ? 'no exit code' : `exit ${out.exit_code}`}`) },
    // The journal (sd:2180). build: output reads /api/activity/executions/<note>, as v1 Operations > Commands does.
    { id: 'command.output', on: 'command', label: 'Show output', does: 'Reads the run\'s saved output and shows it in Details.', key: 'o', icon: 'terminal', risk: 'safe', primary: () => true,
      when: o => ev(o).source === 'runner' ? 'a runner record keeps its log in the retained clone, not in the execution log directory'
        : ev(o).expired ? `the output expired ${ev(o).expired}` : true,
      run: o => landing(readOutput(o), () => `Output of note ${o.note} shown in Details`) },
    { id: 'command.item', on: 'command', label: 'Open item', does: 'Opens the work item this command record names.', key: 'i', risk: 'safe', when: o => !!o.item || 'the record names no item', cli: o => `sd task show ${o.item}`, run: o => openItem(o.item) },
  );
  // read_execution answers at most 64 KiB a read (sd:2416): a full page means more follows at next_offset, up to the
  // 2 MiB it keeps of an output.
  const OUTPUT_PAGE = 65536, OUTPUT_MAX = 2 * 1024 * 1024;
  async function readOutput(o) {
    try {
      let offset = 0, text = '', out;
      for (;;) {
        out = await window.shell.getJSON(`/api/activity/executions/${o.note}?offset=${offset}`);
        text += out.output || '';
        const full = out.next_offset - offset === OUTPUT_PAGE;
        offset = out.next_offset;
        if (!full || offset >= OUTPUT_MAX) break;
      }
      OUTPUT[o.id] = { state: out.state, output: text, expired: !!out.output_expired };
    } catch (err) { OUTPUT[o.id] = { error: `The output was not read: ${err.message}` }; throw err; } finally { select(o.id, true); }
  }
  // The reconcile answers with the record as read_execution reads it: its first page goes to Details, as Show output's does.
  // A 4xx recorded nothing and says why. Any other failure, or no answer, may follow an outcome that was recorded, so the page
  // reads again and says the outcome is not known; a second Reconcile on a recorded outcome only reads it.
  async function reconcile(o) {
    let out;
    try { out = await window.shell.post(`/api/palette/${o.note}/reconcile`, {}); }
    catch (err) {
      if (err.status >= 400 && err.status < 500) { if (err.stale) load(); throw err; }
      load();
      return { unknown: `Not known whether note ${o.note} was reconciled: ${err.message}` };
    }
    OUTPUT[o.id] = { state: out.state, output: out.output || '', expired: !!out.output_expired };
    await reread();
    select(o.id, true);
    return out;
  }
  // A retry's outcome (sd:3391), worded as Management words it (sd:3388): a 4xx wrote nothing and says why; any other failure,
  // or no answer, may follow a kickstart that was sent, so the page reads again and the toast says the outcome is not known.
  async function retry(o) {
    let out;
    try { out = await window.shell.post(`/api/jobs/${encodeURIComponent(o.job)}/retry`, { revision: ev(o).revision }); }
    catch (err) {
      if (err.status >= 400 && err.status < 500) { if (err.stale) load(); throw err; }
      load();
      return { text: `Not known whether ${o.job} was retried: ${err.message}` };
    }
    await reread();
    return { text: window.commands.answered(out, o.job, 'retried', `Run started · ${o.job}`) };
  }

  document.addEventListener('shell:open', e => { if (EVENTS.some(v => v.id === e.detail)) select(e.detail, true); });
  document.addEventListener('shell:picked', e => tbody.querySelectorAll('tr[data-id]').forEach(tr => tr.toggleAttribute('data-picked', e.detail.includes(tr.dataset.id))));

  // ---------- Shapeshift bar (the shell's, sd:5539) ----------
  document.addEventListener('shell:filter', e => { if (e.detail.q !== F.q) { F.q = e.detail.q; page = 1; update(); } });
  // build: the shell owns j/k, Enter, Esc and ?row= through PAGE_LIST; Esc with nothing open clears the filters.
  window.PAGE_LIST = { rows: () => tbody.querySelectorAll('tr[data-id]'), current: () => selected,
    select: id => select(id, false), clear: () => { if (!active()) return false; clearAll(); return true; } };

  readURL();
  load(); wallView();
});
