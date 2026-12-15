// Lane queue (sd:14215): Metrics' Delivery flow panel for /api/metrics/lane-runs (lane_runs.py). One window, 1, 7 or
// 30 days, and any set of repositories, none checked meaning every lane. It plots each merged entry's lane time,
// started to finished, by when it finished, with the median of each local day, so a before and after shows; the
// table gives per repository the ended entries, merged, failed and other, the merged share, the median and longest
// lane time and the median wait. A read that failed is unknown with its reason; an answer to an older choice is dropped.
(() => {
  const { html, put, plural } = window.markup;
  const $ = id => document.getElementById(id);
  const WINDOWS = [1, 7, 30];
  let days = 7, chosen = new Set(), listed = [], asked = 0;
  const mins = s => s == null ? '—' : `${(s / 60).toFixed(1)} min`;
  const pct = v => v == null ? '—' : `${Math.round(v * 100)}%`;
  const unknown = why => html`<p class="state-unknown"><b>▨ Not read.</b> ${why}</p>`;
  const say = (line, note) => { $('lr-line').textContent = line; $('lr-note').textContent = note; };

  function plot(D) {
    const runs = D.runs, W = 600, H = 160, L = 40, B = 20, T = 8;
    if (!runs.length) return html`<p class="why">No merged entry ${D.days === 1 ? 'in the last day' : `in the last ${D.days} days`}.</p>`;
    const t0 = Date.parse(D.since), t1 = Date.parse(D.until), top = Math.max(...runs.map(r => r.seconds)) / 60 || 1;
    const x = at => (L + (W - L) * (Date.parse(at) - t0) / Math.max(1, t1 - t0)).toFixed(1);
    const y = s => (T + (H - T - B) * (1 - s / 60 / top)).toFixed(1);
    // A day's median sits at that day's last merge, the point a reader compares the next day against.
    const medians = D.by_day.map(d => ({ ...d, at: runs.filter(r => localDay(r.finished) === d.day).pop()?.finished }))
      .filter(d => d.at);
    return html`<svg class="lr-svg" viewBox="0 0 ${String(W)} ${String(H)}" role="img" aria-label="${`Lane time of ${plural(runs.length, 'merged entry', 'merged entries')} by finish, longest ${top.toFixed(1)} min`}">
      <line class="lr-axis" x1="${String(L)}" y1="${String(H - B)}" x2="${String(W)}" y2="${String(H - B)}"/>
      <line class="lr-axis" x1="${String(L)}" y1="${String(T)}" x2="${String(L)}" y2="${String(H - B)}"/>
      <text class="lr-tick" x="${String(L - 4)}" y="${String(T + 4)}" text-anchor="end">${top.toFixed(0)}m</text>
      <text class="lr-tick" x="${String(L - 4)}" y="${String(H - B)}" text-anchor="end">0</text>
      <text class="lr-tick" x="${String(L)}" y="${String(H - 4)}">${D.since.slice(0, 10)}</text>
      <text class="lr-tick" x="${String(W)}" y="${String(H - 4)}" text-anchor="end">${D.until.slice(0, 10)}</text>
      ${medians.length > 1 ? html`<polyline class="lr-median" points="${medians.map(d => `${x(d.at)},${y(d.median)}`).join(' ')}"/>` : ''}
      ${runs.map(r => html`<circle class="lr-run" cx="${x(r.finished)}" cy="${y(r.seconds)}" r="3"><title>${`${r.item ? `sd:${r.item}` : 'no item'} · ${r.repo} · ${mins(r.seconds)}`}</title></circle>`)}
    </svg>`;
  }
  const localDay = at => { const d = new Date(at); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`; };

  function draw(D) {
    put($('lr-window'), html`${WINDOWS.map(n => html`<button type="button" data-lrdays="${String(n)}" aria-pressed="${String(n === days)}">${n === 1 ? '1 day' : `${n} days`}</button>`)}`);
    if (!D || D.error) {
      put($('lr-state'), unknown(D ? D.error : 'the lane report did not arrive'));
      put($('lr-plot'), html``); put($('lr-body'), html``);
      say('Lane queue: not read.', ''); return;
    }
    listed = [...new Set([...D.repositories, ...chosen])].sort();
    put($('lr-repos'), html`<legend>Repositories <small>${chosen.size ? `${chosen.size} chosen` : 'all'}</small></legend>${listed.map(r => html`<label class="chk"><input type="checkbox" data-lrrepo="${r}"${chosen.has(r) ? html` checked` : ''}> <span>${r}</span></label>`)}`);
    put($('lr-state'), html``);
    put($('lr-plot'), plot(D));
    put($('lr-body'), D.repos.length ? html`${D.repos.map(r => html`<tr><td class="what">${r.repo}</td><td class="num">${String(r.ended)}</td><td class="num">${String(r.merged)}</td><td class="num hide-sm">${String(r.failed)}</td><td class="num hide-sm">${String(r.other)}</td><td class="num">${pct(r.share)}</td><td class="num">${mins(r.median)}</td><td class="num hide-sm">${mins(r.max)}</td><td class="num hide-sm">${mins(r.wait)}</td></tr>`)}`
      : html`<tr><td colspan="9" class="why">No lane entry ended in this window.</td></tr>`);
    const S = D.summary, where = chosen.size ? plural(chosen.size, 'repository', 'repositories') : 'every lane';
    say(S.ended ? `Lane queue, ${D.days === 1 ? 'last day' : `last ${D.days} days`}, ${where}: ${plural(S.merged, 'merge')} of ${plural(S.ended, 'ended entry', 'ended entries')} (${pct(S.share)}), median lane time ${mins(S.median)}, longest ${mins(S.max)}.`
      : `Lane queue, ${D.days === 1 ? 'last day' : `last ${D.days} days`}, ${where}: no entry ended.`,
      `Lane time runs from the run's start to its merge; wait from enqueue to that start. Entries count by their start${D.unreadable ? `; ${plural(D.unreadable, 'lane row')} did not read and ${D.unreadable === 1 ? 'is' : 'are'} not counted` : ''}.`);
  }

  async function load() {
    const ask = ++asked;
    const q = [`days=${days}`, ...[...chosen].sort().map(r => `repo=${encodeURIComponent(r)}`)].join('&');
    let D;
    try { D = await window.shell.getJSON(`/api/metrics/lane-runs?${q}`); } catch (e) { D = { error: e.message }; }
    if (ask === asked) draw(D);
  }

  document.addEventListener('DOMContentLoaded', () => {
    $('lr-window').addEventListener('click', e => {
      const b = e.target.closest('[data-lrdays]');
      if (b && +b.dataset.lrdays !== days) { days = +b.dataset.lrdays; load(); }
    });
    $('lr-repos').addEventListener('change', e => {
      const r = e.target.dataset && e.target.dataset.lrrepo;
      if (!r) return;
      if (e.target.checked) chosen.add(r); else chosen.delete(r);
      load();
    });
    load();
  });
  // Read again (sd:5638), the head button and its r key, is the page's one reread: metrics.js, loaded first, set it to
  // read the Metrics document; it reads this panel too, with the window and repositories it shows (review of
  // build/sd-4116). The shell reads window.PAGE_AGAIN at the click, so the wrap holds for every press.
  const metrics = window.PAGE_AGAIN;
  window.PAGE_AGAIN = { title: metrics ? metrics.title : 'Read the lane queue again',
    run: () => Promise.all([metrics ? metrics.run() : null, load()]).then(([done]) => done) };
})();
