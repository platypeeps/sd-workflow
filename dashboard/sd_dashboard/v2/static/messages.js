// Messages (sd:11382): the watchers' original messages, one group per watcher on a watch list: the core's, and each
// plugin's own (its `watchers` key). The Area pick (sd:15772) shows one area's groups: each carries `area`. A group opens to
// the summary its watcher keeps, then its messages, newest thread first, each thread's replies under its first message
// in the order they were sent. The read says which messages are new: those filed after the group's read mark, whatever
// their sent time. Mark read posts the group's `mark`, the newest new message this page shows, so it never clears one the
// page did not show; the store keeps the later of two marks, so a stale page moves nothing back.
window.PAGE_AREAS = true;
addEventListener('DOMContentLoaded', () => {
  const { html, put, plural } = window.markup;
  const $ = id => document.getElementById(id), S = () => window.shell;
  let D = null, mine = false;
  // sd:11997: Mentions me shows the group's `mentioned` list, the newest messages, read or not, whose text or author
  // names the operator by a name on the setting row the read names (`mentions.list`). The read matches before it limits,
  // so plain unread messages hide no mention. The view is read-only: Mark read posts the newest unread row of the
  // unfiltered page and would clear messages this view does not show. A group whose match read its newest rows only
  // (`mention_scan`, sd:15861) says how many.
  const shown = g => mine ? g.mentioned : g.messages;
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
  const one = m => html`<div class="msg${m.own ? ' own' : ''}${m.new ? ' new' : ''}">
    <span class="meta"><b>${m.own ? 'You' : m.author || 'someone'}</b> · ${when(m.at)}${m.thread && m.thread !== m.source_id ? ' · reply' : ''}${
      /^https:\/\//.test(m.url || '') ? html` · <a href="${m.url}" rel="noopener noreferrer" target="_blank">open</a>` : ''}</span>
    <p class="text">${m.text}</p></div>`;
  function group(g) {
    const ms = shown(g);
    return html`<details class="msg-group" data-watcher="${g.watcher}"${g.unread ? html` open` : ''}>
      <summary>${g.watcher} ${g.unread ? html`<span class="count" title="${plural(g.unread, 'new message')}">${g.unread} new</span> ` : ''}<span class="n">${
        plural(ms.length, mine ? 'mention' : 'message')}${mine && g.mention_scan ? ` in its newest ${g.mention_scan} messages` : ''}${g.more && !mine ? `, ${g.more} more new after Mark read` : ''}</span></summary>
      ${g.summary ? html`<p class="msg-summary">${g.summary}</p>` : html`<p class="why">The watcher has kept no summary.</p>`}
      ${g.mark && !mine ? html`<p class="msg-tools"><button class="btn sm quiet" type="button" data-read="${g.watcher}" data-to="${g.mark}">Mark read</button></p>` : ''}
      ${ms.length ? html`<ol class="msg-list">${threads(ms).map(t => html`<li>${t.root ? one(t.root) : ''}${
        t.replies.length ? html`<ol>${t.replies.map(r => html`<li>${one(r)}</li>`)}</ol>` : ''}</li>`)}</ol>`
        : html`<p class="why">${!mine ? 'No messages filed yet.' : g.mention_scan ? `None of its newest ${g.mention_scan} messages mentions you.` : 'No message here mentions you.'}</p>`}</details>`;
  }
  function draw() {
    if (!D) return;
    const groups = D.watchers.filter(g => S().view.inArea(g)), M = D.mentions;
    S().view.areaCounts(D.watchers);
    const unread = groups.reduce((n, g) => n + g.unread, 0), mentioning = groups.reduce((n, g) => n + g.mentioned.length, 0);
    $('sub').textContent = D.watchers.length ? `${plural(groups.length, 'watcher')} · ${unread} new${
      mine ? ` · ${mentioning} mention you; Mark read works with Mentions me off` : ''}` : 'No watchers listed';
    // sd:13441: the newest Slack Daily Digest brief, one line under the heading; none filed, no line.
    const G = D.digest;
    $('digest').hidden = !G;
    put($('digest'), G ? html`<a href="${S().briefHref(G.item)}">Slack digest ${G.date}</a>${G.new ? html` <span class="count">new</span>` : ''}` : html``);
    put($('tools'), M.names ? html`<button class="chip" type="button" data-mine="1" aria-pressed="${String(mine)}">Mentions me</button>${
      M.problems.length ? html` <span class="why">The mention list has lines it skips: ${M.problems.join('; ')}.</span>` : ''}`
      : html`<p class="why">To show only messages that mention you, list your Slack handle, user id or name on <a href="/settings#f-${M.list}">Settings</a>.</p>`);
    put($('groups'), html`${D.problems.length ? html`<p class="why">The watch list has lines no watcher reads: ${D.problems.join('; ')}.</p>` : ''}${
      groups.length ? groups.map(group) : D.watchers.length ? html`<p class="why">No watcher of this area is on a watch list. A plugin lists its own in its watchers key, on <a href="/settings">Settings</a>.</p>`
        : html`<p class="why">No watcher is on the watch list. <a href="/settings#f-${D.list}">Settings</a> lists one name per line.</p>`}`);
  }
  const reading = S().read({ source: '/api/messages', what: 'the messages',
    adopt: doc => { D = doc; return { objects: [], state: null }; }, clear: () => { D = null; put($('groups'), html``); },
    draw, current: () => null, first: () => null, select() {}, unselect() {} });
  document.addEventListener('shell:area', draw);
  $('tools').addEventListener('click', e => {
    if (!(e.target.closest && e.target.closest('[data-mine]'))) return;
    mine = !mine; draw();
  });
  $('groups').addEventListener('click', async e => {
    const b = e.target.closest && e.target.closest('button[data-read]');
    // A button drawn before Mentions me went on: its mark would clear what the view does not show.
    if (!b || mine) return;
    b.disabled = true;
    try {
      await S().post('/api/messages/read', { watcher: b.dataset.read, to: Number(b.dataset.to) });
      reading.reread();
    } catch (err) { b.disabled = false; S().toast(`${b.dataset.read} not marked read: ${err.message}`); }
  });
  reading.load();
  window.PAGE_AGAIN = { title: 'Read the messages again', run: () => reading.load() };
});
