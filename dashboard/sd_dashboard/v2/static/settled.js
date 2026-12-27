// Settled (sd:2113): a view of Metrics; the GitHub page's until sd:15772, then Reports' until sd:15977.
// Merged and closed contributions per local day over 28 days, then per repository, from /api/contributions/page
// (contribution_screen.document). The dashboard makes no GitHub call: the dates are the ones the shadow collector records
// (sd:5301). The view reads when it first shows and on Read again. Every value is escaped through markup.js's html`…`.
(() => {
  const { html, put, plural } = window.markup;
  const $ = id => document.getElementById(id), shown = () => window.shell.view.current() === 'settled';
  const n = x => Number(x || 0).toLocaleString('en-US'), SIDES = ['internal', 'external'];
  // A day is the browser's local day; the document carries 29 days of dates, so any zone's 28 are inside it (sd:5301).
  const DAYS = 28, dayOf = t => { const d = new Date(t); return `${d.getFullYear()}-${d.getMonth() + 1}-${d.getDate()}`; };
  const fmt = t => new Date(t).toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
  // A page script adds its views to the ones declared before it. Its key is e: s is Spend's.
  window.PAGE_VIEWS = (window.PAGE_VIEWS || []).concat([{ id: 'settled', label: 'Settled', key: 'e' }]);
  let DOC = null, reader = null;
  function drawDays() {
    const tp = $('tp'), note = $('tp-note');
    if (!DOC.github_dates) {
      tp.setAttribute('aria-label', 'Settle dates not recorded');
      put(tp, html``);
      note.textContent = 'This version records no merge or close dates: update the command pack, then run Sync from GitHub on the GitHub page.';
      return;
    }
    const end = new Date(Date.parse(DOC.read)); end.setHours(12, 0, 0, 0);
    const days = Array.from({ length: DAYS }, (_, i) => { const d = new Date(end); d.setDate(d.getDate() - (DAYS - 1 - i)); return d.getTime(); });
    const at = new Map(days.map((d, i) => [dayOf(d), i])), merged = days.map(() => 0), closed = days.map(() => 0);
    let older = SIDES.reduce((a, s) => a + ((DOC.settled_older || {})[s] || 0), 0);
    (DOC.settled_recent || []).forEach(e => { const t = Date.parse(e.at), i = at.get(dayOf(t)); if (i != null) (e.how === 'merged' ? merged : closed)[i]++; else if (t < days[0]) older++; });
    const day = days.map((_, i) => merged[i] + closed[i]), max = Math.max(1, ...day), pk = day.indexOf(max);
    const sumM = merged.reduce((a, b) => a + b, 0), sumC = closed.reduce((a, b) => a + b, 0);
    tp.setAttribute('aria-label', `${sumM} merged and ${sumC} closed from ${fmt(days[0])} to ${fmt(days[DAYS - 1])}${sumM + sumC ? `; busiest day ${fmt(days[pk])} with ${max}` : ''}`);
    put(tp, html`<svg viewBox="0 0 280 80" preserveAspectRatio="none" aria-hidden="true">${days.map((d, i) => { const hm = merged[i] / max * 76, hc = closed[i] / max * 76;
      return html`<rect class="m" x="${i * 10 + 1}" y="${(79 - hm).toFixed(2)}" width="8" height="${hm.toFixed(2)}"><title>${fmt(d)}: ${merged[i]} merged, ${closed[i]} closed</title></rect><rect class="c" x="${i * 10 + 1}" y="${(79 - hm - hc).toFixed(2)}" width="8" height="${hc.toFixed(2)}"/>`; })}<line class="base" x1="0" x2="280" y1="79.5" y2="79.5"/></svg>
      <div class="tp-axis"><span>${fmt(days[0])}</span><span>${sumM + sumC ? `busiest ${fmt(days[pk])} · ${max}` : 'none in this window'}</span><span>${fmt(days[DAYS - 1])}</span></div>`);
    const undated = SIDES.reduce((a, s) => a + ((DOC.settled_undated || {})[s] || 0), 0);
    note.textContent = [`When GitHub merged or closed each row, as the collector last read it; days are local.`,
      older ? `${n(older)} settled before this window.` : '',
      undated ? `${plural(undated, 'settled row')} ${undated === 1 ? 'has' : 'have'} no merge or close date.` : ''].filter(Boolean).join(' ');
  }
  function draw() {
    const bars = $('bars');
    if (!DOC) { // not read: every box says so, and the state slot above says why
      $('settled-tally').textContent = ''; $('tp-note').textContent = '';
      $('tp').setAttribute('aria-label', 'Settle dates not read'); put($('tp'), html``);
      bars.setAttribute('aria-label', 'Settled contributions not read'); put(bars, html``);
      return;
    }
    const S = DOC.settled || [], other = DOC.settled_other || {}, more = k => SIDES.reduce((a, s) => a + (other[s]?.[k] || 0), 0);
    const merged = S.reduce((a, e) => a + e.merged, 0) + more('merged'), closed = S.reduce((a, e) => a + e.closed, 0) + more('closed');
    $('settled-tally').textContent = `${n(merged + closed)} rows · ${n(merged)} merged · ${n(closed)} closed`;
    drawDays();
    const top = S.slice(0, 12), rest = S.slice(12).reduce((a, e) => a + e.merged + e.closed, 0) + more('merged') + more('closed');
    const list = [...top.map(e => [e.repo, e.merged + e.closed]), ...(rest ? [['other repositories', rest]] : [])];
    const max = Math.max(1, ...list.map(x => x[1]));
    bars.setAttribute('aria-label', list.length ? 'Settled contributions per repository: ' + list.map(([r, c]) => `${r} ${c}`).join(', ') : 'No settled contributions');
    put(bars, html`${list.length ? list.map(([r, c]) => html`<span class="name" title="${r}">${r}</span><span class="v">${n(c)}</span><svg aria-hidden="true"><rect class="fill" x="0" y="0" width="${(c / max * 100).toFixed(1)}%" height="12" rx="2"/></svg>`) : html`<span class="name">No settled rows</span>`}`);
  }
  // Read again reads the view that shows: the page's own, or these counts.
  const again = window.PAGE_AGAIN;
  window.PAGE_AGAIN = { title: 'Read the shown view again', run: () => (shown() ? reader?.load() : again?.run()) };
  // Nothing here is a selection, and no command of a reading stays offered; metrics.js takes both back.
  const unselect = () => { window.shell.commands.select(null); put($('details'), html`<p class="why">Nothing to select here: Settled counts pull requests and issues.</p>`); };
  document.addEventListener('shell:view', e => {
    if (e.detail.id !== 'settled') return;
    unselect();
    if (reader) return;
    reader = window.shell.read({ source: '/api/contributions/page', what: 'the settled contributions', slot: 'state-settled', active: shown,
      adopt: doc => { DOC = doc; return { objects: [], state: null }; }, clear: () => { DOC = null; }, draw,
      current: () => null, first: () => null, select() {}, unselect });
    reader.load();
  });
})();
