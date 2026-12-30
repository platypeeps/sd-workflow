// Messages (sd:11382): the watchers' original messages, one group per watcher on a watch list: the core's, and each
// plugin's own (its `watchers` key). Each group names its `source`, the part that hands it over (sd:15850), whose
// /api/<source>/read takes its mark; `sources` holds each part's lists, mentions and digest. The Area pick (sd:15772) shows one area's groups: each carries `area`. A group opens to
// the summary its watcher keeps, then its messages, newest thread first, each thread's replies under its first message
// in the order they were sent. The read says which messages are new: those filed after the group's read mark, whatever
// their sent time. Mark read posts the group's `mark`, the newest new message this page shows, so it never clears one the
// list did not hold, on any of its pages; the store keeps the later of two marks, so a stale page moves nothing back.
window.PAGE_AREAS = true;
addEventListener('DOMContentLoaded', () => {
  const { html, put, plural } = window.markup;
  const $ = id => document.getElementById(id), S = () => window.shell;
  let D = null, mine = false, need = false, range = '';
  let all = null; // sd:16089: Expand all or Collapse all, kept over a redraw; null opens the groups with a new message.
  // sd:11997: Mentions me shows the group's `mentioned` list, the newest messages, read or not, whose text or author
  // names the operator by a name on the setting row the read names (`mentions.list`). The read matches before it limits,
  // so plain unread messages hide no mention. The view is read-only: Mark read posts the newest unread row of the
  // unfiltered page and would clear messages this view does not show. A group whose match read its newest rows only
  // (`mention_scan`, sd:15861) says how many.
  // sd:16090: Needs me shows `attention`, the new messages that wait on the operator, and Range keeps the messages sent
  // inside it, from `recent`, the newest sent: `messages` starts at the oldest unread one. Either is read-only for the same reason. The two chips are one choice: the second press takes over.
  const HOURS = { '1h': 1, '24h': 24, '7d': 168 };
  const filtered = () => mine || need || !!range;
  const within = at => Date.now() - Date.parse(at) <= HOURS[range] * 3600e3;
  const shown = g => (mine ? g.mentioned : need ? g.attention : range ? g.recent : g.messages)
    .filter(m => !range || within(m.at));
  const none = g => range ? 'No such message in this range.' : need ? g.attention_cut ? 'None of the newest new messages waits for you; older ones were not checked.' : 'No new message here waits for you.' : !mine ? 'No messages filed yet.'
    : g.mention_scan ? `None of its newest ${g.mention_scan} messages mentions you.` : 'No message here mentions you.';
  const when = iso => { const d = new Date(iso);
    return isNaN(d) ? String(iso || '') : d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', timeZoneName: 'short' }); };
  // Threads: a message's thread is its parent's id; a reply whose parent this page does not hold stands alone.
  function threads(ms) {
    const ids = new Set(ms.map(m => m.source_id)), by = new Map();
    for (const m of ms) {
      const key = m.thread && ids.has(m.thread) ? m.thread : m.source_id;
      if (!by.has(key)) by.set(key, { root: null, replies: [], last: '' });
      const t = by.get(key);
      if (m.source_id === key) t.root = m; else t.replies.push(m);
      if (m.at > t.last) t.last = m.at;
    }
    return [...by.values()].map(t => ({ ...t, replies: t.replies.sort((a, b) => a.at < b.at ? -1 : a.at > b.at ? 1 : 0) }))
      .sort((a, b) => a.last < b.last ? 1 : a.last > b.last ? -1 : 0);
  }
  // sd:16106: a group's threads over the shared pager, a page per source's watcher; the pager shows once there is a second page.
  const PAGES = Object.create(null), keyOf = g => `${g.source}/${g.watcher}`, pageAt = g => PAGES[keyOf(g)] ||= { page: 1, size: S().list.SIZES[0] };
  const firstPages = () => Object.values(PAGES).forEach(p => { p.page = 1; });
  const paged = n => n > S().list.SIZES[0];
  function page(g) {
    const all = threads(shown(g)), st = pageAt(g);
    return html`<ol class="msg-list">${S().list.pageOf(all, st).map(t => html`<li>${t.root ? one(t.root) : ''}${
      t.replies.length ? html`<ol>${t.replies.map(r => html`<li>${one(r)}</li>`)}</ol>` : ''}</li>`)}</ol>${paged(all.length) ? S().list.pager(all.length, st, 'threads') : ''}`;
  }
  // A page press redraws its group's list (e.currentTarget) alone: every group stays as open or shut as the reader left it.
  const turn = (e, g) => { if (!S().list.paging(e, pageAt(g))) return false; S().list.keepFocus(e, () => put(e.currentTarget, page(g))); return true; };
  const one = m => html`<div class="msg${m.own ? ' own' : ''}${m.new ? ' new' : ''}">
    <span class="meta"><b>${m.own ? 'You' : m.author || 'someone'}</b> · ${when(m.at)}${m.thread && m.thread !== m.source_id ? ' · reply' : ''}${
      /^https:\/\//.test(m.url || '') ? html` · <a href="${m.url}" rel="noopener noreferrer" target="_blank">open</a>` : ''}</span>
    <p class="text">${m.text}</p></div>`;
  function group(g) {
    const ms = shown(g), n = threads(ms).length;
    return html`<details class="msg-group" data-watcher="${g.watcher}"${(all ? all === 'open' : filtered() ? ms.length : g.unread) ? html` open` : ''}>
      <summary>${g.watcher} ${g.unread ? html`<span class="count" title="${plural(g.unread, 'new message')}">${g.unread} new</span> ` : ''}<span class="n">${
        plural(ms.length, mine ? 'mention' : 'message')}${paged(n) && n < ms.length ? ` in ${plural(n, 'thread')}` : ''}${mine && g.mention_scan ? ` in its newest ${g.mention_scan} messages` : ''}${range && !mine && !need && g.recent_cut && within(g.recent_cut) ? ', the newest; older ones in this range are not shown' : ''}${need && g.attention_cut ? ', older new ones not checked' : ''}${g.more && !filtered() ? `, ${g.more} more new after Mark read` : ''}</span></summary>
      ${g.summary ? html`<p class="msg-summary">${g.summary}</p>` : html`<p class="why">The watcher has kept no summary.</p>`}
      ${g.mark && !filtered() ? html`<p class="msg-tools"><button class="btn sm quiet" type="button" data-source="${g.source}" data-read="${g.watcher}" data-to="${g.mark}">Mark read${paged(n) ? ' on every page' : ''}</button></p>` : ''}
      ${ms.length ? html`<div class="page-of" data-of="${keyOf(g)}">${page(g)}</div>`
        : html`<p class="why">${none(g)}</p>`}</details>`;
  }
  function draw() {
    if (!D) return;
    const groups = D.watchers.filter(g => S().view.inArea(g)), on = D.sources, lists = on.filter(s => s.mentions).map(s => s.mentions);
    const skipped = lists.flatMap(m => m.problems), problems = on.flatMap(s => s.problems), G = on.filter(s => s.digest);
    S().view.areaCounts(D.watchers);
    const unread = groups.reduce((n, g) => n + g.unread, 0), match = groups.reduce((n, g) => n + shown(g).length, 0);
    $('sub').textContent = !on.length ? 'No messages to show' : D.watchers.length ? `${plural(groups.length, 'watcher')} · ${unread} new${
      filtered() ? ` · ${match} ${mine ? 'mention you' : need ? 'need you' : 'in this range'}; Mark read works with the filters off` : ''}` : 'No watchers listed';
    // sd:13441: each source's newest digest brief, on one line under the heading; none filed, no line. Its new mark goes
    // with the Briefs plugin, which holds the read mark that clears it (sd:16354).
    $('digest').hidden = !G.length;
    put($('digest'), html`${G.map(({ name, digest: d }) => html`<a href="${S().briefHref(d.item)}">${name} digest ${d.date}</a>${d.new && (!window.SHELL_PAGES || window.SHELL_PAGES.Briefs) ? html` <span class="count">new</span>` : ''} `)}`);
    put($('tools'), !on.length ? html`` : html`<button class="chip" type="button" data-need="1" aria-pressed="${String(need)}" title="New messages that name you or answer a thread you wrote in, with nothing from you since">Needs me</button>${
      S().list.range('range', ['', ...Object.keys(HOURS)], range)}${lists.some(m => m.names) ? html`<button class="chip" type="button" data-mine="1" aria-pressed="${String(mine)}">Mentions me</button>${
      skipped.length ? html` <span class="why">The mention list has lines it skips: ${skipped.join('; ')}.</span>` : ''}`
      : lists.map(m => html`<p class="why">To show only messages that mention you, list your Slack handle, user id or name on <a href="/settings#f-${m.list}">Settings</a>.</p>`)}${
      groups.length ? html`<span class="msg-folds"><button class="linkbtn" type="button" data-all="open">Expand all</button><button class="linkbtn" type="button" data-all="shut">Collapse all</button></span>` : ''}`);
    put($('groups'), html`${problems.length ? html`<p class="why">The watch list has lines no watcher reads: ${problems.join('; ')}.</p>` : ''}${
      groups.length ? groups.map(group) : D.watchers.length ? html`<p class="why">No watcher of this area is on a watch list. A plugin lists its own in its watchers key, on <a href="/settings">Settings</a>.</p>`
        : on.filter(s => s.list).map(s => html`<p class="why">No watcher is on the watch list. <a href="/settings#f-${s.list}">Settings</a> lists one name per line.</p>`)}`);
  }
  const reading = S().read({ source: '/api/messages', what: 'the messages',
    adopt: doc => { D = doc; return { objects: [] }; }, clear: () => { D = null; put($('groups'), html``); },
    draw, current: () => null, first: () => null, select() {}, unselect() {} });
  document.addEventListener('shell:area', draw);
  $('tools').addEventListener('click', e => {
    const to = s => e.target.closest?.(s);
    if (to('[data-mine]')) { mine = !mine; need = false; firstPages(); draw(); $('tools').querySelector?.('[data-mine]')?.focus(); return; }
    if (to('[data-need]')) { need = !need; mine = false; firstPages(); draw(); $('tools').querySelector?.('[data-need]')?.focus(); return; }
    const fold = to('[data-all]'); if (!fold) return;
    all = fold.dataset.all; draw(); $('tools').querySelector?.(`[data-all="${all}"]`)?.focus();
  });
  $('tools').addEventListener('change', e => {
    if (e.target.dataset?.pick !== 'range') return;
    range = e.target.value; firstPages(); draw(); $('tools').querySelector?.('[data-pick="range"]')?.focus();
  });
  $('groups').addEventListener('click', async e => {
    const box = e.target.closest?.('.page-of'), of = box && D?.watchers.find(g => keyOf(g) === box.dataset.of);
    if (of && turn({ target: e.target, currentTarget: box }, of)) return;
    const b = e.target.closest && e.target.closest('button[data-read]');
    // A button drawn before a filter went on: its mark would clear what the view does not show.
    if (!b || filtered()) return;
    b.disabled = true;
    try {
      await S().post(`/api/${b.dataset.source}/read`, { watcher: b.dataset.read, to: Number(b.dataset.to) });
      reading.reread();
    } catch (err) { b.disabled = false; S().toast(`${b.dataset.read} not marked read: ${err.message}`); }
  });
  reading.load();
  window.PAGE_AGAIN = { title: 'Read the messages again', run: () => reading.load() };
});
