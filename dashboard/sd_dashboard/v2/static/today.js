// Today v2 (sd:2110): the page script. It loads before shell.js, which reads what it declares.
// pack sd:7084: the annunciator heads Needs you (sd:15983); the rail switches Needs you, Queue, Since yesterday and Timeline, each
// a view-<id> panel, from /api/now (now_screen.document); Queue reads the lane and build documents too (pack sd:7234). A lamp that filters Needs you shows that view.
// Needs you is the document's `needs`: every fact that asks for an act, ranked in the bands, a kind of many rows folded into
// one group row. A group opens in place to its first rows, then "N more". A lamp or an intent shows only its rows; the
// Shapeshift bar's text filters the same list. The badge is the read's own (now_screen._attention), the tally's count.
// A snoozed row (sd:1896) is in the document's `snoozed`: snooze.js draws it under the list with its Unsnooze.
// Markup is html`…` from markup.js: every value put in it is escaped, and put() is the only way into the page.
// moved:start
// sd:5781: an old address of a view that moved opens the view's new page, keeping its query (?row=). sd:5921: an old Today
// view (#view=now|work|inbox|status) is this page now, so its hash leaves the address. sd:15785: the GitHub page is its
// plugin's, at the address the registry gives (SHELL_PAGES); without the plugin nothing serves it, so that hash stays. sd:16363: Tickets too, and Decide (sd:16357).
{
  const was = (/^#view=([a-z]+)$/.exec(location.hash) || [])[1], github = window.SHELL_PAGES?.GitHub, tickets = window.SHELL_PAGES?.Tickets, decide = window.SHELL_PAGES?.Decide;
  const moved = { decisions: decide && `${decide}#view=decisions`, github: github && `${github}#view=pulls`, issues: tickets && `${tickets}#view=issues` }[was];
  if (moved) location.replace(moved.replace('#', `${location.search}#`));
  else if (['now', 'work', 'inbox', 'status'].includes(was)) history.replaceState(null, '', `/today${location.search}`);
  // pack sd:7234: Queues and In motion are the Queue view now.
  else if (was === 'queues' || was === 'motion') history.replaceState(null, '', `/today${location.search}#view=queue`);
}
// moved:end
// What the bar's text filters on the views with a table: on the Queue not the folded Running now table (sd:15855).
window.PAGE_FILTER = { needs: 'needs you', queue: 'queue' };
// pack sd:7218: what runs now comes second, after Needs you; pack sd:7234: the Queue view holds it, In motion folded in.
window.PAGE_VIEWS = [{ id: 'needs', label: 'Needs you', key: 'n' }, { id: 'queue', label: 'Queue', key: 'q' },
  { id: 'digest', label: 'Since yesterday', key: 'y' }, { id: 'timeline', label: 'Timeline', key: 't' }];
// sd:14637: each documents.conf pin| line served now (TODAY_PINS, /ui/sections.js) is one more view, after the four: a
// panel with its label and a link, made here before shell.js reads the panels. Its frame goes in on its first show.
window.TODAY_PINNED = [];
{
  const { html, put } = window.markup;
  const main = document.querySelector('main'), used = new Set(window.PAGE_VIEWS.map(v => v.key));
  const pins = Array.isArray(window.TODAY_PINS) ? window.TODAY_PINS : [];
  // A pin of a document root named as a plugin page's route is that page's view (sd:15772), so Today draws none.
  const theirs = href => (window.SHELL_PLUGINS || []).some(q => href.startsWith(`/documents${q.route}/`));
  pins.forEach(p => {
    if (!main || !p || !/^pin-[a-z0-9-]+$/.test(p.id) || typeof p.label !== 'string' || !p.label
      || typeof p.href !== 'string' || !p.href.startsWith('/documents/') || theirs(p.href) || window.PAGE_VIEWS.some(v => v.id === p.id)) return;
    const key = [...p.label.toLowerCase()].find(c => /[a-z]/.test(c) && !used.has(c));
    used.add(key);
    window.PAGE_VIEWS.push({ id: p.id, label: p.label, key });
    window.TODAY_PINNED.push({ id: p.id, label: p.label, href: p.href });
    put(main, html`<section class="pinned" id="view-${p.id}" aria-labelledby="${p.id}-h" hidden>
      <h2 id="${p.id}-h">${p.label}</h2>
      <p class="why"><span id="${p.id}-at"></span> <a href="${p.href}" target="_blank" rel="noopener noreferrer">Open in its own tab</a></p>
      <div class="frame" id="${p.id}-frame"></div></section>`, 'append');
  });
}
(() => {
  // The rail's map (built sections, and the old screen each unported one opens) is /ui/sections.js, loaded before this.
  // Capture (n) and the field's task mode file through the shell's default capture (sd:3520): POST /api/items.

  // now_screen bands → design.md state grammar.
  const STATE = { broken: 'warning', look: 'caution', queued: 'queued' };
  const GLYPH = { warning: '■', caution: '▲', queued: '◌', ok: '●', unknown: '▨' };
  // Each source's label, icon, and the page that shows it in full, with that page's name (sd:3402); jobs are Jobs' (sd:15977).
  // sd:15785: pull requests are the GitHub plugin's page, so the link is there only where that page is (SHELL_PAGES).
  // sd:15865: Repos is a plugin's page too.
  const GITHUB = window.SHELL_PAGES?.GitHub, REPOS = window.SHELL_PAGES?.Repos;
  // sd:16354: Briefs is a built-in plugin; with it off, Today has no brief to draw, nor a lane or a chip for them.
  const BRIEFS = !window.SHELL_PAGES || !!window.SHELL_PAGES.Briefs;
  // sd:16357: with the Decide plugin off no link goes to it.
  const DECIDE = !window.SHELL_PAGES || !!window.SHELL_PAGES.Decide;
  // sd:16360: Jobs is a built-in plugin; with it off its jobs and reports stay here, with their commands and no link.
  const JOBS = !window.SHELL_PAGES || !!window.SHELL_PAGES.Jobs;
  if (!DECIDE) document.getElementById('foot-decide').remove();
  // sd:16361: and the Machines plugin.
  const MACHINES = !window.SHELL_PAGES || !!window.SHELL_PAGES.Machines;
  if (!MACHINES) document.getElementById('foot-machines').remove();
  // The Activity plugin's (sd:16359): off, nothing answers /api/activity, so the Timeline draws none of its lanes and reads none.
  const ACTIVITY = !window.SHELL_PAGES || !!window.SHELL_PAGES.Activity;
  const SRC = { jobs: ['Jobs', 'activity', JOBS ? '/jobs#view=jobs' : '', 'Schedules'], prs: ['Pull requests', 'git-pull-request', GITHUB ? `${GITHUB}#view=pulls` : '', 'GitHub'], sessions: ['Sessions', 'bot', MACHINES ? '/machines#view=sessions' : '', 'Machines'], repos: ['Repos', 'hard-drive-download', REPOS || '', 'Repos'],
    lane: ['Lane', 'git-merge', '/today#view=queue', 'Queue'], reports: ['Reports', 'file-text', JOBS ? '/jobs#view=reports' : '', 'Jobs'], mail: ['Mail', 'mail', '', ''], tasks: ['Tasks', 'list-checks', '/tasks', 'Tasks'], briefs: ['Briefs', 'book-open', '/briefs', 'Briefs'],
    queues: ['Decision queues', 'inbox', '', ''] };
  const TYPE = { job: 'job', pr: 'pull request', ahead: 'repo', dirty: 'repo', pinned: 'repo', worktree: 'sessions', dark: 'collector', item: 'work item',
    report: 'report', mail: 'mail thread', lane: 'lane entry', flaky: 'flaky head', group: 'group', triage: 'decision queues' };
  const KIND = { job: 'Job', pr: 'Pull request', ahead: 'Repo', dirty: 'Repo', pinned: 'Repo', worktree: 'Sessions', dark: 'Collector', item: 'Work item',
    report: 'Report', mail: 'Mail', lane: 'Lane entry', flaky: 'Flaky head', group: 'Group', triage: 'Decision queues' };
  // A group row's command type: the briefs and the flaky heads (pack sd:7663) have their own acts; the rest are work items.
  const GROUP = { 'group:flaky': 'flaky group' };
  // The intents (sd:5921): views over the one list, not tabs. Each says which rows it keeps.
  const INTENTS = [['fix', 'Fix', r => r.band === 'broken'], ['reply', 'Reply', r => ['reports', 'mail', 'pulls'].includes(r.lamp)],
    ['ship', 'Ship', r => r.kind === 'lane' || r.id === 'group:ready' || r.state === 'ready_to_send'], ...(BRIEFS ? [['read', 'Read', r => r.source === 'briefs']] : [])];
  const SHOWN = 5; // a group's members before "N more"
  const { html, put } = window.markup;
  const I = n => html`<svg class="i" aria-hidden="true"><use href="#i-${n}"/></svg>`;

  let DOC = null, NEEDS = [], ALL = new Map(), OTHER = new Map(), SNOOZED = [], ACTIVE = null, srcFilter = null, intent = null, query = '', picked = [];
  // sd:15983: Running now draws from RUN, the newest /api/now answer: the page's own read, or the one each Queue read starts
  // beside its documents (readRun). RUN null: runWhy says why it was not read. runN numbers the reads and runOut is the
  // newest that failed: an answer from before a failure brings nothing back. runBy is the read RUN came from: the server
  // stamps to the second, so of two answers with one time the later asked wins.
  let RUN = null, runWhy = '', runN = 0, runOut = 0, runBy = 0;
  const runDoc = (doc, n) => {
    if (Date.parse(doc.now) && (!RUN || doc.now > RUN.now || (doc.now === RUN.now && n >= runBy))) { RUN = doc; runBy = n; }
  };
  // pack sd:7271: the Queue view's suggested rows, keyed by item number as Tasks keys a task (?row=<id>): SUGG is each one
  // the read suggests, SROW its /api/tasks row once its Details were read, and TD the Tasks page's Details (task-details.js).
  // TASKS is every /api/tasks row in TD's task shape (setTasks): a suggested row's task before
  // its Details are read, so its status commands are on from the start (pack sd:7334).
  // PARKI is the parked tasks the Parked box shows (sd:9247), adopted so their rows act.
  let SUGG = new Map(), PARKI = new Map(), ADVI = new Map(), TASKS = new Map(), TD = null;
  // sd:10915: ADV is the advisory items the Queue view hides: /api/now's `advisories.ids` while its toggle (the setting row
  // dashboard.queue_advisories) is off. A read that failed hides none. Suggested and Parked leave them out.
  let ADV = new Set();
  const advHidden = doc => { const a = (doc || {}).advisories; return a && !a.error && !a.show ? new Set((a.ids || []).map(Number)) : new Set(); };
  // A task row's own `advisory` flag hides it too while the filter is off: a refresh of /api/tasks can bring one filed
  // after /api/now's ids were read (sd:10915 lane review).
  const advRowOff = () => { const a = (DOC || {}).advisories; return !!a && !a.error && !a.show; };
  // Lane review of sd:12211: a count press shows or hides advisory rows in this view alone (qOnly), never the
  // fleet-wide row; the row holds otherwise.
  const advOff = () => qOnly ? qOnly !== 'advisory' : advRowOff();
  const advTask = t => ADV.has(Number(t.id)) || (!!t.advisory && advOff());
  // sd:13977 review: SAT holds, per SROW row, the count of tasks reads answered (QV.tasksAt) when its Details
  // answered; only a tasks read that answers after it may replace it, not the same one compared again.
  const SROW = new Map(), SAT = new Map();
  const listedTask = k => PARKI.get(k) || ADVI.get(k) || (SUGG.has(k) ? TASKS.get(k) : undefined);
  const isItem = id => SUGG.has(id) || PARKI.has(id) || ADVI.has(id), taskOf = k => SROW.get(k) || listedTask(k);
  const OPEN = new Set(), FULL = new Set(); // the groups opened, and the ones showing every member
  const $ = id => document.getElementById(id);
  const row = () => new URLSearchParams(location.search).get('row'); // the selected row
  const low = s => String(s || '').toLowerCase();
  const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
  const SR = text => html`<span class="sr">${text}</span>`;
  const COLS = html`<tr><th class="g">${SR('State')}</th><th>What</th><th>Why · next step</th><th>Source</th><th class="num">Age</th><th class="act">${SR('Actions')}</th></tr>`;

  // Age: a row's time against the read's, in the largest whole unit. A row with no time has none.
  function age(at) {
    const t = Date.parse(String(at || '').replace(' ', 'T')), now = Date.parse(DOC.now);
    if (!at || isNaN(t) || isNaN(now)) return '';
    const m = Math.max(0, Math.round((now - t) / 6e4));
    return m < 60 ? `${m}m` : m < 2880 ? `${Math.round(m / 60)}h` : `${Math.round(m / 1440)}d`;
  }
  // A row passes the lamp, the intent and the text; a group passes when it or any member does.
  function passes(r) {
    const one = x => (!srcFilter || x.lamp === srcFilter) && (!intent || INTENTS.find(i => i[0] === intent)[2](x))
      && (!query || low(`${x.what} ${x.detail} ${x.source}`).includes(query));
    return one(r) || (r.members || []).some(one);
  }

  function facts(r) {
    const f = { Detail: r.detail, Source: SRC[r.source]?.[0] || r.source, Band: `${STATE[r.band]} · rank ${r.rank}`, Id: r.id };
    if (r.retry) f['Retry line'] = r.retry;
    if (r.cli) f.Command = r.cli; // sd:9316: Why · next step stays one plain line; its command shows here
    return f;
  }

  // One selection (sd:5654): pick names the row in ?row=, marks it alone aria-selected, puts its Details and makes it the
  // shell's selection.
  function pick(id, draw, open) {
    mark(id);
    put($('details'), draw());
    shell.commands.select(id);
    const u = new URL(location.href); u.searchParams.set('row', id); history.replaceState(null, '', u);
    $('details').setAttribute('data-swap', ''); requestAnimationFrame(() => $('details').removeAttribute('data-swap'));
    if (open) shell.openPane('tab-details');
  }
  const listed = id => ALL.has(id) || OTHER.has(id) || QOTHER.has(id) || isItem(id);
  const day = iso => String(iso || '').slice(0, 10), hm = iso => String(iso || '').slice(11, 16);
  // sd:11406: a timeline time shows in the zone display.timezone names (the document's `zone`), else the browser's own,
  // with the zone's short name. A zone the browser does not know shows the browser's own rather than no time.
  const zoned = (iso, o) => { const at = new Date(iso), z = DOC && DOC.zone && DOC.zone.name || undefined;
    try { return at.toLocaleString([], { ...o, timeZone: z }); } catch (e) { return at.toLocaleString([], o); } };
  // sd:11509: the day track's axis reads the same zone, so its 00:00 is the popups' 00:00.
  const zoneFormat = o => { const z = DOC && DOC.zone && DOC.zone.name || undefined;
    try { return new Intl.DateTimeFormat([], { ...o, timeZone: z }); } catch (e) { return new Intl.DateTimeFormat([], o); } };
  const whenAt = iso => zoned(iso, { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZoneName: 'short' });
  const tipAt = iso => zoned(iso, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZoneName: 'short' });

  function details(r) {
    const s = STATE[r.band], head = html`<p class="kind"><span class="g-${s}" aria-hidden="true">${GLYPH[s]}</span> ${KIND[r.kind] || r.kind} · ${s}</p>`;
    const act = html`<h3>Act</h3>${shell.commands.bar(r.id)}`;
    if (r.group) return html`${head}<h2>${r.what}</h2><p class="why">${r.detail}</p>
      <ul class="members">${r.members.slice(0, 10).map(m => html`<li>${m.item ? html`<a href="${shell.itemHref(m.item)}">${m.what}</a>` : m.what}<span class="via">${m.detail}</span></li>`)}</ul>
      ${r.members.length > 10 ? html`<p class="why">${r.members.length - 10} more; open the group in the list for each.</p>` : ''}${act}`;
    if (r.kind === 'report') return html`${head}<h2>${r.title}</h2>
      <dl><dt>Filed</dt><dd>${day(r.at)} ${hm(r.at)} UTC</dd><dt>Job</dt><dd>${r.job || 'not recorded'}</dd>
        <dt>Host</dt><dd>${r.host || 'not recorded'}</dd><dt>Exit</dt><dd>${r.exit ?? 'not recorded'}</dd>
        ${r.repeats ? html`<dt>Repeats</dt><dd>${r.repeats}</dd>` : ''}<dt>Item</dt><dd><a href="${shell.itemHref(r.item)}">#${r.item}</a></dd>
        ${r.claim ? html`<dt>Taken</dt><dd>${r.claim}</dd>` : ''}</dl>
      ${r.basis ? html`<h3>Why</h3><div class="mailbody">${r.basis}</div>` : ''}
      <h3>Log${r.cut ? ' · last lines' : ''}</h3><div class="mailbody">${r.body || 'no text kept'}</div>
      <p class="why">Acknowledge closes the report, not the fault. The next failure opens a new one.</p>${act}`;
    if (r.kind === 'mail') return html`${head}<h2><a href="${r.url}">${r.subject || '(no subject)'}</a></h2>
      <dl><dt>From</dt><dd>${r.who || 'not recorded'}</dd><dt>Repo</dt><dd>${r.repo}</dd><dt>Sent</dt><dd>${r.at}</dd></dl>${act}`;
    if (r.kind === 'lane') return html`${head}<h2><a href="${shell.itemHref(r.item)}">sd:${r.item} ${r.title}</a></h2>
      <dl><dt>Repo</dt><dd>${r.repo}</dd><dt>Why</dt><dd>${r.detail}</dd><dt>Head</dt><dd>${r.head || 'not recorded'}</dd>
        <dt>Ended</dt><dd>${r.at || 'not recorded'}</dd><dt>Merge</dt><dd>${r.runner_merge}</dd></dl>
      <p><a href="#view=queue">Open the lane in Queue</a></p>${act}`;
    // pack sd:7663: a flaky head, Metrics' Flaky tests row until then. Flakiness is per head: no store names the test.
    if (r.kind === 'flaky') return html`${head}<h2>${r.item ? html`<a href="${shell.itemHref(r.item)}">sd:${r.item} ${r.title}</a>` : r.what}</h2>
      <dl><dt>Repo</dt><dd>${r.repo}</dd><dt>Head</dt><dd>${r.head.slice(0, 12)}</dd>
        <dt>Gate failed</dt><dd>${r.failed.map(t => `${day(t)} ${hm(t)} UTC`).join(' · ')}</dd><dt>Passed</dt><dd>${day(r.passed)} ${hm(r.passed)} UTC · ${r.status}</dd></dl>
      <p class="why">The gate failed at this head, then passed at it with no new commit: a test that fails by chance. No store names the test.</p>${act}`;
    if (r.kind === 'item') return html`${head}<h2><a href="${shell.itemHref(r.item)}">${r.what}</a></h2>
      <dl><dt>Status</dt><dd>${r.state}</dd><dt>Due</dt><dd>${r.due || html`<span class="ph">none</span>`}</dd>
        ${r.repo ? html`<dt>Repo</dt><dd>${r.repo}</dd>` : ''}${r.item_kind ? html`<dt>Kind</dt><dd>${r.item_kind}</dd>` : ''}<dt>Id</dt><dd>sd:${r.item}</dd></dl>${act}`;
    return html`${head}<h2>${r.what}</h2>
      <dl>${Object.entries(facts(r)).map(([k, v]) => html`<dt>${k}</dt><dd>${v}</dd>`)}<dt>Read</dt><dd><time class="rel" data-long datetime="${DOC.now}"></time></dd></dl>
      ${SRC[r.source]?.[2] ? html`<p><a href="${SRC[r.source][2]}">Open ${SRC[r.source][0]} in ${SRC[r.source][3]}</a></p>` : ''}${act}`;
  }
  // An item row's Details are the Tasks page's: drawn from the row its /api/tasks/<id> reading names, read again on
  // each select, so a read of Today shows the item as it is now. Until the reading answers they say it is being read.
  function pickItem(id, open) {
    pick(id, () => html``, open);
    TD.renderDetails();
    TD.redrawDet(Number(id));
  }
  function select(id, open) {
    if (isItem(id)) return pickItem(id, open);
    const r = ALL.get(id), o = OTHER.get(id) || QOTHER.get(id);
    if (!r) return o && pick(id, o.draw, open);
    pick(id, () => details(r), open);
    shell.suggest([`Why is ${r.what.split(' ')[0]} on this list?`, 'What else changed around this time?', 'Rank what I should do in the next hour']);
  }

  // The rows outside Needs you (sd:6714): the Queue view's live items and build runs and the day track's marks. A click selects
  // each as a Needs you row: its object for the shell's commands and how its Details draw. A job or brief mark whose row
  // left Needs you (snoozed, seen, or cleared by a later read) says so in Details.
  const markId = m => m.lane === 'landed' ? `landed:${m.item}` : m.lane === 'live' ? `live:${m.item}` : m.id;
  function others(doc) {
    const found = new Map(), runs = (doc.builders || {}).rows || [], T = doc.track || {}, live = new Map();
    ((doc.active || {}).rows || []).forEach(r => { if (!live.has(r.item)) live.set(r.item, []); live.get(r.item).push(r); });
    live.forEach((rows, item) => {
      const b = runs.find(x => x.items.some(it => it.item === item)), n = b && b.items.find(it => it.item === item).build;
      found.set(`live:${item}`, { obj: { type: 'live item', label: `#${item} ${rows[0].title}`, item, revision: rows[0].revision, itemKind: rows[0].item_kind, run: b && b.run, n },
        draw: () => liveDetails(item, rows, b, n) });
    });
    runs.forEach(b => found.set(`run:${b.run}`, { obj: { type: 'build run', label: `Build run ${b.run}` }, draw: () => runDetails(b) }));
    (T.landed || []).forEach(m => found.set(`landed:${m.item}`, { obj: { type: 'delivered item', label: m.what, item: m.item }, draw: () => landedDetails(m) }));
    [['jobs', 'Job', SRC.jobs[2], 'Schedules'], ['briefs', 'Brief', '/briefs', 'Briefs']].forEach(([k, kind, href, where]) => (T[k] || [])
      .filter(m => !ALL.has(m.id)).forEach(m => found.set(m.id, { obj: { type: 'day mark', label: m.what }, draw: () => html`<p class="kind"><span class="g-unknown" aria-hidden="true">${GLYPH.unknown}</span> ${kind} · not listed</p>
        <h2>${m.what}</h2><dl><dt>At</dt><dd>${whenAt(m.at)}</dd></dl>
        <p class="why">This mark's row is no longer on Needs you: it was snoozed, marked seen, or a later read cleared it.</p>${href ? html`<p><a href="${href}">Open ${where}</a></p>` : ''}` })));
    return found;
  }
  function liveDetails(item, rows, b, n) {
    const sure = rows.every(r => r.verified), s = sure ? 'ok' : 'unknown', top = rows[0];
    return html`<p class="kind"><span class="g-${s}" aria-hidden="true">${GLYPH[s]}</span> Live · ${sure ? 'live' : 'a launch not confirmed'}</p>
      <h2><a href="${shell.itemHref(item)}">#${item} ${top.title}</a></h2>
      <dl><dt>Status</dt><dd>${top.status}</dd><dt>Lane</dt><dd>${top.lane || 'not in a lane'}</dd>
        ${b ? html`<dt>Builder</dt><dd><b>${b.stage}</b> · step ${b.step} · ${b.state}</dd><dt>ETA</dt><dd>${b.eta ? clock(b.eta) : 'not known'} · ${b.eta_why}</dd><dt>Build</dt><dd>#${String(n)}</dd>`
          : html`<dt>Builder</dt><dd>no build run holds it</dd>`}</dl>
      <h3>Sessions</h3><ul class="sessions">${rows.map(r => html`<li>${r.verified ? '' : html`<span class="g-unknown" title="not confirmed">${GLYPH.unknown} </span>`}${r.session}${r.elapsed ? html` · ${r.elapsed}` : ''}<span class="via">${r.via}</span></li>`)}</ul>
      <h3>Act</h3>${shell.commands.bar(`live:${item}`)}`;
  }
  function runDetails(b) {
    const s = BSTATE[b.state] || 'warning';
    return html`<p class="kind"><span class="g-${s}" aria-hidden="true">${GLYPH[s]}</span> ${b.teammate ? 'Teammate' : 'Builder'} run · ${b.state}</p>
      <h2>${b.repo} · ${b.stage}</h2>
      <dl><dt>Run</dt><dd>${b.run}</dd>${b.worktree ? html`<dt>Worktree</dt><dd>${b.worktree}</dd>` : ''}<dt>Stage</dt><dd>${b.stage} · step ${b.step}</dd><dt>Started</dt><dd>${clock(b.started)} · ${b.elapsed} ago</dd>
        <dt>ETA</dt><dd>${b.eta ? clock(b.eta) : 'not known'} · ${b.eta_why}</dd><dt>Model</dt><dd>${b.model || 'not recorded'}</dd><dt>Spent</dt><dd>${usd(b.usd)}</dd></dl>
      <h3>Items</h3><ul class="members">${b.items.map(it => html`<li><a href="${shell.itemHref(it.item)}">#${it.item} ${it.title}</a>${it.build ? html`<span class="via">build #${String(it.build)}</span>` : ''}</li>`)}</ul>
      <p><a href="#view=queue">Open the builds in Queue</a></p>`;
  }
  function landedDetails(m) {
    return html`<p class="kind"><span class="g-ok" aria-hidden="true">${GLYPH.ok}</span> Landed · ok</p>
      <h2><a href="${shell.itemHref(m.item)}">${m.what}</a></h2><dl><dt>Delivered</dt><dd>${whenAt(m.at)}</dd></dl>
      <h3>Act</h3>${shell.commands.bar(`landed:${m.item}`)}`;
  }

  // The lamps (sd:5921): each number counts the rows its filter shows; a source that was not read is unknown, never ok.
  // A snoozed dark row still names its lamp (sd:5954): the snooze hides the row, not the unread source.
  // What each lamp counts and what a press does (pack sd:7383): its title, then the lamp's own detail on a second line.
  const HELP = {
    jobs: 'Failed scheduled jobs. Press to list them in Needs you.',
    lane: 'Lane entries stuck until someone acts; merging, next and flaky heads (a gate that failed, then passed at one head) are counted under it. Press to list them in Needs you.',
    reports: 'Open job alerts and reports. Press to list them in Needs you.',
    pulls: 'Pull requests waiting on you. Press to list them in Needs you.',
    mail: 'Mail waiting for you. Press to list it in Needs you.',
    repos: 'Checkouts to tidy: ahead of origin, dirty or pinned. Press to list them in Needs you.',
    running: 'Builder runs at Build or Review, the changes in the lane and the count landed today; a run past its due time turns it amber. Press to open the Queue view.',
    sessions: 'Work items with a live session; the small count is sessions. Press to open the Queue view.',
    gate: 'Gate slots running of the cap, and runs waiting for one; load5 is the machine load. Press to open the Queue view.',
  };
  const tip = (cell, key, detail) => { cell.title = detail ? `${HELP[key]}\n${detail}` : HELP[key]; };
  const darkOn = lamp => NEEDS.find(r => r.lamp === lamp && r.kind === 'dark') || SNOOZED.find(r => r.lamp === lamp && r.kind === 'dark');
  function lamps() {
    const L = DOC.lane || {}, gates = L.gates || {}, why = { ...DOC.sources, reports: DOC.problems_error, mail: DOC.mail_error }, unread = DOC.mail_unread || [];
    document.querySelectorAll('.cell[data-src]').forEach(cell => {
      const s = cell.dataset.src, rows = NEEDS.filter(r => r.lamp === s && r.kind !== 'dark'), val = cell.querySelector('.val');
      const dark = darkOn(s), seen = (DOC.observed || {})[s];
      if ((dark && !dark.partial) || why[s]) { cell.dataset.state = 'unknown'; tip(cell, s, dark?.detail || why[s]); put(val, html`<span class="ph">not read</span>`); return; }
      // `refreshing`: the server answered a kept fleet document that aged out; the reader reads once more (adopt, sd:15865).
      let note = seen ? `${seen.refreshing ? 'as of' : 'observed'} ${seen.at.slice(11, 16)} UTC${seen.refreshing ? ', refreshing' : ''}${seen.stale ? ` · stale: ${seen.stale}` : ''}` : '';
      const st = rows.map(r => STATE[r.band]);
      cell.dataset.state = seen?.stale ? 'unknown' : st.includes('warning') ? 'warning' : st.includes('caution') ? 'caution' : st.length ? 'queued' : 'ok';
      const n = k => rows.filter(r => r.kind === k).length;
      // pack sd:7663: the flaky heads light the Lane lamp too, a lone row or a group's members, and count apart from blocked.
      const flaky = rs => rs.reduce((c, r) => c + (r.kind === 'flaky' ? 1 : r.id === 'group:flaky' ? r.members.length : 0), 0);
      // sd:2014: interrupted, unloaded and unknown jobs are rows too; the lamp counts the failed ones and names the rest.
      const failed = rows.filter(r => r.state === 'failed').length, other = rows.length - failed;
      put(val, s === 'jobs' ? html`<b>${failed}</b> failed${other ? html`<small>${other} other</small>` : ''}`
        // sd:9313: the headline is why the lamp is lit (stuck entries, else flaky heads); "blocked" is the Queue's word.
        : s === 'lane' ? (n('lane') || !flaky(rows)
          ? html`<b>${n('lane')}</b> stuck<small>${L.merging ?? 0} merging · ${L.next ?? 0} next${flaky(rows) ? ` · ${flaky(rows)} flaky` : ''}${L.unread ? ` · ${L.unread} not read` : ''}</small>`
          : html`<b>${flaky(rows)}</b> flaky<small>0 stuck · ${L.merging ?? 0} merging · ${L.next ?? 0} next${L.unread ? ` · ${L.unread} not read` : ''}</small>`)
        // sd:14703: the pr-attention group counts its reports, as the Lane lamp counts the flaky group's heads.
        : s === 'reports' ? html`<b>${rows.reduce((c, r) => c + (r.group ? r.members.length : 1), 0)}</b> open${DOC.problems_more ? html`<small>${DOC.problems_more}${DOC.problems_capped ? '+' : ''} more${JOBS ? ' on Reports' : ''}</small>` : ''}`
        : s === 'pulls' ? html`<b>${rows.length}</b> for you`
        : s === 'mail' ? html`<b>${rows.length}</b> waiting${DOC.mail_more || unread.length ? html`<small>${DOC.mail_more ? `${DOC.mail_more} more in Gmail` : ''}${DOC.mail_more && unread.length ? ' · ' : ''}${unread.length ? `${plural(unread.length, 'repo')} not read` : ''}</small>` : ''}`
        : html`<b>${rows.length}</b> to tidy<small>${n('ahead')} ahead · ${n('dirty')} dirty${n('pinned') ? ` · ${n('pinned')} pinned` : ''}</small>`);
      if (s === 'lane' && L.unread) note = L.unread_why;
      // A repo whose mail could not be read is unknown, never none: the lamp names each reason (sd:4191).
      if (s === 'mail' && unread.length) note = unread.map(u => `${u.repo}: mail not read: ${u.reason}`).join('\n');
      // A source read only in part (sd:5939) keeps its counts but reads unknown, never ok: its dark row says what is missing.
      if (dark) { cell.dataset.state = 'unknown'; note = note || dark.detail; }
      tip(cell, s, note);
    });
    const a = ACTIVE || {}, items = new Set((a.rows || []).map(r => r.item)), ses = $('lamp-sessions');
    const liveDark = darkOn('sessions');
    ses.dataset.state = a.error || liveDark ? 'unknown' : 'ok'; tip(ses, 'sessions', a.error || liveDark?.detail);
    put(ses.querySelector('.val'), a.error ? html`<span class="ph">not read</span>` : html`<b>${items.size}</b> live<small>${plural((a.rows || []).length, 'session')}</small>`);
    const gate = $('lamp-gate'), load = (L.load || {}).load5, off = DOC.sources.lane || gates.error;
    gate.dataset.state = off ? 'unknown' : gates.waiting ? 'caution' : 'ok';
    tip(gate, 'gate', off);
    put(gate.querySelector('.val'), off ? html`<span class="ph">not read</span>`
      : html`<b>${gates.running}/${gates.cap}</b> ${gates.waiting} waiting${load != null ? html`<small>load5 ${load}</small>` : ''}`);
    // sd:15969: Running now as a lamp, so Needs you holds its summary (operator 2026-12-26); the band with the track is
    // the Queue view's (sd:15983). The counts are runningRows', as the band's.
    // A part that was not read leaves the lamp unknown with the counts of the parts that were, and draws no number itself.
    const N = RUN || { builders: { error: runWhy }, queues: { error: runWhy } }, landed = (N.lane || {}).landed;
    const run = $('lamp-running'), RB = N.builders || {}, RQ = N.queues || {}, all = runningRows(N), runs = all.filter(r => !r.lane);
    const lateOf = k => runs.filter(r => r.late === k).length, lateN = runs.filter(r => r.over).length, gap = landedGap(N);
    const unreadRun = [RB.error && `The build runs were not read: ${RB.error}`, RQ.error && `The lane was not read: ${RQ.error}`, gap && `The count landed today was not read: ${gap}`].filter(Boolean);
    const counted = [!RB.error && [runs.length, runs.length === 1 ? 'builder' : 'builders'], !RQ.error && [all.length - runs.length, 'in lane'],
      lateN && [lateN, 'late'], !gap && Number.isFinite(landed) && [landed, 'landed']].filter(Boolean);
    run.dataset.state = unreadRun.length ? 'unknown' : lateN ? 'caution' : 'ok';
    tip(run, 'running', [...unreadRun, ...['over budget', 'past its usual time'].filter(lateOf).map(k => `${lateOf(k)} ${k}`)].join('\n'));
    put(run.querySelector('.val'), RB.error && RQ.error ? html`<span class="ph">not read</span>`
      : html`<b>${counted[0][0]}</b> ${counted[0][1]}${counted.length > 1 ? html`<small>${counted.slice(1).map(c => c.join(' ')).join(' · ')}</small>` : ''}`);
  }

  // build (sd:2483): one object per row, for shell.read to put, and to retire once a read stops listing the row.
  function objectOf(r) {
    const pr = r.kind === 'pr' && r.id.match(/^pr:(.+)#(\d+):\d+$/);
    const job = r.kind === 'job' && r.id.match(/^job:(.+):[^:]+$/);
    return { id: r.id, type: r.group ? GROUP[r.id] || 'item group' : TYPE[r.kind] || r.kind, label: r.what,
             failed: r.kind === 'job' && !!r.retry, retry: r.retry, job: job && job[1], service: r.service,
             exit: r.exit, revision: r.revision, capability: r.capability, repo: pr ? pr[1] : r.repo, number: pr && +pr[2], seen: r.seen,
             item: r.item, itemKind: r.item_kind, state: r.state, url: r.url, fieldsRead: r.fields_read, until: r.until, login: r.login, claim: r.claim,
             repoPath: r.repo_path, repoKey: r.repo_key, laneRevision: r.lane_revision, head: r.expected_head, shown: r.head, runnerMerge: r.runner_merge, unchanged: r.unchanged, failure: r.failure, held: r.held, tripped: r.tripped,
             members: r.members && r.members.map(m => ({ id: m.id, seen: m.seen, until: m.until, item: m.item })), group: r.id,
             band: r.band, detail: r.detail, source: r.source };
  }

  // The selected row, and the picked ones, marked again on the rows a redraw made.
  function mark(id) {
    $('rows').querySelectorAll('tr[data-id]').forEach(tr => { tr.setAttribute('aria-selected', tr.dataset.id === id); tr.toggleAttribute('data-picked', picked.includes(tr.dataset.id)); });
    ['queue', 'track-rows'].forEach(t => $(t).querySelectorAll('tr[data-id]').forEach(tr => tr.setAttribute('aria-selected', tr.dataset.id === id)));
  }
  const BAND_NAME = { broken: 'Broken', look: 'Look', queued: 'Queued' };
  // pack sd:7776: a pr-attention row's pull (now_screen's pr_url) opens in a new tab from an icon beside its actions.
  const prOpen = r => r.pr_url ? html`<a class="icon-btn" href="${r.pr_url}" target="_blank" rel="noopener noreferrer" aria-label="Open the pull request on GitHub" data-tip="Open the pull request on GitHub in a new tab">${I('arrow-up-right')}</a>` : '';
  function line(r, member) {
    const s = STATE[r.band], src = SRC[r.source];
    return html`<tr data-id="${r.id}" data-src="${r.lamp || ''}"${member ? html` class="member" data-in="${member}"` : r.group ? html` class="grp"` : ''}>
      <td class="g g-${s}" title="${s}">${GLYPH[s]}</td>
      <td class="what">${r.group ? html`<button type="button" class="disc" data-toggle="${r.id}" aria-expanded="${String(OPEN.has(r.id))}" aria-label="${OPEN.has(r.id) ? 'Close' : 'Open'} ${r.what}">${I('chevron-right')}</button>` : ''}<button type="button" class="pick">${r.what}</button></td>
      <td class="detail">${r.links /* sd:8013: each decision queue links its home */ ? r.links.map((l, i) => html`${i ? ' · ' : ''}<a href="${l.href}">${l.label} ${l.n}</a>`) : r.detail}</td>
      <td class="src">${src ? I(src[1]) : ''}${r.source}</td>
      <td class="num age">${age(r.at)}</td>
      <td class="act">${prOpen(r)}${shell.commands.rowActions(r.id, { icons: r.band === 'broken' || r.kind === 'report' })}</td></tr>`;
  }
  // Needs you: the rows the lamp, the intent and the text keep, a band head where the band changes, and each open group's
  // members under it. Nothing hides a row after the draw: a filter draws the list again.
  function needsTable() {
    const rows = NEEDS.filter(passes);
    put($('rows'), rows.length ? html`${rows.map((r, i) => {
      const head = !i || rows[i - 1].band !== r.band ? html`<tr class="band"><th colspan="6" scope="rowgroup">${BAND_NAME[r.band]} · ${rows.filter(x => x.band === r.band).length}</th></tr>` : '';
      if (!r.group || !OPEN.has(r.id)) return html`${head}${line(r)}`;
      const shown = FULL.has(r.id) ? r.members : r.members.slice(0, SHOWN), more = r.members.length - shown.length;
      return html`${head}${line(r)}${shown.map(m => line(m, r.id))}${more ? html`<tr class="more"><td></td><td colspan="5"><button type="button" class="linkbtn" data-more="${r.id}">${more} more</button></td></tr>` : ''}`;
    })}`
      : html`<tr class="empty"><td colspan="6">${NEEDS.length ? 'Nothing matches the filter. Esc clears it.' : 'Nothing needs you: every source was read and raised no row.'}</td></tr>`);
    const f = $('filtered'), n = rows.length;
    f.hidden = !(srcFilter || intent || query);
    f.textContent = n ? `${n} of ${NEEDS.length} shown${srcFilter ? ' · lamp ' + srcFilter : ''}${intent ? ' · ' + intent : ''}${query ? ` · “${query}”` : ''}. Esc clears.`
      : `Nothing matches${query ? ` “${query}”` : ''}. Press → to capture it as a task instead.`;
    mark(row());
  }
  function intents() {
    // pack sd:7084: no All chip; a second press on the picked intent clears it.
    put($('intents'), html`${INTENTS.map(([id, label, test]) => {
      const n = NEEDS.filter(r => test(r) || (r.members || []).some(test)).length;
      return html`<button class="chip" type="button" data-intent="${id}" aria-pressed="${String(intent === id)}"${n ? '' : html` disabled`}>${label} <b>${n}</b></button>`; })}`);
  }
  function render() {
    const count = s => NEEDS.filter(r => STATE[r.band] === s).length;
    put($('tally'), html`<span class="g-warning">■ ${count('warning')} broken</span><span class="g-caution">▲ ${count('caution')} look</span><span class="g-queued">◌ ${count('queued')} queued</span>${SNOOZED.length ? html`<span>${SNOOZED.length} snoozed</span>` : ''}`);
    const d = new Date(DOC.now), live = new Set(((ACTIVE || {}).rows || []).map(r => r.item)).size;
    put($('subhead'), html`${d.toLocaleDateString([], { weekday: 'long', day: 'numeric', month: 'long' })} · <b>${count('warning')} broken</b>, ${count('caution')} to look at · ${plural(live, 'item')} live · read <time class="rel" datetime="${DOC.now}"></time>`);
    attend();
    lamps();
    intents();
    needsTable();
    // A part of the list that could not be read is said under it, never left out quietly.
    const unread = [['Work', DOC.work_error], ['Briefs', DOC.briefs_error]].filter(([, why]) => why);
    $('unread').hidden = !unread.length;
    $('unread').textContent = unread.map(([k, why]) => `${k} could not be read: ${why}. Read again tries again.`).join(' ');
    runningBand();
    queueView();
    if (QV.seen) loadQueue(true);
    digest();
    dayTrack();
    if (AV.seen) { loadActivity(); dayDial(); }
    spendLine();
    window.snooze.draw($('snoozed'), SNOOZED);
  }

  // The live items' sources (sd:3466), named when one was not read; a build run's state in its Details (sd:6003).
  const SOURCE = { fleet: 'worktrees and processes', lane: 'lane entries', launch: 'Fix notes', herdr: 'herdr agents', builds: 'build runs' };
  const clock = iso => zoned(iso, { weekday: 'short', hour: '2-digit', minute: '2-digit' });
  const BSTATE = { running: 'ok', stalled: 'caution' };

  // ---------- Running now (sd:15855): the lane track and its table ----------
  // Four stage columns and the count landed today (docs/work/2026-12-25-dashboard-visuals), from the `builders`, `queues`
  // and `lane` documents /api/now already holds: no read of its own. Build and Review hold the open runs by their stage;
  // a run at a lane step is the lane entry's marker. Gate holds an entry that waits or prepares, Merge one whose `step` is
  // merge. A run's marker is a ring: the share of its time left to its ETA at the read (the page draws on a read, never
  // on a timer). Past the ETA it is a dashed ring with a triangle, first in its stage; with no ETA, a dotted ring. The lane
  // keeps one `since` per entry and no time per stage, so an entry shows its state, its place or its time since.
  // A stage shows RUN_SHOWN markers, then "N more" opens the table under the track, which holds every row and fact;
  // open, the button says Collapse and hides it (sd:16449).
  const RUN_STAGES = [['build', 'Build'], ['review', 'Review'], ['gate', 'Gate'], ['merge', 'Merge']], RUN_SHOWN = 2;
  const RUN_STOPPED = ['failed', 'skipped', 'handed_back'], RUN_HELD = ['held', 'tripped'];
  const mins = ms => { const m = Math.max(0, Math.round(ms / 60000)); return m < 60 ? `${m}m` : `${Math.floor(m / 60)}h ${m % 60}m`; };
  const clockAt = iso => zoned(iso, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  function runningRows(doc) {
    const now = +new Date(doc.now), rows = [];
    ((doc.builders || {}).rows || []).forEach(b => {
      const stage = { building: 'build', review: 'review' }[b.stage]; if (!stage) return;
      const eta = b.eta ? +new Date(b.eta) : null, over = eta != null && now >= eta, late = b.teammate ? 'over budget' : 'past its usual time';
      const item = b.items[0], more = b.items.length - 1;
      rows.push({ item: item ? item.item : null, more, title: item ? item.title : `run ${b.run}`, repo: b.repo, kind: b.teammate ? 'teammate' : 'build', stage,
        since: b.started, due: b.eta, over, late: over ? late : '', s: over ? 'caution' : 'queued',
        left: eta == null || over ? null : Math.max(0, Math.min(100, Math.round(100 * (eta - now) / (eta - +new Date(b.started))))),
        t: eta == null ? 'no ETA' : over ? `+${mins(now - eta)}` : mins(eta - now),
        state: eta == null ? `running, no ETA yet: ${b.eta_why}` : over ? `${late} by ${mins(now - eta)}` : `running, ${mins(eta - now)} left` });
    });
    ((doc.queues || {}).rows || []).filter(r => r.queue === 'lane').forEach(r => {
      const stopped = RUN_STOPPED.includes(r.status), held = RUN_HELD.includes(r.status);
      rows.push({ item: r.id, more: 0, title: r.title, repo: r.repo ? folder(String(r.repo)) : '', kind: 'lane entry', stage: r.step === 'merge' ? 'merge' : 'gate',
        since: r.since, due: null, over: false, late: '', s: stopped ? 'warning' : held ? 'caution' : 'queued', lane: true, stopped,
        t: stopped ? 'blocked' : r.status === 'pending' && r.place ? `next ${r.place}` : r.status === 'running' && r.since ? mins(now - +new Date(r.since)) : r.status,
        state: `${r.status}${r.step ? ` at ${r.step}` : ''}${r.status === 'pending' && r.place ? `, place ${r.place}` : ''}` });
    });
    // A run past its ETA is first; then by due time, and a row with none is last: the runs, then the lane's entries, a
    // stopped one before a held one before the rest, so a stage's "N more" never hides the entry that needs a person.
    const due = r => r.due ? +new Date(r.due) : Infinity, rank = r => r.lane ? { warning: 1, caution: 2 }[r.s] || 3 : 0;
    return rows.map((r, i) => [r, i]).sort(([a, i], [b, j]) => b.over - a.over || due(a) - due(b) || rank(a) - rank(b) || i - j).map(([r]) => r);
  }
  // Why the count landed today is not known: the lane read failed, or left out a checkout; '' when it was read whole.
  const landedGap = doc => (doc.sources || {}).lane || ((doc.lane || {}).unread ? doc.lane.unread_why || 'a lane was not read' : '');
  const runSaid = r => `sd:${r.item ?? '?'} ${r.title}${r.more > 0 ? ` and ${r.more} more` : ''}, ${r.repo || 'no repository'}: ${r.state}${r.due ? `, due ${clockAt(r.due)}` : ''}`;
  const runRing = r => html`<svg class="run-ring${r.over ? ' over' : r.due ? '' : ' noeta'}" viewBox="0 0 28 28" aria-hidden="true"><circle class="trk" cx="14" cy="14" r="11"/>${r.over
    ? html`<text x="14" y="18" text-anchor="middle">${GLYPH.caution}</text>` : r.due ? html`<circle class="arc" cx="14" cy="14" r="11" pathLength="100" stroke-dasharray="${`${r.left} 100`}" transform="rotate(-90 14 14)"/>` : ''}</svg>`;
  const runMark = r => { const cls = `run-mk${r.over ? ' over' : r.stopped ? ' blocked' : ''}`, inner = html`${r.lane
    ? html`<span class="gl g-${r.s}" aria-hidden="true">${GLYPH[r.s]}</span>` : runRing(r)}<span class="id">${r.item == null ? 'run' : `sd:${r.item}`}${r.more > 0 ? `+${r.more}` : ''}</span><span class="repo">${r.repo}</span><span class="t">${r.t}</span>`;
    return r.item == null ? html`<li><span class="${cls}" title="${runSaid(r)}">${inner}</span></li>`
      : html`<li><a class="${cls}" href="${shell.itemHref(r.item)}" title="${runSaid(r)}" aria-label="${runSaid(r)}">${inner}</a></li>`; };
  const runUnknown = (what, why, rest) => html`<p class="run-unknown"><span class="said"><span class="g-unknown" aria-hidden="true">${GLYPH.unknown}</span> <b>${what}:</b> ${String(why).replace(/[.\s]*$/, '.')}${rest ? ` ${rest}` : ''}</span></p>`;
  const runMore = (n, stage, open) => open ? ['Collapse', 'Collapse the Running now table'] : [`${n} more`, `${n} more in ${stage}: open the table`];
  function runningBand() {
    const el = $('running'); if (!el) return;
    const head = sum => html`<div class="run-head"><h2 id="running-h">Running now <button class="help" type="button" aria-label="Help: Running now" data-help="<b>Each open builder run and each lane entry, at its stage:</b> Build, Review, Gate or Merge, then the count landed today. A ring holds the share of a run's time left to its due time; past it the ring is dashed with a triangle, and with no due time it is dotted. A lane entry shows its state's glyph. A marker opens its item. N more opens the table, and Collapse hides it. The table under the track lists the same rows by due time."><svg class="i" aria-hidden="true"><use href="#i-circle-help"/></svg></button></h2>${sum ? html`<p class="run-sum">${sum}</p>` : ''}</div>`;
    if (!RUN) return put(el, html`${head('')}${runUnknown('Running now was not read', runWhy, '')}`);
    const B = RUN.builders || {}, Q = RUN.queues || {}, rows = runningRows(RUN), gap = landedGap(RUN), n = gap ? null : (RUN.lane || {}).landed;
    const landed = Number.isFinite(n) ? html`<a href="#view=timeline">${n} landed today.</a>` : '';
    // A part that was not read is said, and the part that was read still draws: never an empty track that reads as quiet.
    const unread = html`${B.error ? runUnknown('The build runs were not read', B.error, Q.error ? '' : 'The lane rows still show.') : ''}${Q.error
      ? runUnknown('The lane was not read', Q.error, B.error ? '' : 'The build runs still show.') : ''}${gap ? runUnknown('The count landed today was not read', gap, '') : ''}`;
    if (!rows.length) return put(el, html`${head(B.error || Q.error ? '' : html`Nothing is running. ${landed}`)}${unread}`);
    const runs = rows.filter(r => !r.lane), late = k => runs.filter(r => r.late === k).length;
    const lateSaid = k => late(k) ? html`, <span class="g-caution" aria-hidden="true">${GLYPH.caution}</span> ${late(k)} ${k}` : '';
    const sum = html`${[!B.error && plural(runs.length, 'builder'), !Q.error && `${plural(rows.length - runs.length, 'change')} in the lane`].filter(Boolean).join(', ')}${lateSaid('over budget')}${lateSaid('past its usual time')}`;
    const open = !!el.querySelector('details')?.open;
    put(el, html`${head(sum)}${unread}<div class="run-track">${RUN_STAGES.map(([id, name]) => { const here = rows.filter(r => r.stage === id), dark = id === 'build' || id === 'review' ? B.error : Q.error, left = here.length - RUN_SHOWN, [word, said] = runMore(left, name, open);
      return html`<div class="run-stage"><h3>${name} <span class="num">${dark ? 'not read' : here.length}</span>${left > 0 ? html` <button class="linkbtn run-more" type="button" data-n="${left}" data-stage="${name}" aria-expanded="${String(open)}" aria-label="${said}">${word}</button>` : ''}</h3><ul>${here.slice(0, RUN_SHOWN).map(runMark)}</ul></div>`; })}
      ${Number.isFinite(n) ? html`<a class="run-landed" href="#view=timeline"><b>${n}</b><span>landed today</span></a>` : ''}</div>
      <details class="run-fold"${open ? html` open` : ''}><summary>Running now as a table</summary>
      <table class="ledger" data-tgrid="off" aria-labelledby="running-h"><thead><tr><th scope="col">Item</th><th scope="col">Repository</th><th scope="col">Kind</th><th scope="col">Stage</th><th scope="col">Since</th><th scope="col">Due</th><th scope="col">State</th></tr></thead>
      <tbody>${rows.map(r => html`<tr><td>${r.item == null ? r.title : html`<a href="${shell.itemHref(r.item)}">sd:${r.item} ${r.title}</a>`}${r.more > 0 ? ` and ${r.more} more` : ''}</td><td>${r.repo}</td><td>${r.kind}</td><td>${RUN_STAGES.find(([id]) => id === r.stage)[1]}</td><td>${r.since ? html`<time datetime="${r.since}">${clockAt(r.since)}</time>` : 'not recorded'}</td><td>${r.due ? html`<time datetime="${r.due}">${clockAt(r.due)}</time>` : r.lane ? 'none: the lane records no ETA' : 'no ETA yet'}</td><td><span class="g-${r.s}" aria-hidden="true">${GLYPH[r.s]}</span> ${r.state}</td></tr>`)}</tbody></table></details>`);
  }

  // Queue (pack sd:7234): Queue's Overview, Today's Queues and In motion in one view. One parent row per repo; a click opens
  // its child rows under it and closes the row that was open, and a click on the open row closes it. The children, in order:
  // working (the live items of `active`, the build runs of /api/queue/builds, a builder's gate in the lane and the runner's
  // builds no run holds), merging, next and blocked (the lane entries of /api/queue), suggested (what sd-next offers next,
  // from `queues.suggested`, all of them (sd:10760), pack sd:7222, sd:7314, sd:7869 and sd:8008). Each row's marker is its
  // state glyph and its type in words; the parent's glyph is its worst child's. Suggested is on by default (pack sd:7314);
  // on, a repo with only those rows shows too. sd:16123: All items and Ended builds are gone, and a ?show= link that names
  // one draws no such row. The lane read still lists the entries that landed today, which the lamps count: no row here.
  // ?show= keeps the choice: no key is the default, and an empty one is every filter off.
  // The lane's writes are Queue's (sd:2585): up, down, top, hold, release and cancel post /api/queue/move with the lane's
  // revision; the server runs sd-ship lane move|hold|release|cancel|retry and refuses a stale revision. Cancel asks first
  // (sd:3012). A running row with a claim offers Release (sd:3337): it asks
  // first, naming the holder, claim age and what the pack does at that step, then posts `reclaim` with the claim the row
  // showed, so a claim that moved on releases nothing. A blocked row offers Retry and, on a runner_merge=manual repo,
  // Approve, only when the installed pack's retry takes --expected-head (QV.lanes.retry); Approve asks first: it grants
  // the merge, which nothing takes back. A build run's Cancel asks first and posts the build cancel route; a blocked
  // build's Retry and Send to builder post /api/queue/builds/retry (pack sd:6020, sd:16123). The view reads its
  // three documents when it first shows and on each Today read after; a source that was not read is said under the table.
  const QTYPES = ['working', 'merging', 'next', 'blocked', 'suggested', 'advisory', 'parked'], QSHOW = ['suggested', 'advisory', 'parked', 'external'];
  // sd:13784 (operator 2026-12-12), sd:16161: External is a Show filter, off by default, over a Jira or GitHub issue
  // item's (/api/tasks' `external`) suggested, parked and advisory rows (LISTED): on, it shows them whatever those
  // filters say; off, none shows. Its state rows (a build, a lane entry, a PR wait) are work under way and no part of it.
  const LISTED = ['suggested', 'parked', 'advisory'];
  const isExt = items => items.some(i => i != null && !!(TASKS.get(String(i)) || {}).external);
  const ofType = (c, t) => t === 'external' ? c.ext : c.type === t;
  // sd:12211 (operator 2026-12-04): Suggested, Advisories and Parked each show their rows and light their box; off, the box
  // counts nothing, and Parked's is not drawn (sd:15299). Parked is a ?show= key, off by default; Advisories is the setting row's toggle (sd:10915).
  const qOn = t => t === 'advisory' ? !advOff() : qShow.has(t);
  // sd:12211 (operator note #108870): a press on a Show filter's count shows that type's rows alone and turns the other
  // Show filters off; any other filter press ends it. qOnly is that type, '' when none.
  let qOnly = '';
  // A repo row's boxes, left to right, as work moves (operator 2026-12-26, sd:15969): suggested, working, building, next,
  // review, merging; then blocked and the two lists, which are no step of it. today.html's Detail head names them in this
  // order (sd:9315), each label titled with its MEANS line, which help.md's Queue section lists too.
  // Operator 2026-12-26 (sd:15983): Parked leads the boxes and the Flow columns; in the Show filter it comes first.
  // sd:9247 had put its box last.
  const BOXES = ['parked', 'suggested', 'working', 'building', 'next', 'review', 'merging', 'blocked', 'advisory'];
  // The repo sort's own order, nearest to landing first (pack sd:7679): the boxes' order moved, the repos did not.
  const BUSY = ['merging', 'review', 'next', 'building', 'working', 'blocked', 'advisory', 'suggested', 'parked'];
  // The Flow and Stages views' columns, left to right, as work moves; then blocked and the two lists.
  const QFLOW = ['parked', 'suggested', 'working', 'next', 'merging', 'blocked', 'advisory'];
  const MEANS = {
    merging: 'Merging: the lane runner claimed it and is merging it into main.',
    review: "Review: the lane's merge review and gate run on the pull request.",
    next: 'Next: built and lead-reviewed, queued in the lane, waiting its turn.',
    building: 'Building: a builder is writing the code now.',
    working: 'Working: a build queued for a builder slot, a live session or a lane gate.',
    blocked: 'Blocked: a failed build or review, or a wait on another item.',
    advisory: 'Advisory: a review advisory filed for a later fix.',
    suggested: 'Suggested: ready, due or planned, with no build yet.',
    parked: 'Parked: set aside by hand or by the nightly prune.',
  };
  const QV = { lanes: null, lanesErr: '', built: null, builtErr: '', runner: null, runnerErr: '', tasks: null, tasksErr: '', seen: false, busy: false };
  const QOTHER = new Map(); // the lane entries, selectable as Today's other rows are
  const qShow = new Set();
  let qHost = ''; // pack sd:11958: the one lane host whose repos show, kept in ?host=; '' is All
  let qOpen = null, qSaid = null; // the one open repo; the last write's result
  // Operator 2026-12-24: the Queue as a table, one row per repo, or as Flow, one board of every repo's rows by state.
  const QVIEW = 'sd.queue.view', QLAYOUTS = { table: ['list-todo', 'Table'], flow: ['kanban', 'Flow'], stages: ['chart-no-axes-column', 'Stages'] };
  let qView = (() => { try { const kept = localStorage.getItem(QVIEW); return Object.hasOwn(QLAYOUTS, kept) ? kept : 'table'; } catch (_) { return 'table'; } })();
  let qViewMark = () => {}; // shell.viewPick's set, once the page wires the view menu (sd:16123)
  const qViewSet = v => { qView = v; qViewMark(v); try { localStorage.setItem(QVIEW, v); } catch (_) { /* blocked: the choice lasts this page */ } };
  let qBar = ''; // the filter bar as drawn: a refresh that changes none of it leaves it, and a list open in it, as they stand
  let qTile = null; // pack sd:8138: the open repo's pressed box, { repo, box }; it holds only while that repo is open
  // sd:9258: a repo's row is keyed by the repo row's path, the database key every read names (a lane's `key`, an
  // item's repo); a path is shortened only for display: its folder name, or the key where two rows share that name.
  const repoKey = p => p ? String(p) : '';
  const folder = k => k.replace(/\/+$/, '').split('/').pop();
  const HM = new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  const at = s => s ? HM.format(new Date(s)) : 'not recorded';
  // sd:14490: a time from an earlier day names its date (the same local zone `at` reads), so 09:00 is not read as today's.
  const DAY = new Intl.DateTimeFormat('en-CA', { year: 'numeric', month: '2-digit', day: '2-digit' });
  const atOn = s => !s || !Number.isFinite(+new Date(s)) || DAY.format(new Date(s)) === DAY.format(new Date()) ? at(s) : `${DAY.format(new Date(s))} ${at(s)}`;
  const dur = s => s == null ? 'not recorded' : s < 3600 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${Math.floor(s / 3600)}h ${Math.floor(s % 3600 / 60)}m`;
  const WORD = { ok: 'running', caution: 'look', warning: 'needs you', queued: 'waiting', unknown: 'not known' };
  const marker = (s, type) => html`<td class="mk"><span class="g-${s}" aria-hidden="true">${GLYPH[s]}</span><span class="sr">${WORD[s]} · </span>${type}</td>`;
  const sb = (act, r, label, aria, extra = '') => html`<button class="btn quiet sm" type="button" data-act="${act}" data-item="${String(r.item)}" data-repo="${r.lane}" aria-label="${aria}"${extra}${QV.busy ? html` disabled` : ''}>${label}</button>`;
  function controls(r, last) {
    const off = on => on ? html` disabled` : '';
    return html`<div class="ctl" role="group" aria-label="Order of sd:${String(r.item)}">${sb('up', r, I('arrow-up'), `Move up sd:${r.item}`, off(r.position === 1 || r.tripped))}${sb('down', r, I('arrow-down'), `Move down sd:${r.item}`, off(r.position === last || r.tripped))}${sb('top', r, 'Top', `Move sd:${r.item} to the top`, off(r.position === 1 || r.tripped))}${sb(r.held ? 'release' : 'hold', r, r.held ? 'Release' : 'Hold', `${r.held ? 'Release' : 'Hold'} sd:${r.item}`)}${sb('cancel', r, 'Cancel…', `Cancel sd:${r.item} in this lane`)}</div>`;
  }
  // sd:9966: a prepare a lane review blocked repeats that review at the same head, so its Retry asks first; Send to
  // builder (Fix) or Reject and enqueue, which rebuts each blocker with a reason and queues it again, take its place.
  const SAME = 'same code, same review: send it to the builder';
  const reviewed = r => !!r && (r.failure || {}).code === 'review_blocking';
  // A review with no recorded dispositions repeats at the same code; one that holds them is reused by `lane retry`
  // (`held`, sd:9966 round 8). The page cannot tell whether the default branch moved since, which prepare fetches,
  // so Retry stays on and asks first with the warning (sd:9966 lane review).
  const repeated = r => reviewed(r) && r.held === false;
  const warning = r => `${SAME}, or Reject its blockers. Retry repeats the review unless the default branch moved since it ran.${r.unchanged === true ? ` ${repeats(r)}` : ''}`;
  const again = (r, manual) => !QV.lanes.retry ? '' : html`<div class="ctl" role="group" aria-label="Unblock sd:${String(r.item)}">${sb('retry', r, r.unchanged === true || repeated(r) ? 'Retry…' : 'Retry', repeated(r) ? `Retry sd:${r.item}: ${SAME}` : `Retry sd:${r.item}: queue it again at the same head`, html` data-head="${r.expected_head}"`)}${manual ? sb('approve', r, 'Approve…', `Approve sd:${r.item}: queue it again with the merge granted`, html` data-head="${r.expected_head}"`) : ''}${repeated(r) ? sb('reject', r, 'Reject and enqueue…', `Reject sd:${r.item}'s review blockers with a reason and queue it again`, r.review ? html` data-head="${r.expected_head}"` : html` disabled title="no review to rebut here: its prepare log names none, or its worktree is on another host; rebut it with sd-ship adjudicate in that worktree"`) : ''}</div>`;
  // pack sd:8584: a failed entry's Fix sends the lane's finding to the build run that enqueued its branch; off says why.
  // pack sd:9705: a Fix press's outcome shows on its own row: busy while it posts, then sent or why not.
  // `${lane}:${item}:${head}` -> { busy, ok, text }: scoped to the failed head, so a later failure of the item
  // shows no earlier Fix's word (pack sd:9863).
  const QMEND = new Map();
  const mendSaid = m => !m ? '' : html` <span class="said" role="${m.ok === false ? 'alert' : 'status'}">${m.text}</span>`;
  const mendBtn = r => { const m = QMEND.get(`${r.lane}:${r.item}:${r.head}`); return !r.fix ? (m ? html`<div class="ctl">${mendSaid(m)}</div>` : '')
    : html`<div class="ctl" role="group" aria-label="Fix sd:${String(r.item)}">${sb('fix', r, m && m.busy ? 'Sending…' : reviewed(r) ? 'Send to builder…' : 'Fix…', `Fix sd:${r.item}: send the lane's finding to its builder`, r.fix.allowed ? '' : html` disabled title="${r.fix.reason}"`)}${mendSaid(m)}</div>`; };
  // pack sd:8584: what a failed entry's facts add: whether a commit moved its head since, and what prepare answered.
  const moved = r => r.unchanged === true ? ' · head unchanged since this failure: Retry repeats it unless the failure was transient'
    : r.unchanged === false ? ' · the worktree moved past this head: enqueue the new head; Retry is refused' : '';
  const answered = f => !f || !f.code ? '' : ` · ${f.code}${f.retryable === false ? ', not retryable' : f.retryable === true ? ', retryable' : ''}${f.next_action ? ` · next: ${f.next_action}` : ''}`;
  // Retry at a head no commit moved repeats the failure (pack sd:8584): what it asks, on Queue and on Needs you.
  const repeats = r => {
    const f = r.failure || {};
    return ['No commit moved the head since this failure, so Retry repeats it unless the failure was transient.',
      f.code && f.retryable === false ? `The lane marks ${f.code} as not retryable.` : '',
      f.next_action ? `The lane says next: ${f.next_action}` : ''].filter(Boolean).join(' ');
  };
  // Fix's finding, which the operator may edit: the failure, the lane's next action and the log the builder reads.
  const finding = r => [`The lane's ${r.step || 'run'} failed at head ${r.head}: ${String(r.reason || r.status).replace(/[.\s]*$/, '.')}`,
    (r.failure || {}).next_action ? `The lane says next: ${r.failure.next_action}` : '', r.log ? `${r.step === 'merge' ? 'Merge' : 'Prepare'} log: ${r.log}` : '']
    .filter(Boolean).join(' ').slice(0, 4000);
  const free = r => !r.claim ? '' : html`<div class="ctl" role="group" aria-label="Claim of sd:${String(r.item)}">${sb('reclaim', r, 'Release…', `Release sd:${r.item} from ${r.host || 'its holder'}`, html` data-claim="${r.claim}"`)}</div>`;
  const stopped = r => r.waits ? 'waits on PR' : `${r.status}${r.step ? ` at ${r.step}` : ''}`;
  // Each lane state's glyph, type and fact line.
  const ENTRY = {
    merging: r => [r.lease_passed ? 'caution' : 'ok', 'merging', html`<b>${r.step || 'step not recorded'}</b> on <b>${r.host || 'host not recorded'}</b> · claimed ${r.claim_age == null ? 'at a time not recorded' : `${dur(r.claim_age)} ago`} · ${r.lease_until ? `lease ${r.lease_passed ? 'passed' : 'to'} ${at(r.lease_until)}` : 'lease not recorded'} · head ${r.head || 'not recorded'}`],
    // sd:14254: a tripped entry is no next one: it counts as stopped, with the next row's line and Release.
    tripped: r => ['caution', 'blocked', ENTRY.next(r)[2]],
    next: r => [r.held ? 'caution' : 'queued', 'next', html`${r.tripped ? 'tripped, no place' : `${r.held ? 'held' : 'position'} ${r.position}`} · gate <b>${r.gate}</b>${r.gate_summary ? ` (${r.gate_summary})` : ''}${r.review ? html` · early review <b>${r.review}</b>${r.review_summary ? ` (${r.review_summary})` : ''}` : ''} · head ${r.head || 'not recorded'}${r.tripped ? ` · ${r.tripped}` : r.held ? ' · skipped until released' : ''}`],
    building: r => [{ running: 'ok', pass: 'ok', fail: 'warning' }[r.gate] || 'unknown', 'working', html`gate <b>${r.gate}</b>${r.summary ? ` · ${r.summary}` : ''}${r.head ? ` · head ${r.head}` : ''} · log changed ${at(new Date(r.changed * 1000).toISOString())}`],
    // sd:15119: a merge its pull request holds (an approval, a running check) waits; it did not fail.
    blocked: r => [r.waits ? 'queued' : 'warning', 'blocked', html`<b>${r.who} acts</b> · ${stopped(r)} · ${r.reason} · head ${r.head || 'not recorded'}${r.waits ? '' : moved(r)}${answered(r.failure)}`],
  };
  // Hotfix on a bundle's row: the mark of the bundle's lead item (`h`, the server's `hotfix_marks`), set through the
  // item edit route with the revision this read saw; Super is set by `sd-ship hotfix pin` (commands.hotfixSelect).
  const hotSel = (h, id) => !h ? '' : html`<div class="ctl" role="group" aria-label="Hotfix of #${String(h.item)}">${window.commands.hotfixSelect(id, h.mark,
    h.off_reason || (QV.busy ? 'a write is running' : ''), html` data-hot-item="${String(h.item)}" data-hot-rev="${h.revision || ''}" data-hot-bundle="${JSON.stringify(h.bundle || [])}"`,
    `Hotfix of ${(h.bundle || []).length > 1 ? `bundle lead #${h.item}` : `#${h.item}`}`)}</div>`;
  async function hotAct(sel) {
    const v = sel.value, lead = +sel.dataset.hotItem, rev = sel.dataset.hotRev, bundle = JSON.parse(sel.dataset.hotBundle || '[]');
    if (QV.busy || v === sel.dataset.hotfix || !window.commands.HOTFIX_SET.includes(v)) return queueView();
    QV.busy = true; queueView();
    const named = bundle.length > 1 ? ` (bundle ${bundle.map(n => `#${n}`).join(', ')})` : '';
    try {
      await window.commands.hotfixSet(lead, v, rev, bundle);
      qSaid = { ok: true, text: `Hotfix ${v} on #${lead}${named}.` };
    } catch (err) {
      qSaid = { ok: false, text: `Hotfix not set on #${lead}${named}: ${err.message}` };
    }
    QV.busy = false;
    await loadQueue();
  }
  // sd:12922: the riders of each lead item (/api/queue's `riders`), and each rider's lead.
  const riderRows = () => ((QV.lanes || {}).riders || {}).rows || {};
  const riderLeads = () => new Map(Object.entries(riderRows()).flatMap(([lead, rows]) => rows.map(r => [Number(r.id), Number(lead)])));
  // A lead's row names its riders after its link: their count and pull request, open to list each one.
  // sd:12922 review: only a row that folds them (a state row of a lead that is no rider, as qGroups folds) names them;
  // a suggested, parked or advisory row folds nothing, so it lists none.
  // sd:12922 review round 3: a rider names its pull request by number, so a lead folds only the riders of a pull
  // request its own rows are on: its PR wait's, or its build run's. A lead on another one (the draft was replaced) or
  // on none that is read folds nothing. The number is the whole last path part, so #600 is not #60.
  const pullNo = url => { const m = /\/pull\/(\d+)\/?$/.exec(String(url || '')); return m ? Number(m[1]) : null; };
  // Round 4: the lead's PR wait is its current pull request and the link its row offers, so it alone answers while
  // there is one; a run's receipt can still name the draft it replaced. A lead with no wait answers from its runs.
  // sd:13216: and from its current lane entries' `pull` (the entry's receipt, as a run's): a lead in the lane has no
  // PR wait, and once its run ends no run either. Review: one source answers, the newest, never a union, as an old
  // blocked bundle entry that closes the lead still names the draft it replaced: an open run (one with no receipt
  // yet folds nothing), else its live entries, else its blocked ones. A source whose pulls disagree folds nothing.
  const leadPulls = id => { const nums = urls => new Set(urls.map(pullNo).filter(n => n != null)), is = n => Number(n) === Number(id);
    const waits = (((QV.lanes || {}).prs || {}).rows || []).filter(p => p.item != null && is(p.item));
    if (waits.length) return nums(waits.map(p => p.url));
    // A wait or run that was not read may name a newer pull request than an entry does: every rider keeps its row.
    if (((QV.lanes || {}).prs || {}).error || !QV.built || QV.built.error) return new Set();
    const runs = (QV.built.runs || []).filter(r => (r.items || []).some(m => is(m.item)));
    const named = (QV.lanes ? QV.lanes.lanes || [] : []).flatMap(l => l.rows || []).filter(r => is(r.item) || (r.closes || []).some(is));
    const live = named.filter(r => ['merging', 'next'].includes(r.state)), stopped = named.filter(r => ['blocked', 'tripped'].includes(r.state));
    const source = runs.length ? runs : live.length ? live : stopped;
    const pulls = nums(source.map(r => r.pull));
    return source.length && source.every(r => pullNo(r.pull) != null) && pulls.size === 1 ? pulls : new Set(); };
  const foldable = id => { if (riderLeads().has(Number(id))) return [];
    const pulls = leadPulls(id); return (riderRows()[String(id)] || []).filter(r => pulls.has(Number(r.pr))); };
  const riderFold = id => { const rows = foldable(id);
    if (!rows.length) return '';
    const pulls = [...new Set(rows.map(r => `#${r.pr}`))].join(', ');
    return html` <details class="riders"><summary>${String(rows.length)} ${rows.length === 1 ? 'rider' : 'riders'} on ${pulls}</summary><ul>${rows.map(r => html`<li><a href="${shell.itemHref(r.id)}">#${String(r.id)} ${r.title}</a></li>`)}</ul></details>`; };
  const itemLink = (id, title, fold = true) => html`<a href="${shell.itemHref(id)}">#${id} ${title}</a>${fold ? riderFold(id) : ''}`;
  const entryId = (l, r) => `entry:${l.path}:${r.item}`;
  // The PNGs the lane drew of the row's changed dashboard pages (sd:6728), or why it drew none.
  const shots = r => r.shots ? html` · screenshots ${r.shots.map((f, i) => html`${i ? ', ' : ''}<a href="${f.url}" target="_blank" rel="noopener">${f.name}</a>`)}`
    : r.shots_warning ? html` · screenshots not drawn: ${r.shots_warning}` : '';
  // `p`, a prepared entry's pull-request wait (pack sd:7859): in a manual-merge repo the lane stops prepared and the PR
  // waits on a person's review, so the row leads with that wait and keeps its Retry and Approve.
  // A blocked entry's Retry, Approve and Fix, on its own row or, with its Details, on its item's Parked row (pack sd:9425).
  const unblock = (l, r) => { const e = { ...r, lane: l.path }; return html`${again(e, l.runner_merge === 'manual')}${mendBtn(e)}`; };
  // sd:9657: a click on that Parked row selects the task, so its Details button selects the entry.
  const entryBtn = (l, r) => html`<button class="btn quiet sm" type="button" data-entry="${entryId(l, r)}" aria-label="Show lane entry sd:${String(r.item)} in Details">Details</button>`;
  // sd:12787: `waits`, the PR waits of an item whose row this is in place of a PR row: their Open PR links.
  // One link per pull request: two waits may name one pull.
  const waitLinks = (waits = []) => html`${waits.filter((w, i) => w && waits.findIndex(x => x && x.url === w.url) === i).map(prWaitLink)}`;
  function entryRow(l, r, p, waits) {
    const [s0, type, facts] = ENTRY[r.state](r), last = l.rows.filter(x => x.state === 'next' && !x.tripped).length, e = { ...r, lane: l.path };
    const s = p ? (p.on === 'you' ? 'warning' : 'queued') : s0;
    // sd:12787 (sd:12570's check): a prepared entry stopped for a person's review in a manual-merge lane waits on review
    // with or without a PR wait read: it counts in review, never blocked.
    const review = r.state === 'blocked' && (r.status === 'prepared' || (r.waits && r.who !== 'checks')) ? (p ? p.on : /^reviewers/.test(r.who) ? 'reviewers' : 'you') : p && p.on;
    const ctl = html`${['next', 'tripped'].includes(r.state) ? controls(e, last) : r.state === 'blocked' ? unblock(l, r) : r.state === 'merging' ? free(e) : ''}${hotSel(r.hotfix, `hot-entry-${r.item}-${r.state}`)}`;
    const id = r.state === 'building' ? null : entryId(l, r);
    return [type, s, html`<tr class="child" data-type="${type}"${id ? html` data-id="${id}" aria-selected="${String(row() === id)}"` : ''}${r.held ? html` data-held=""` : ''}${p ? html` data-pr="${String(p.item)}"` : ''}>${marker(s, type)}
      <td class="what">${r.state === 'building' ? html`<code>${r.builder}</code>` : itemLink(r.item, r.title)}</td>
      <td class="detail">${p ? html`${prFacts(p)} · ` : review ? html`<b>awaiting review</b> · ` : ''}${facts}${shots(r)}</td><td class="num">${r.state === 'next' ? (r.position == null ? '' : `#${r.position}`) : p ? dur(p.waited) : ''}</td>
      <td class="act">${ctl}${waitLinks([p, ...(waits || [])])}${id ? shell.commands.rowActions(id) : ''}</td></tr>`, review, undefined, p && p.approved];
  }
  // A build run's state (pack sd:6095): working; merging (in the lane, waits on review, sd:8960); waiting on me (held,
  // or an open question asks); stalled (the log has not grown for 15 min); lost (no supervisor beat for 3 min, which the
  // dispatcher's next reap settles).
  // sd:11152: review is an unmanaged repository's run at enqueued, waiting on the operator to mark its draft pull request
  // ready (no lane, no builder): the warning lamp, as a PR row on you. Once the wait is read, its PR row covers the run.
  const RUNSTATE = { working: 'ok', merging: 'queued', review: 'warning', waiting: 'warning', stalled: 'caution', lost: 'unknown' };
  // Operator 2026-11-24 (pack sd:10306): each member's blocking review rounds, builder and lane, after its title.
  const rounds = m => m.reviews ? html` <span class="via" title="${`${m.reviews} rounds ended on blockers: builder reviews, gates and lane reviews${m.bundle ? '; the bundle\'s builder rounds are noted on this lead item' : ''}`}">· ${m.reviews} ${m.reviews === 1 ? 'review' : 'reviews'}</span>` : '';
  const names = r => r.items.length ? html`${r.items.map((m, i) => html`${i ? '; ' : ''}${itemLink(m.item, m.title)}${rounds(m)}`)}` : 'no items recorded';
  const bb = (act, r, label, aria, off) => html`<button class="btn quiet sm" type="button" data-build="${act}" data-run="${r.run}" aria-label="${aria}"${off ? html` disabled title="${off}"` : QV.busy ? html` disabled` : ''}>${label}</button>`;
  // Open PR (pack sd:6020 ruling #31553): the pull request `sd-ship` opened for the row's branch; none shows nothing.
  const prLink = r => r.pull ? html`<a class="btn quiet sm" href="${r.pull}" target="_blank" rel="noopener noreferrer" aria-label="Open the pull request of run ${r.run} on GitHub">Open PR</a>` : '';
  // A satellite's run (pack sd:7933) logs on that host: the row names the host and the log path, and copies no tail here.
  const hostFacts = r => r.host ? html` · on ${r.host} · log <code>${r.log || 'not recorded'}</code>` : '';
  const logBtn = r => r.log && !r.host ? html`<button class="btn quiet sm" type="button" data-copy="${`tail -f ${shell.shq(r.log)}`}" aria-label="Copy the command that follows the log of run ${r.run}">Log</button>` : '';
  const asgBtn = n => html`<button class="btn quiet sm" type="button" data-copy="sd builds get ${String(n)}" aria-label="Copy the command that shows build ${String(n)}">Show build</button>`;
  // A lead's in-session builder (pack sd:7221): its worktree, branch, budget's end and last beat; its lead ends it.
  const teamFacts = r => html`<b>${r.state}</b> · teammate · worktree <code>${r.worktree}</code> · branch ${r.branch || 'not recorded'} · due ${at(r.due)} · ${r.beat == null ? 'no beat yet' : `beat ${dur(r.beat)} ago`}`;
  // sd:14119: a closed press builds exactly its items, and no other queued item joins it. A queued row names
  // them; a run row lists its items already, so it says the word alone.
  const closedFact = (ids, named) => Array.isArray(ids) && ids.length ? ` · closed bundle${named ? `: ${ids.map(n => `sd:${Number(n)}`).join(', ')}` : ''}` : '';
  function runRow(r, waits) {
    const s = RUNSTATE[r.state] || 'unknown', id = `run:${r.run}`;
    // sd:11152: a run waiting on its draft pull request is a PR row in shape: type blocked, counted in review alone.
    const pr = r.state === 'review', t = pr ? 'blocked' : 'working';
    // pack sd:10306: a run that holds a builder now (`builder`: working or stalled, not at a lane step) counts in building.
    return [t, s, html`<tr class="child" data-type="${t}" data-run="${r.run}" data-id="${id}" aria-selected="${String(row() === id)}">${marker(s, t)}
      <td class="what">${names(r)}</td>
      <td class="detail">${r.teammate ? teamFacts(r) : pr ? html`<b>waiting on you</b> · mark its draft pull request ready · build ${r.run} · ${r.pull ? html`<a href="${r.pull}" target="_blank" rel="noopener noreferrer">${r.pull}</a>` : 'pull request not recorded'} · ${usd(r.usd || 0)} spent` : html`<b>${r.state}</b> · build ${r.run} · ${r.model || 'model not recorded'} · step <b>${r.step}</b> · ${r.quiet == null ? 'no output yet' : `output ${dur(r.quiet)} ago`} · ${usd(r.usd || 0)} so far`}${hostFacts(r)}${closedFact(r.closed)}${r.why && !pr ? ` · ${r.why}` : ''}${r.cancel_requested ? ` · cancel requested: ${r.cancel_requested}` : ''}</td>
      <td class="num">${dur(r.elapsed)}</td>
      <td class="act"><div class="ctl" role="group" aria-label="Run ${r.run}">${bb('cancel', r, 'Cancel…', `Cancel build run ${r.run}`, r.cancel.allowed ? '' : r.cancel.reason || 'cancel is off')}${prLink(r)}${logBtn(r)}</div>${waitLinks((waits || []).filter(w => w && w.url !== r.pull))}${hotSel(r.hotfix, `hot-run-${r.run}`)}</td></tr>`, pr ? 'you' : undefined, !r.teammate && !!r.builder];
  }
  // Runner builds (pack sd:7115, sd:7217): the queued and running ones no open build run holds.
  // A queued build of another host's lane whose dispatcher beats that it claims nothing names that reason (pack sd:7933).
  const waitOn = a => ((QV.built || {}).unclaimed || {})[String(a.id)] || '';
  const asgRow = (a, waits) => ['working', a.status === 'running' ? 'ok' : 'queued', html`<tr class="child" data-type="working">${marker(a.status === 'running' ? 'ok' : 'queued', 'working')}
    <td class="what">${a.item ? itemLink(a.item, a.title || a.role) : a.title || a.role}</td>
    <td class="detail"><b>${a.status}</b> · build ${String(a.id)} · ${a.role} · since ${at(a.started || a.queued_at)}${waitOn(a) ? ` · ${waitOn(a)}` : ''}${closedFact(a.closed, true)}</td><td class="num"></td>
    <td class="act"><div class="ctl" role="group" aria-label="Build ${String(a.id)}">${asgBtn(a.id)}</div>${waitLinks(waits)}</td></tr>`];
  // system sd:8651: each blocked build `sd today` lists (/api/queue/runner's `blocked`), with its reason. Retry is
  // its bundle lead's (/api/queue/builds/retry), as is Send to builder (sd:16123), which asks for a finding, notes it on
  // each item and queues the bundle again, so its next builder resumes the kept worktree with it. Cancel asks first and posts the build cancel route; off says why.
  const ab = (act, a, label, aria, off) => html`<button class="btn quiet sm" type="button" data-asg="${act}" data-id="${String(a.id)}" aria-label="${aria}"${off ? html` disabled title="${off}"` : QV.busy ? html` disabled` : ''}>${label}</button>`;
  const blockedAsg = (a, waits) => ['blocked', 'warning', html`<tr class="child" data-type="blocked" data-asg-row="${String(a.id)}">${marker('warning', 'blocked')}
    <td class="what">${a.item ? itemLink(a.item, a.title) : a.title}</td>
    <td class="detail"><b>blocked build</b> · build ${String(a.id)}${a.lead !== a.id ? ` of bundle ${a.lead}` : ''} · ${a.why} · since ${at(a.since)}</td><td class="num"></td>
    <td class="act">${asgCtl(a)}${waitLinks(waits)}</td></tr>`];
  // Its Retry, Send to builder and Cancel, on its own row or on its parked item's Parked row (pack sd:9425).
  function asgCtl(a) {
    return html`<div class="ctl" role="group" aria-label="Build ${String(a.id)}">${ab('retry', a, 'Retry', `Retry build ${a.id}: queue its bundle again`, a.retry.allowed ? '' : a.retry.reason || 'retry is off')}${
      ab('send', a, 'Send to builder…', `Send a finding to the builder of build ${a.id}`, !a.retry.allowed ? a.retry.reason || 'retry is off' : a.lead !== a.id ? `send it from its lead's row, build ${a.lead}: the bundle's builder reads it there` : '')}${ab('cancel', a, 'Cancel…', `Cancel build ${a.id}`, a.cancel.allowed ? '' : a.cancel.reason || 'cancel is off')}${asgBtn(a.id)}</div>`;
  }
  // A live item (In motion's sources: worktrees and processes, herdr agents, Fix notes, lane-less sessions): its sessions in
  // the row, Open item, Show build and Fix in its actions, and its Details on a click (sd:6714).
  function liveRow(item, rows) {
    const sure = rows.every(r => r.verified), s = sure ? 'ok' : 'unknown', top = rows[0], id = `live:${item}`;
    return ['working', s, html`<tr class="child" data-type="working" data-item="${item}" data-id="${id}" aria-selected="${String(row() === id)}">${marker(s, 'working')}
      <td class="what">${itemLink(item, top.title)}</td>
      <td class="detail"><ul class="sessions">${rows.map(r => html`<li>${r.verified ? '' : html`<span class="g-unknown" title="not confirmed">${GLYPH.unknown} </span>`}${r.session}<span class="via">${r.via}</span></li>`)}</ul></td>
      <td class="num">${top.elapsed || 'not known'}</td><td class="act">${shell.commands.rowActions(id)}</td></tr>`];
  }
  // pack sd:7859: an item whose pull request waits on review (/api/queue's `prs`) is blocked by its PR, not working: on
  // you (changes requested, failing checks, a comment to answer) needs you; on reviewers or on a required check (sd:15449) waits. It counts in the blocked box.
  // sd:8116: a draft says so, as does a wait that rests on GitHub's newest event; a stale one, read over a day ago,
  // waits on no one until the next read.
  const prTags = p => `${p.draft ? ' · draft' : ''}${p.approximate ? ' · approx.' : ''}`;
  const prFacts = p => p.stale ? html`<b>PR not read for a day</b> · last wait since ${at(p.since)}${prTags(p)}`
    : html`<b>blocked: PR</b> · on ${p.on === 'checks' ? (p.checks || []).join(', ') || 'checks' : p.on} · waited ${dur(p.waited)} since ${at(p.since)}${prTags(p)}`;
  const prWaitLink = p => html`<div class="ctl" role="group" aria-label="Pull request of sd:${String(p.item)}"><a class="btn quiet sm" href="${p.url}" target="_blank" rel="noopener noreferrer" aria-label="Open the pull request of sd:${p.item} on GitHub">Open PR</a></div>`;
  // sd:8142: a PR no item links (`item` null) is keyed and linked by its URL, named `owner/repo#N`.
  // sd:9258: an unlinked pull's link says its GitHub `slug`; its `repo` is the key it groups under.
  const prRow = p => { const s = p.stale ? 'unknown' : p.on === 'you' ? 'warning' : 'queued';
    return ['blocked', s, html`<tr class="child" data-type="blocked" data-pr="${p.item == null ? p.url : String(p.item)}">${marker(s, 'blocked')}
    <td class="what">${p.item == null ? html`<a href="${p.url}" target="_blank" rel="noopener noreferrer">${p.slug || p.repo}#${p.url.split('/').pop()} ${p.title}</a>`
      : itemLink(p.item, p.title)}</td>
    <td class="detail">${prFacts(p)}</td><td class="num">${p.stale ? '' : dur(p.waited)}</td>
    <td class="act">${p.item == null ? '' : prWaitLink(p)}</td></tr>`, p.on, undefined, p.approved]; };
  // A suggested row (pack sd:7271) is a task: a click shows the Tasks page's Details, and its act is Build on a ready one,
  // else its next status, as on Tasks. Its detail says why it is suggested (pack sd:7314): ready, due today or before
  // (pack sd:8238), planned for its due date, or unscheduled, with its priority; a row not ready shows its status too.
  const P = r => r.priority == null ? '' : `P${r.priority}`;
  const WHY = { ready: r => ['ready', P(r)], due: r => [`due ${r.due}`, P(r), r.status], planned: r => [`planned for ${r.due}`, P(r), r.status], unscheduled: r => [`unscheduled ${P(r)}`.trim(), r.status] };
  // sd:8565: a row whose item has a live build (a Build queued one) says so.
  const runFor = id => (((QV.runner || {}).live) || []).find(a => Number(a.item) === Number(id));
  const runNote = id => { const a = runFor(id); return a ? ` · build ${a.status} · build ${a.id}` : ''; };
  const suggestRow = r => ['suggested', 'queued', html`<tr class="child" data-type="suggested" data-item="${r.id}" data-id="${String(r.id)}" aria-selected="${String(row() === String(r.id))}">${marker('queued', 'suggested')}
    <td class="what">${itemLink(r.id, r.title, false)}</td>
    <td class="detail">${[...(WHY[r.why] || WHY.ready)(r), TD.people(TASKS.get(String(r.id)))].filter(Boolean).join(' · ')}${runNote(r.id)}</td><td class="num">${r.since ? age(r.since) : ''}</td><td class="act">${shell.commands.rowActions(String(r.id))}</td></tr>`];
  // What sd-next offers next (pack sd:7314): the read's `queues.suggested`, ranked by sd_db.today.suggested (ready, due,
  // planned, then unscheduled), less the items live now, in that order (sd:10760: no per-repo cap). An item with no repo is
  // no row (pack sd:7731): Suggested draws no Unassociated group; Tasks still lists it.
  function suggested(doc) {
    const live = new Set(((doc.active || {}).rows || []).map(r => r.item)), found = new Map();
    ((doc.queues || {}).suggested || []).filter(r => r.repo && !live.has(r.id) && !ADV.has(Number(r.id))).forEach(r => {
      found.set(String(r.id), r); });
    return found;
  }
  // A parked or advisory task's row, as Tasks reads it; its act is Tasks' list row's.
  const OPENS = { blocked: 'caution', in_progress: 'ok' }; // a blocked task is a look, not a lane's needs-you
  // sd:12744: a parked task's status reads parked, so the row names the status the park left after it, never 'parked · parked'.
  const openRow = (t, type, waits = []) => [type, OPENS[t.status] || 'queued', html`<tr class="child" data-type="${type}" data-item="${t.key}" data-id="${t.key}" aria-selected="${String(row() === t.key)}">${marker(OPENS[t.status] || 'queued', type)}
    <td class="what">${itemLink(t.id, t.title, false)}</td>
    <td class="detail">${String(t.status).replace(/_/g, ' ')}${t.status === 'parked' && t.parkFrom && t.parkFrom !== 'parked' ? ` · ${String(t.parkFrom).replace(/_/g, ' ')}` : ''}${t.p ? ` · P${t.p}` : ''}${t.external ? ` · ${TD.people(t)}` : ''}${runNote(t.id)}${waits.map(w => ` · ${w.text}`).join('')}</td><td class="num">${t.since ? age(t.since) : ''}</td><td class="act">${waits.map(w => w.ctl)}${shell.commands.rowActions(t.key)}</td></tr>`];
  // TASKS, from the /api/tasks read, and the build targets its rows name.
  function setTasks() { TD.targets(QV.tasks); TASKS = new Map((QV.tasks ? QV.tasks.rows : []).map(TD.shape).map(t => [t.key, t])); }
  // pack sd:7699: an idea kind (/api/tasks' `ideas`, reads.IDEA_KINDS) is no Queue row; ideas live on Writing.
  // sd:10915: parkedAll is every parked task, hidden advisories and watch items (sd:16261) too: the set whose blocked
  // rows fold into Parked, so a hidden one stays parked and its blocked rows stay out of Blocked. parkedTasks is the
  // ones drawn and counted.
  const parkedAll = () => { const ideas = new Set((QV.tasks && QV.tasks.ideas) || []); TD.targets(QV.tasks);
    return QV.tasks ? QV.tasks.rows.filter(t => t.parked && !ideas.has(t.kind)).map(TD.shape) : []; };
  const parkedTasks = () => parkedAll().filter(t => !t.watch && !advTask(t));
  // sd:9258: a parked task with no repo is no row (pack sd:7731), so no row object; sd:14284: no count either.
  const parkedItems = () => new Map(parkedTasks().filter(t => t.repo_path).map(t => [t.key, t]));
  // sd:11198: the Adv box's rows: every open advisory task with a repo, no idea kind, whatever the filter says.
  const advItems = () => { const ideas = new Set((QV.tasks && QV.tasks.ideas) || []);
    return new Map((QV.tasks ? QV.tasks.rows : []).filter(t => t.advisory && t.status !== 'done' && t.repo_path && !ideas.has(t.kind)).map(TD.shape).map(t => [t.key, t])); };
  // A task's read row (SROW) holds while it is still an item row at the revision its /api/tasks row has (pack sd:7251): a
  // row read at another revision is dropped, so taskOf acts on the fresh row, not the status it had when it was selected.
  // sd:13977: a tracker sync writes the shadow row, not the item, so `external` moves at the same revision; the
  // selected row's Details draw again then, as no Details read follows (TD.adopt reads again on a revision alone).
  const rowMoved = (a, b) => a.revision !== b.revision || JSON.stringify(a.external ?? null) !== JSON.stringify(b.external ?? null);
  // sd:13977 review: a filter press or a Today read compares the same, older tasks read again; only a newer one moves it.
  // Lane review: a dropped row left the selected item no row to compare, so its next sync (the owner changed back) drew
  // nothing. The selected item takes its tasks row whenever it holds none (it moved, its Details read failed, or it
  // left the lists and came back) and its Details draw; any other item is read again when it is selected (pickItem).
  // Review round 3: a row back on the lists drew as retired, its fields off and no action: its command object, and its
  // notes' and builds', are put after this runs (qAdopt, the reader). keepRow puts the row's as a Details read does
  // (got), and putAll its notes' and builds', before the draw.
  const keepRow = t => { SROW.set(t.key, t); SAT.set(t.key, QV.tasksAt || 0); shell.commands.put(TD.objectOf(t)); };
  const freshRows = () => {
    [...SROW].filter(([k, t]) => !isItem(k) || (listedTask(k) && (QV.tasksAt || 0) > (SAT.get(k) || 0)
      && rowMoved(listedTask(k), t))).forEach(([k]) => { SROW.delete(k); SAT.delete(k); });
    const k = row(), t = TD && isItem(k) && !SROW.has(k) && listedTask(k);
    if (t) { keepRow(t); TD.putAll(); TD.renderDetails(); }
  };
  // sd:9761: a lane's drawn rows, one per item: its first entry (the lane lists them merging, next, blocked). The entries
  // that landed today are in the read for the lamps and draw none (sd:16123). The rows and the entry commands and Details
  // (qAdopt) both read this, so a hidden entry, which shares the drawn one's id, never replaces it.
  const drawnRows = l => { const seen = new Set();
    return l.rows.filter(r => r.state !== 'landed' && (r.item == null || (!seen.has(r.item) && !!seen.add(r.item)))); };
  // sd:9078: the items with a lane entry not yet ended.
  const lanedItems = () => new Set((QV.lanes ? QV.lanes.lanes : []).flatMap(drawnRows).filter(r => r.item != null).map(r => Number(r.item)));
  // pack sd:11952: each lane's host by repo key, from the lanes read: a repo whose lane lists no entry gets its group
  // later, from a suggested, parked or advisory row, and still names where its lane runs.
  const laneHosts = () => new Map((QV.lanes ? QV.lanes.lanes : []).map(l => [repoKey(l.key), l.host]));
  // pack sd:11958: the hosts the lanes name, hub first; the host filter keeps one, or All ('') when fewer than two
  // hosts run lanes or ?host= names one no lane runs on.
  const hostList = () => [...new Set(laneHosts().values())].filter(Boolean).sort((a, b) => (b === 'hub') - (a === 'hub') || a.localeCompare(b));
  const qPick = () => { const h = hostList(); return h.length > 1 && h.includes(qHost) ? qHost : ''; };
  // Each Queue filter write keeps both keys: shell.url writes only the keys it is given.
  const qUrl = () => shell.url({ show: QSHOW.filter(v => qShow.has(v)).join(','), ...(qHost ? { host: qHost } : {}) });
  // An explicit open of a repo whose lane runs on another host sets the filter back to All, or it opens nothing.
  const qReveal = key => { const pick = qPick(), h = laneHosts().get(key); if (pick && h && h !== pick) { qHost = ''; qUrl(); } };
  // Each repo's children, from the four reads, each with the rows the filters show; queueView draws a repo that shows one.
  function qGroups() {
    // sd:12922: `items`, the items the row stands for, so a rider's row folds under its lead's.
    // sd:13784 review, class: External must not drop a row other rows folded into. `carries` is a Parked row holding
    // its item's blocked build or lane entry (`aside`), their reasons and controls: it stays, External on or off.
    const G = new Map(), add = (repo, [type, s, tr, pr, build, approved], items = [], carries = false) => {
      const k = repoKey(repo);
      if (!G.has(k)) G.set(k, { key: k, host: '', rows: [] });
      G.get(k).rows.push({ type, s, tr, pr, build, approved: !!approved, ext: LISTED.includes(type) && isExt(items), carries, items: items.filter(i => i != null).map(Number) });
    };
    const live = new Map(), prs = ((QV.lanes || {}).prs || {}).rows || [], waits = new Set(prs.filter(p => p.item != null).map(p => Number(p.item)));
    // sd:12787 (operator 2026-12-06): each item is one row, in the box of its current state. `took` holds the items a
    // state row drew (live, run, build, lane entry, PR wait), then the parked and suggested ones; a later row of a
    // taken item is no row, so a run fixing an open PR's review is its run row, which offers Open PR.
    const waitsOf = ids => prs.filter(p => p.item != null && ids.some(i => i != null && Number(i) === Number(p.item)));
    const took = new Set(), own = ids => ids.forEach(i => { if (i != null) took.add(Number(i)); }), untaken = i => !took.has(Number(i));
    // sd:9078: an item with a lane entry not yet ended is that entry's row alone: no live-session, run or blocked
    // build row beside it.
    const laned = lanedItems();
    const B = QV.built && !QV.built.error ? QV.built : { runs: [] }, held = new Set();
    // sd:9022: a run in the lane (merging) whose every member waits on its PR is that PR row alone; its builds stay
    // held, so no runner row. A working, stalled, lost or waiting run keeps its row and its actions.
    // sd:9078: a done or cancelled member waits on nothing, and a member's lane entry covers it as its PR row does.
    const shown = m => waits.has(Number(m.item)) || laned.has(Number(m.item));
    // sd:9114: a run whose pull request is a PR row is that row alone, a bundle member with no PR row of its own too.
    const pulls = new Set(prs.map(p => p.url).filter(Boolean));
    const inPr = r => ['merging', 'review'].includes(r.state) && ((r.pull && pulls.has(r.pull)) || (r.items.some(shown)
      && r.items.filter(m => !['done', 'cancelled'].includes(m.status)).every(shown)));
    // sd:11165: a session in a build run's worktree for one of the run's items is that run's builder: the run's row
    // alone, while the run is read and drawn. A session for another item there is that item's work and keeps its row,
    // as does a member's session under a run drawn as its PR row (`inPr`): the run's row is not there to stand for it.
    const runs = new Map(B.runs.filter(r => !inPr(r)).map(r => [r.run, new Set((r.items || []).map(m => Number(m.item)))]));
    // pack sd:7859: an item waiting on its PR is its PR row alone: no live-session or suggested row beside it.
    ((ACTIVE || {}).rows || []).filter(r => !waits.has(Number(r.item)) && !laned.has(Number(r.item)) && !(r.run && runs.has(r.run) && runs.get(r.run).has(Number(r.item))))
      .forEach(r => { if (!live.has(r.item)) live.set(r.item, []); live.get(r.item).push(r); });
    live.forEach((rows, item) => { own([item]); add(rows[0].repo, liveRow(item, rows), [item]); });
    B.runs.forEach(r => { r.items.forEach(m => held.add(m.build)); if (inPr(r)) return;
      const ids = r.items.filter(m => !['done', 'cancelled'].includes(m.status)).map(m => m.item);
      own(ids); add(r.repo, runRow(r, waitsOf(ids)), ids); });
    ((QV.runner || {}).live || []).filter(a => !held.has(a.id)).forEach(a => { own([a.item]); add(a.repo, asgRow(a, waitsOf([a.item])), [a.item]); });
    // pack sd:9425: a parked item is its Parked row alone: a blocked build or lane entry of it is no row and counts in no
    // box; the Parked row says why it waits instead. A parked task with no repo is no row, so its blocked rows stay.
    const parked = new Set(parkedAll().filter(t => t.repo_path).map(t => Number(t.id))), why = new Map();
    // Each blocked row's reason and its controls move to the Parked row, so the item can still be retried or cancelled.
    // sd:12787 review: not while another row takes the item (a live or run row before, a PR wait after): no Parked
    // row would carry them. The blocked row stays, its controls and Open PR link with it.
    const aside = (item, text, ctl) => parked.has(Number(item)) && untaken(item) && !waits.has(Number(item)) && !!why.set(Number(item), [...(why.get(Number(item)) || []), { text, ctl }]);
    ((QV.runner || {}).blocked || []).filter(a => !held.has(a.id) && !laned.has(Number(a.item))
      && !aside(a.item, `blocked build · build ${a.id} · ${a.why}`, asgCtl(a))).forEach(a => { own([a.item]); add(a.repo, blockedAsg(a, waitsOf([a.item])), [a.item]); });
    // A prepared entry and its item's PR wait are one row (pack sd:7859): the lane's, leading with the wait.
    const drawn = new Set(), hosts = laneHosts();
    (QV.lanes ? QV.lanes.lanes : []).forEach(l => { drawnRows(l).forEach(r => {
      const p = r.state === 'blocked' && (r.status === 'prepared' || r.waits) && r.item != null ? waitsOf([r.item])[0] : undefined;
      if (p) drawn.add(p);
      if (r.state === 'blocked' && !p && aside(r.item, `lane ${stopped(r)} · ${r.reason}`, html`${unblock(l, r)}${entryBtn(l, r)}${shell.commands.rowActions(entryId(l, r))}`)) return;
      own([r.item]);
      add(l.key, entryRow(l, r, p, r.item != null ? waitsOf([r.item]) : []), [r.item]); }); });
    // sd:12787: a PR wait of an item the lane drew is that lane row alone.
    prs.filter(p => !drawn.has(p) && (p.item == null || untaken(p.item))).forEach(p => { own([p.item]); add(p.repo, prRow(p), [p.item]); });
    // sd:9247: each repo's parked tasks (no idea kind); hidden until their box is pressed. sd:12787: an item a state
    // row drew is that row alone. A task with no repo is no row (pack sd:7731), as in Suggested, and no count (sd:14284).
    parkedTasks().filter(t => t.repo_path && untaken(t.id)).forEach(t => { own([t.id]); add(t.repo_path, openRow(t, 'parked', why.get(Number(t.id))), [t.id], why.has(Number(t.id))); });
    // sd:9761: an item with an open lane entry is that row alone: no suggested row beside it.
    SUGG.forEach(r => { if (untaken(r.id)) { own([r.id]); add(r.repo, suggestRow(r), [r.id]); } });
    // sd:11198: each open advisory task no other box holds is one advisory row, hidden or shown by the filter, so the
    // Adv box counts the rows its press opens; hidden until then, as a parked row is.
    ADVI.forEach(t => { if (untaken(t.id)) add(t.repo_path, openRow(t, 'advisory'), [t.id]); });
    // sd:12922 (operator 2026-12-07): a rider (a blocked item riding another's pull request) is no row while its
    // lead has a state row (live, run, build, lane entry, PR wait), itself no rider: the lead's row names its riders
    // (riderFold). sd:12922 review: a lead whose only row a filter or box hides (suggested, parked,
    // advisory) folds nothing, so no rider leaves sight and no filter moves the fold. A rider whose lead has no such
    // row keeps its own. A folded rider counts in no box.
    const rider = riderLeads(), leads = new Set([...G.values()].flatMap(g => g.rows).filter(c => !QSHOW.includes(c.type))
      .flatMap(c => c.items).filter(i => !rider.has(i)));
    // sd:12922 review round 3: only the riders of a pull request the lead is on fold (foldable), and only a rider's
    // suggested row: a rider's own state, parked or advisory row carries its status and its controls
    // (Retry, Cancel, Fix, Open PR), which no list entry under the lead offers, so it stays.
    const folded = i => rider.has(i) && leads.has(rider.get(i)) && foldable(rider.get(i)).some(r => Number(r.id) === i);
    G.forEach(g => { g.rows = g.rows.filter(c => !(c.type === 'suggested' && c.items.length && c.items.every(folded))); });
    const RANK = { warning: 0, caution: 1, unknown: 2, ok: 3, queued: 4 };
    // pack sd:7679: the busiest repo first, box by box in BUSY's order, each most first; then the name. Unassociated last.
    const busy = (a, b) => BUSY.reduce((d, t) => d || b.n[t] - a.n[t], 0);
    // sd:11820: a paused repository is a group with no row too, so its Resume builds stays when its work ends.
    const pk = QV.built && QV.built.pickup, paused = new Set(pk && !pk.error ? Object.keys(pk.paused || {}).map(repoKey).filter(Boolean) : []);
    paused.forEach(k => { if (!G.has(k)) G.set(k, { key: k, host: '', rows: [] }); });
    return [...G.values()].map(g => {
      const ext = g.rows.filter(c => c.ext), rows = g.rows.filter(c => !c.ext || c.carries || qOn('external'));
      const shown = rows.filter(c => (qOnly ? ofType(c, qOnly) : !QSHOW.includes(c.type) || qOn(c.type) || (c.ext && qOn('external'))) && qMatch(c)).sort((a, b) => QTYPES.indexOf(a.type) - QTYPES.indexOf(b.type));
      // pack sd:8083: a PR wait counts in review, not blocked, so no row counts twice.
      const n = { ...Object.fromEntries(BOXES.map(t => [t, rows.filter(inBox(t)).length])), external: ext.length };
      return { ...g, rows, ext, host: hosts.get(g.key) || '', paused: paused.has(g.key), shown, n, s: shown.reduce((w, c) => RANK[c.s] < RANK[w] ? c.s : w, 'queued') };
    }).sort((a, b) => (a.key === '') - (b.key === '') || busy(a, b) || folder(a.key).localeCompare(folder(b.key)) || a.key.localeCompare(b.key));
  }
  // A box's rows: review holds the PR waits, each other box its type less those (pack sd:8083).
  // sd:8116: a stale PR row (unknown, no one to wait on) shows under its repo and counts in no box.
  const stalePr = c => c.type === 'blocked' && c.s === 'unknown';
  // sd:8565: the filter text keeps the rows whose words carry it, an item's #number among them.
  const qMatch = c => !query || low(c.tr.text.replace(/<[^>]*>/g, ' ')).includes(query);
  const inBox = t => t === 'review' ? c => c.pr : t === 'building' ? c => !!c.build && !c.pr
    // Operator 2026-11-24: a building row counts in building alone, so one box mentions it.
    : t === 'working' ? c => c.type === t && !c.build && !c.pr : c => c.type === t && !c.pr && !stalePr(c);
  // pack sd:8005: the page's PR waits, split by who they wait on; '' when there is none. Each repo's are its review box.
  // sd:15449: a PR on a branch that needs no approval, held by a required check, waits on that check, not reviewers.
  const onWho = rows => { const you = rows.filter(c => c.pr === 'you').length, checks = rows.filter(c => c.pr === 'checks').length;
    return { you, checks, them: rows.filter(c => c.pr).length - you - checks,
      say: (them, more = '') => `${you} on you, ${them} on reviewers${checks ? `, ${checks} on checks` : ''}${more}` }; };
  const prTally = rows => { const { you, checks, them, say } = onWho(rows);
    return you + them + checks ? `${you + them + checks} PR review: ${say(them)}` : ''; };
  // A repo row's boxes, left to right in BOXES' order (pack sd:7272, sd:7314,
  // sd:8083, sd:8137), counted from all the repo's rows, so a filter hides no count. A box is lit only when its count is not zero; blocked lights the warning lamp, review the caution lamp when
  // a PR waits on you; the label says every box in words. A lane that was not read counts nothing: the cell says so, not 0.
  // pack sd:8138: each box is a toggle button that shows only its rows under the repo; a zero box is disabled.
  function pips(g) {
    const pip = (box, n, on) => html`<button type="button" class="tile" data-repo="${g.key}" data-tile="${box}" aria-pressed="${String(!!qTile && qTile.repo === g.key && qTile.box === box)}" aria-label="${`Only the ${n} ${box} rows`}"${n ? '' : html` disabled`}><span class="pip${n ? on : ''}" title="${`${n} · ${MEANS[box]}`}">${String(n)}</span></button>`;
    // sd:9258: a tasks read that failed counts no parked task: the box says not read, never 0. sd:11198: the Adv box
    // counts /api/tasks' advisory tasks, so it says the same; and a lane read that failed keeps both boxes, as their
    // rows come from /api/tasks, not the lane.
    const unread = !QV.tasks, notRead = (box, what) => html`<button type="button" class="tile" data-repo="${g.key}" data-tile="${box}" aria-pressed="false" aria-label="${`${what} not read`}" disabled><span class="pip" title="${`${box}: tasks not read: ${QV.tasksErr || 'no answer yet'}`}">${GLYPH.unknown}</span></button>`;
    const said = (box, n) => qOn(box) ? `${n} ${box}` : `${box} off`;
    // sd:15299, sd:15386 (operator 2026-12-21): a Show filter that is off draws no box; today.css hides its label.
    const parkedPip = () => !qOn('parked') ? '' : unread ? notRead('parked', 'Parked tasks') : pip('parked', g.n.parked, ' on');
    const advPip = () => !qOn('advisory') ? '' : unread ? notRead('advisory', 'Advisory items') : pip('advisory', g.n.advisory, ' on');
    const sugPip = s => !qOn('suggested') ? '' : pip('suggested', s, ' on');
    if (g.key && (!QV.lanes || QV.lanes.problems.some(p => repoKey(p.key) === g.key)))
      // sd:11370: a tasks read that failed too says so in both boxes, as it does beside a lane that was read.
      return html`<td class="detail${unread || g.n.parked || g.n.advisory ? ' pipe' : ''}"><span class="g-unknown" aria-hidden="true">${GLYPH.unknown}</span> lane not read${(unread || g.n.parked) && qOn('parked') ? parkedPip() : ''}${(unread || g.n.advisory) && qOn('advisory') ? advPip() : ''}</td>`;
    // sd:15969 (operator 2026-12-26): the boxes read as work moves, so suggested is the leftmost and review sits before merging.
    const { working: w, building: bd, merging: m, next: n, blocked: b, review: v, suggested: s, advisory: ad, parked: pk } = g.n, who = onWho(g.rows), you = who.you;
    // sd:12237: the review box's approved PRs, a green count beside its total; every one approved lights it green, unless
    // one waits on you (caution wins).
    const ok = g.rows.filter(c => c.pr && c.approved).length, okSay = ok ? `, ${ok} approved` : '';
    const reviewPip = () => html`<button type="button" class="tile" data-repo="${g.key}" data-tile="review" aria-pressed="${String(!!qTile && qTile.repo === g.key && qTile.box === 'review')}" aria-label="${`Only the ${v} review rows${okSay}`}"${v ? '' : html` disabled`}><span class="pip${!v ? '' : you ? ' caution' : ok === v ? ' ok' : ' on'}" title="${`${v} · ${MEANS.review} ${who.say(v - you - who.checks, okSay)}.`}">${String(v)}${ok ? html`<b class="ok">${String(ok)}</b>` : ''}</span></button>`;
    // Each box says its count and what it counts, in its title (pack sd:7383); the label above says all six at once.
    return html`<td class="detail pipe" aria-label="${said('suggested', s)}, ${w} working, ${bd} building, ${n} next, ${v} review${ok ? ` (${ok} approved)` : ''}, ${m} merging, ${b} blocked, ${!qOn('advisory') ? 'advisory off' : unread ? 'advisory not read' : `${ad} advisory`}, ${!qOn('parked') ? 'parked off' : unread ? 'parked not read' : `${pk} parked`}">${parkedPip()}${sugPip(s)}${pip('working', w, ' on')}${pip('building', bd, ' on')}${pip('next', n, ' on')}${reviewPip()}${pip('merging', m, ' on')}${pip('blocked', b, ' warn')}${advPip()}</td>`;
  }
  function queueView() {
    const unread = [];
    if (!QV.seen) return;
    // sd:8565: before Today's first answer the view is reading, not failed with an empty reason.
    if (!DOC) { put($('queue'), html`<tr class="empty"><td colspan="5">${failed ? `The queue could not be read: ${failed}. Read again tries again.` : 'Reading the queue…'}</td></tr>`); return; }
    if (!QV.lanes) unread.push(`Lanes not read: ${QV.lanesErr || 'no answer yet'}`);
    else QV.lanes.problems.forEach(p => unread.push(`${p.repo}: lane not read. ${p.error}`));
    if (QV.lanes && QV.lanes.prs && QV.lanes.prs.error) unread.push(QV.lanes.prs.error);
    if (QV.lanes && QV.lanes.riders && QV.lanes.riders.error) unread.push(QV.lanes.riders.error);
    if (!QV.built || QV.built.error) unread.push(`Build runs not read: ${QV.built ? QV.built.error : QV.builtErr || 'no answer yet'}`);
    if (!QV.runner) unread.push(`Runner builds not read: ${QV.runnerErr || 'no answer yet'}`);
    Object.entries((ACTIVE || {}).sources || {}).filter(([, why]) => why).forEach(([k, why]) => unread.push(`${SOURCE[k] || k} not read: ${why}`));
    if (ACTIVE && ACTIVE.error) unread.push(`Sessions not read: ${ACTIVE.error}`);
    const suggOff = (DOC.queues || {}).error || (DOC.queues || {}).suggested_error;
    // sd:16161 review: said with Suggested off too, as External's count needs that read and is always drawn.
    if (suggOff) unread.push(`Suggested items not read: ${suggOff}`);
    if (qShow.has('suggested') && !QV.tasks) unread.push(`Suggested items' and parked tasks not read: ${QV.tasksErr || 'no answer yet'}`);
    else if (!QV.tasks) unread.push(`Parked tasks not read: ${QV.tasksErr || 'no answer yet'}`);
    // pack sd:7251: a filter counts its rows in every repo, before a repo with no row shown is left out.
    // pack sd:11958: the host filter keeps the repos whose lane runs on its host; the tally and counts follow it, the
    // view's own count does not. A repo whose host is not known (no lane, or a lane read that failed: a problem names no
    // host) shows under every host, so an unknown host hides no work. sd:11820: a paused repo shows with no row shown,
    // so its Resume builds stays; typed filter text still hides it, as it hides every repo with no match.
    const pick = qPick(), hosts = laneHosts(), onHost = k => { const h = hosts.get(repoKey(k)); return !pick || !h || h === pick; }, unfiltered = qGroups();
    const all = unfiltered.filter(g => onHost(g.key)), groups = all.filter(g => g.shown.length || (g.paused && !query)), active = unfiltered.flatMap(g => g.rows).filter(c => !QSHOW.includes(c.type)).length;
    if (!groups.some(g => g.key === qOpen)) qOpen = null;
    // sd:12211: a box whose filter goes off is no longer pressed.
    if (qTile && (qTile.repo !== qOpen || (QSHOW.includes(qTile.box) && !qOn(qTile.box)))) qTile = null;
    // sd:14284: each header count is the sum of its box over the repos the view lists (a box counts every row of
    // its repo, so filter text hides no count). A Show filter that is off counts the repos its press would list as
    // well: those with a row of its type that the filter text keeps. A tasks read that failed counts none.
    // sd:16161: External is no box but counts the same way. A filter that is on needs no test: its repos are listed, but
    // for External under another filter's count (qOnly).
    const listed = new Set(groups);
    const box = t => all.filter(g => listed.has(g) || (QSHOW.includes(t) && (t === 'external' ? g.ext : g.rows).some(c => ofType(c, t) && qMatch(c))))
      .reduce((s, g) => s + g.n[t], 0);
    // sd:16161 review: External's rows come from the Suggested read too, so either one failed leaves it no count.
    const n = v => v === 'external' && suggOff ? null : v === 'suggested' || QV.tasks ? box(v) : null;
    // sd:10915: Advisories is the setting row's toggle, not a ?show= key; its count is the open advisory items.
    const adv = DOC.advisories;
    if (adv && adv.error) unread.push(`Advisory items not read: ${adv.error}`);
    // sd:11198: it sits right after Suggested and is drawn as Suggested is: label, count and pressed state alone.
    const advSeg = adv && !adv.error ? [{ v: 'advisory', pressed: !advOff(), label: n('advisory') === null ? html`Advisories` : html`Advisories <span class="n">${String(n('advisory'))}</span>` }] : [];
    const seg = ([v, label]) => ({ v, pressed: qShow.has(v), label: n(v) === null ? html`${label}` : html`${label} <span class="n">${String(n(v))}</span>` });
    const hostNames = hostList(), hostPick = hostNames.length < 2 ? '' : shell.list.pick('qhost', 'Machine', hostNames.map(h => [h, h]), pick);
    // Auto-pickup (pack sd:6097): On or Off, bound to the value this read saw. On has no end (pack sd:8930).
    const pk = QV.built && QV.built.pickup;
    // sd:12628: who last turned it, and why; a row from before the two were kept says so.
    // sd:13732: a resume removes its pause, so the newest lifted one says who lifted it, when and why.
    const lift = pk && (pk.lifted || [])[0];
    const pkBy = `${pk && pk.since ? ` Set ${atOn(pk.since)} by ${pk.who || 'an unrecorded writer'}: ${pk.reason || 'no reason recorded'}.` : ''}${lift ? ` Builds of ${lift.repo === '*' ? 'every repository' : folder(lift.repo)} resumed ${atOn(lift.at)} by ${lift.who || 'an unrecorded writer'}: ${lift.reason || 'no reason recorded'}.` : ''}`;
    // sd:15448 (operator 2026-12-22): one button, last in the bar; its title keeps those facts.
    const pkBtn = !pk ? '' : pk.error ? html`<button class="btn quiet sm" type="button" title="${`Auto-pickup not read: ${pk.error}`}" disabled>Auto-pickup ?</button>`
      : html`<button class="btn quiet sm" type="button" data-pickup="${pk.on ? 'off' : 'on'}" aria-pressed="${String(!!pk.on)}" title="${`${pk.on ? 'Auto-pickup is on: each tick queues ready items into free builder room.' : 'Auto-pickup is off.'}${pkBy}`}"${QV.busy ? html` disabled` : ''}>Auto-pickup: ${pk.on ? 'on' : 'off'}</button>`;
    // sd:16451: the stop, every repository's pause ("*"), drawn on an unread state too: the server takes it whatever
    // this read saw. Its line says who, when and why, and lists what still runs, which finishes, or ends where the stop
    // ends it too (sd:16550). While what runs finishes, the second choice stays on offer.
    const stop = pk && pk.stop, stopBtn = pk ? html`${stop && !stop.now ? html`<button class="btn quiet sm" type="button" data-pause="now" data-repo-path="*" title="End each build, draft and lane check that still runs."${QV.busy ? html` disabled` : ''}>Stop everything now</button>` : ''}<button class="btn quiet sm" type="button" data-pause="${stop ? 'resume' : 'pause'}" data-repo-path="*" title="${stop ? 'Queued builds, lane entries and new builders start again.' : 'Hold every queued build, lane entry and new builder, on every machine. You choose if what runs finishes.'}"${QV.busy ? html` disabled` : ''}>${stop ? 'Resume' : 'Stop'} all builds</button>` : '';
    const held = $('queue-stop'), left = (stop && stop.running) || [], waits = left.filter(r => !r.started).length, run = left.length - waits;
    const limit = (pk && pk.limit) || '';  // sd:16528: why the run limit holds new builder runs
    held.hidden = !stop && !limit;
    put(held, stop ? html`▲ Every build is stopped since ${atOn(stop.since)} by ${stop.by}: ${stop.reason || 'no reason recorded'}. ${stop.now ? `${stop.now} ended what ran too; Resume starts it again. ` : ''}${!stop.running ? `What still runs was not read: ${stop.unread}.`
      : left.length ? html`${[run ? `${run} still ${run === 1 ? 'runs' : 'run'}` : '', waits ? `${waits} ${waits === 1 ? 'waits' : 'wait'} for Resume` : ''].filter(Boolean).join(', ')}.<ul class="listing">${left.map(r => html`<li>${r.what}: ${r.item ? `sd:${r.item} in ` : ''}${folder(r.repo)}, ${r.started || r.ending ? '' : 'waits for Resume at '}${r.step} on ${r.host}.${r.ending ? ' It stops at its next check, within minutes.' : r.end ? html` End it: ${r.first ? `${r.first}, then ` : ''}<code>${r.end}</code>` : r.first ? ` End it: ${r.first}.` : ''}</li>`)}</ul>`
        : 'Nothing still runs.'}` : limit ? html`▲ ${limit[0].toUpperCase()}${limit.slice(1)}.` : html``);
    // sd:15969 (operator 2026-12-26), sd:16123: Show opens with Parked, then Suggested; then the list that is no step of
    // the work. sd:13784: External last. Auto-pickup and the stop close the row, at its right end (shell.css). The view menu is row 1's.
    const bar = html`${shell.list.fseg('qshow', 'Show', [...[['parked', 'Parked'], ['suggested', 'Suggested']].map(seg), ...advSeg, seg(['external', 'External'])])}${hostPick}`;
    if (qBar !== (qBar = `${bar}${pkBtn}${stopBtn}`)) put($('queue-filters'), html`${bar}${pkBtn}${stopBtn}`);
    // sd:14284 review: the tally adds up the boxes the listed repos show, so only theirs, and a box that is off
    // ('–') adds nothing.
    const prs = prTally(groups.flatMap(g => g.rows));
    // sd:8953: the parked rows' boxes; it opens Tasks' Parked chip. sd:14284: a parked task no box holds (no repo,
    // or another row takes it) is no parked row, so the tally leaves it out as the boxes do.
    const parked = qOn('parked') && n('parked') || 0;
    // sd:11499, sd:15969: in the boxes' order, as work moves; the PR waits (the review box) before merging; building and
    // working apart, as the boxes split them (sd:14284). Advisory and suggested count on their filters.
    const word = t => box(t) ? html`<span>${String(box(t))} ${t}</span>` : '';
    put($('queue-tally'), html`${parked ? html`<a href="/tasks?parked=1&amp;realm=all">${String(parked)} parked</a>` : ''}${['working', 'building', 'next'].map(word)}${prs ? html`<span>${prs}</span>` : ''}${['merging', 'blocked'].map(word)}`);
    const said = $('queue-said'); said.hidden = !qSaid; said.textContent = qSaid ? qSaid.text : ''; said.setAttribute('role', qSaid && !qSaid.ok ? 'alert' : 'status');
    // sd:11820: each repo's Pause or Resume of its builds, bound to the paused setting this read saw; a held row says why.
    const pausedKey = g => pk && !pk.error && g.key ? Object.keys(pk.paused || {}).find(k => repoKey(k) === g.key) : undefined;
    const pauseBtn = (g, name) => { if (!pk || pk.error || !g.key) return ''; const on = pausedKey(g);
      return html`<button class="btn quiet sm" type="button" data-pause="${on ? 'resume' : 'pause'}" data-repo-path="${on || g.key}" aria-label="${on ? `Resume ${name}'s builds` : `Pause ${name}'s builds`}"${on ? html` title="${`Paused since ${atOn(pk.paused[on].since)} by ${pk.paused[on].by}: ${pk.paused[on].reason || 'no reason recorded'}`}"` : ''}${QV.busy ? html` disabled` : ''}>${on ? 'Resume builds' : 'Pause builds'}</button>`; };
    const shared = name => groups.filter(x => x.key && folder(x.key) === name).length > 1;
    const parent = g => { const on = qOpen === g.key, name = !g.key ? 'Unassociated' : shared(folder(g.key)) ? g.key : folder(g.key);
      return html`<tr class="repo" data-repo="${g.key}" aria-expanded="${String(on)}">${marker(g.s, 'repo')}
        <td class="what"><button type="button" class="disc" data-open="${g.key}" aria-expanded="${String(on)}" aria-label="${on ? 'Close' : 'Open'} ${name}">${I('chevron-right')}</button><button type="button" class="pick" data-open="${g.key}">${name}</button>${g.host ? html`<small>lane on ${g.host}</small>` : ''}</td>
        ${pips(g)}<td class="num"></td><td class="act">${pauseBtn(g, name)}</td></tr>`; };
    // pack sd:8138: a pressed box shows its rows, hidden by a Show filter or not, under a line that clears it.
    // sd:12382: a count's one-type view (qOnly) holds: the box shows only its rows of that type.
    const kids = g => { if (!qTile || qTile.repo !== g.key) return g.shown.map(c => c.tr);
      const rows = g.rows.filter(inBox(qTile.box)).filter(c => !qOnly || ofType(c, qOnly)).filter(qMatch).sort((a, b) => QTYPES.indexOf(a.type) - QTYPES.indexOf(b.type));
      return [html`<tr class="child tiled"><td colspan="5"><button type="button" class="linkbtn" data-tile-clear="${g.key}">${String(rows.length)} ${qTile.box} (${plural(g.rows.length, 'row')}) · Show all</button></td></tr>`, ...rows.map(c => c.tr)]; };
    // A filter shows each repo's matching rows, open or not.
    put($('queue'), groups.length ? html`${groups.map(g => html`${parent(g)}${qOpen === g.key || query ? kids(g) : ''}`)}`
      : html`<tr class="empty"><td colspan="5">${unread.length ? 'No row in what was read; the line under the table names what was not.'
        : query ? `${pick ? `No lane on ${pick} has a row that matches` : 'No row matches'} “${query}”. Esc clears it.`
        : `${pick ? `No lane on ${pick} is` : 'Nothing is'} working, merging, next or blocked${qShow.size ? ', and no row matches the filters' : ''}.`}</td></tr>`);
    // Flow: the rows the table would list, every repo's at once, as cards in a column per state. A card holds the row's
    // text alone and opens its repo in the table, where the row's controls are: one place acts.
    // Stages (operator 2026-12-24, the first of the three suggestions): the rows that want you, then one line per repo, its
    // rows as one bar by state. A line opens its repo in the table, as a card does.
    const flow = $('queue-flow'), asStages = qView === 'stages', asFlow = qView === 'flow' || asStages;
    $('queue').closest('table').hidden = asFlow; flow.hidden = !asFlow; flow.classList.toggle('stages', asStages);
    if (asFlow) {
      const tmp = document.createElement('tbody'), said = td => { if (!td) return ''; const c = td.cloneNode(true); c.querySelectorAll('.sr, .help, kbd, button:not(.pick)').forEach(x => x.remove()); c.querySelectorAll('*').forEach(x => { x.before(' '); x.after(' '); }); return c.textContent.replace(/\s+/g, ' ').trim(); };
      const cards = groups.flatMap(g => g.shown.map(c => { put(tmp, html`${c.tr}`); const td = tmp.rows[0]?.cells;
        return td ? { type: c.type, s: c.s, key: g.key, repo: g.key ? folder(g.key) : 'Unassociated', what: said(td[1]), detail: said(td[2]), age: said(td[3]) } : null; })).filter(Boolean);
      const cols = QFLOW.filter(t => ['working', 'next', 'merging', 'blocked'].includes(t) || cards.some(c => c.type === t));
      const card = c => html`<li><button type="button" class="flow-card" data-state="${c.s || 'unknown'}" data-flow-open="${c.key}" title="Open this repo in the table"><span class="repo">${c.repo}</span><span class="what">${c.what}</span>${
        c.detail ? html`<span class="detail">${c.detail}</span>` : ''}${c.age ? html`<span class="age">${c.age}</span>` : ''}</button></li>`;
      if (asStages) {
        // In the order work moves, as the Flow view's columns: QFLOW.
        const order = QFLOW.filter(t => cards.some(c => c.type === t));
        const need = cards.filter(c => c.type === 'blocked' || c.s === 'warning'), repos = [...new Set(cards.map(c => c.key))];
        put(flow, html`<section class="flow-col" aria-label="Needs you"><h3>Needs you <span class="n">${String(need.length)}</span></h3>${need.length
          ? html`<ul>${need.map(card)}</ul>` : html`<p class="flow-none">Nothing is blocked or failing.</p>`}</section>
          <section class="stage-rows" aria-label="Stages by repo"><h3>By repo <span class="n">${String(repos.length)}</span></h3>${repos.length ? html`<ul>${repos.map(key => {
            const mine = cards.filter(c => c.key === key), count = s => mine.filter(c => c.type === s).length, parts = order.filter(count);
            return html`<li><button type="button" class="stage-row" data-flow-open="${key}" title="Open this repo in the table"><span class="repo">${mine[0].repo}</span>
              <span class="stage-bar">${parts.map(s => html`<span data-stage="${s}" data-grow="${String(count(s))}">${String(count(s))} ${s}</span> `)}</span></button></li>`; })}</ul>`
            : html`<p class="flow-none">No row to show.</p>`}</section>`);
        // The page's policy takes no style attribute from markup: each part's share is set here.
        flow.querySelectorAll('[data-grow]').forEach(x => { x.style.flexGrow = x.dataset.grow; });
      } else put(flow, html`${cols.map(t => { const mine = cards.filter(c => c.type === t);
        return html`<section class="flow-col${mine.length ? '' : ' none'}" aria-label="${t}"><h3>${t} <span class="n">${String(mine.length)}</span></h3>${mine.length
          ? html`<ul>${mine.map(card)}</ul>`
          : html`<p class="flow-none">Nothing ${t}.</p>`}</section>`; })}`);
    }
    if (QV.prCheck) unread.push(...QV.prCheck);
    const note = $('queue-note'); note.hidden = !unread.length; note.textContent = unread.map(u => `▨ ${u}`).join(' · ');
    shell.view.count('queue', active);
  }
  // sd:11820: Pause or Resume one repo's builds, or every one's ("*", sd:16451), bound to the paused setting the read saw.
  // Stop all builds asks what happens to what runs (sd:16550): finish first, or end it now.
  async function pauseAct(b) {
    if (!QV.built || !QV.built.pickup) return;
    const on = b.dataset.pause === 'resume', all = b.dataset.repoPath === '*';
    let now = b.dataset.pause === 'now';
    if (all && !on) {
      const ends = 'Stop everything now ends each running build, draft and lane check. Commits and worktrees stay, and Resume starts them again. A merge that began finishes; a live session or a teammate builder is listed, not ended.';
      const { yes, values } = await shell.ask({ title: now ? 'Stop everything now?' : 'Stop all builds?', body: now ? ends : `Nothing new starts on any machine until Resume. ${ends}`,
        ok: 'Stop', keep: 'Cancel', danger: true, fields: now ? [] : [{ name: 'running', label: 'What runs', options: [{ value: 'finish', label: 'Finish ongoing work' }, { value: 'now', label: 'Stop everything now' }] }] });
      if (!yes) return;
      now = now || values.running === 'now';
    }
    QV.busy = true; queueView();
    try {
      await shell.post('/api/queue/builds/pickup', { on, value: QV.built.pickup.paused_value, repo: b.dataset.repoPath, ...(now ? { now } : {}) });
      qSaid = { ok: true, text: on ? 'Builds resumed.' : now ? 'Every build stopped; what runs ends now.' : all ? 'Every build stopped. What runs finishes.' : 'Builds paused: queued builds wait for Resume.' };
    } catch (err) {
      qSaid = { ok: false, text: `Builds not ${on ? 'resumed' : all ? 'stopped' : 'paused'}: ${err.message}` };
    }
    QV.busy = false;
    await loadQueue();
  }
  // The view's documents, and Running now beside them unless the page has just read /api/now itself (`fresh`). Nothing
  // waits for /api/now, the slow one: the table and what a write says draw first, and the band when it answers (sd:15983).
  // Of overlapping reads only the newest draws the table, and an older one ends with it, so a read from before a write
  // never brings back what the write ended.
  function loadQueue(fresh) {
    QV.flight = readQueue(QV.n = (QV.n || 0) + 1);
    if (DOC && !fresh) readRun();
    return QV.flight;
  }
  function readRun() {
    const n = ++runN;
    return shell.getJSON('/api/now')
      .then(doc => { if (!Date.parse(doc?.now)) throw new Error('the answer could not be read'); return doc; }) // the shell reads a 200 that is not JSON as {}
      .then(doc => { if (n > runOut) runDoc(doc, n); }, err => { if (n === runN) { RUN = null; runWhy = err.message; runOut = n; } })
      .then(() => { runningBand(); if (DOC) lamps(); });
  }
  async function readQueue(mine) {
    QV.seen = true;
    const get = path => shell.getJSON(path).then(doc => [doc, ''], err => [null, err.message]);
    // The Tasks page's rows feed the Parked and Advisory rows, and Suggested's rows' tasks (pack sd:7334).
    const [[l, le], [b, be], [r, re], [t, te]] = await Promise.all(['/api/queue', '/api/queue/builds', '/api/queue/runner', '/api/tasks'].map(get));
    if (mine !== QV.n) return QV.flight;
    Object.assign(QV, { lanes: l, lanesErr: le, built: b, builtErr: be, runner: r, runnerErr: re, tasks: t, tasksErr: te, tasksAt: (QV.tasksAt || 0) + 1 });
    qAdopt();
    QV.read = true; restore();
  }
  // sd:8565: Today's first read answers before the queue's, so a ?row= that only the queue lists gave way to the first
  // row for good. Once both have answered, that row is selected, unless the selection moved off the first-read one.
  let wanted = null, landed = null;
  function restore() {
    if (!wanted || landed === null || !QV.read) return;
    const id = wanted; wanted = null;
    if (row() === landed && row() !== id && listed(id)) select(id, false);
  }
  // The view's rows from what QV holds: the tasks and lane entries become command objects, and one put before that
  // no read lists now retires (pack sd:7251), as the reader retires a Needs you row: its pick drops, and it is 'not listed'.
  let qPut = new Set();
  function qAdopt() {
    setTasks(); PARKI = parkedItems(); ADVI = advItems(); TD.adopt([...new Map([...ADVI, ...PARKI]).values()]);
    freshRows();
    const now = new Set();
    [...new Map([...ADVI, ...PARKI]).values()].forEach(x => { shell.commands.put(TD.objectOf(taskOf(x.key))); now.add(x.key); });
    QOTHER.clear();
    (QV.lanes ? QV.lanes.lanes : []).forEach(lane => drawnRows(lane).filter(x => x.state !== 'building').forEach(x => {
      const id = entryId(lane, x);
      shell.commands.put({ id, type: 'entry', label: `sd:${x.item}`, item: x.item, worktree: x.worktree, repo: lane.repo });
      QOTHER.set(id, { draw: () => entryDetails(lane, x) }); now.add(id);
    }));
    qPut.forEach(id => { if (now.has(id) || listed(id)) return;
      if (picked.includes(id)) shell.commands.pick(id);
      shell.commands.put({ id, type: 'not listed', label: `${shell.commands.get(id)?.label || id} (no longer listed)` }); });
    qPut = now;
    queueView();
  }
  function entryDetails(l, r) {
    const [s, type, facts] = ENTRY[r.state](r);
    return html`<p class="kind"><span class="g-${s}" aria-hidden="true">${GLYPH[s]}</span> Lane entry · ${type}</p>
      <h2><a href="${shell.itemHref(r.item)}">#${r.item} ${r.title}</a></h2>
      <dl><dt>Repo</dt><dd>${l.repo}</dd><dt>Lane</dt><dd>${l.lane}</dd><dt>State</dt><dd>${r.state}</dd><dt>Facts</dt><dd>${facts}</dd></dl>
      <h3>Act</h3>${shell.commands.bar(entryId(l, r))}<div id="adv"></div>`;
  }
  // The last entry a review started for shows its run under its Details; commands.js reads the run every 10 s until it settles.
  document.addEventListener('adversarial:run', e => {
    const adv = document.getElementById('adv');
    if (adv && e.detail.key.startsWith('change:')) put(adv, html`${window.commands.reviewPane('change', e.detail.key.slice('change:'.length))}`);
  });

  const DONE = { up: 'moved up', down: 'moved down', top: 'moved to the top', hold: 'held', release: 'released', cancel: 'cancelled',
    retry: 'queued again', reject: 'rebutted and queued again', approve: 'approved and queued again', reclaim: 'released from its holder' };
  // A lane write that did not land, said one way on Queue and on Today (pack sd:7315). Only a 4xx wrote nothing
  // (queue_screen.move); a 502, another status or no answer may follow a landed write (sd:3339). A 409 is a queue that
  // changed since the read: the page has read it again, so the line drops the server's "Read it again, then retry", says
  // when, and says a press acts on that read. `read` is false when that read failed or left this repo's lane out: then
  // nothing claims a fresh read.
  // `why` is the reason alone, for a toast that names the row.
  function notDone(repo, item, action, err, read = true) {
    const why = String(err.message).replace(/([^.!?])$/, '$1.'), known = err.status >= 400 && err.status < 500;
    const again = read ? `Read again at ${HM.format(new Date())}; a press now acts on that read.` : 'It was not read again: Read again tries it.';
    const after = err.stale ? `${why.replace(/\s*Read it again, then retry\.$/, '')} ${again}`
      : known ? `${why} The queue is unchanged.`
      : `${why} The lane was ${read ? '' : 'not '}read again; check sd:${item} there before you act again.`;
    // sd:9966: Reject's rebuttal was recorded before its retry failed; only the queueing is not done.
    if (action === 'reject' && err.answer && err.answer.rebutted)
      return { why: after, text: known ? `${repo}: sd:${item} rebutted, not queued again: ${after}` : `${repo}: sd:${item} rebutted; not known whether it was queued again: ${after}` };
    return { why: after, text: known ? `${repo}: sd:${item} not ${DONE[action]}: ${after}` : `${repo}: not known whether sd:${item} was ${DONE[action]}: ${after}` };
  }
  // Cancel, Approve and Release are the writes no verb undoes; each dialog names the entry and the command it runs.
  function grant(l, item, head) {
    const r = l.rows.find(x => x.state === 'blocked' && x.item === item);
    return shell.confirm({ title: `Approve sd:${item}${r && r.title ? ` · ${r.title}` : ''} in ${l.repo}?`,
      body: `The entry is queued again at head ${r ? r.head : head.slice(0, 12)}, and the runner may merge it to the default branch. A merge is not taken back.`,
      cli: `sd-ship -C ${shell.shq(l.path)} lane retry ${item} --expected-head ${head} --manual`, ok: 'Approve merge', keep: 'Leave it blocked' });
  }
  function sure(l, item) {
    const r = l.rows.find(x => x.state === 'next' && x.item === item);
    return shell.confirm({ title: `Cancel sd:${item}${r && r.title ? ` · ${r.title}` : ''} in ${l.repo}?`,
      body: 'The entry leaves the queue and the runner never ships it. To ship it later, enqueue it again from its worktree.',
      cli: `sd-ship -C ${shell.shq(l.path)} lane cancel ${item}`, ok: 'Cancel entry', keep: 'Keep it queued' });
  }
  // Release names what the pack's reclaim does at the step the row showed; the claim binds it to that step.
  function letGo(l, item, claim) {
    const r = l.rows.find(x => x.state === 'merging' && x.item === item && x.claim === claim) || {};
    const host = r.host || 'a host not recorded', ago = r.claim_age == null ? 'at a time not recorded' : `${dur(r.claim_age)} ago`;
    const outcome = r.step === 'prepare'
      ? 'The entry goes back to pending at its place and runs again; its third reclaim fails it instead.'
      : 'The entry fails with the release as its reason. A merge it already started may still land, so read its pull request before you enqueue it again.';
    return shell.confirm({ title: `Release sd:${item}${r.title ? ` · ${r.title}` : ''} from ${host}?`,
      body: `${host} claimed it ${ago}, at ${r.step || 'a step not recorded'}. ${outcome} The holder's next queue write is refused. If the entry moved on since this read, nothing is released. sd-ship refuses the release when the holder runs alive on this machine.`,
      cli: `sd-ship -C ${shell.shq(l.path)} lane cancel ${item} --expected-claim ${shell.shq(claim)}`, secret: true, ok: 'Release entry', keep: 'Keep it running' });
  }
  // Retry asks first only when no commit moved the head since the failure (pack sd:8584); it then names what the lane said.
  function anyway(l, item, head) {
    const r = l.rows.find(x => x.state === 'blocked' && x.item === item);
    if (!r || (r.unchanged !== true && !repeated(r))) return Promise.resolve(true);
    return shell.confirm({ title: `Retry sd:${item}${r.title ? ` · ${r.title}` : ''} in ${l.repo}?`, body: repeated(r) ? warning(r) : repeats(r), danger: false,
      cli: `sd-ship -C ${shell.shq(l.path)} lane retry ${item} --expected-head ${head}`, ok: 'Retry anyway', keep: 'Leave it blocked' });
  }
  // sd:9966: Reject and enqueue asks for the reason that rebuts every review blocker; '' when kept.
  async function rebuttal(l, item, head) {
    const r = l.rows.find(x => x.state === 'blocked' && x.item === item) || {};
    const { yes, values } = await shell.ask({ title: `Reject the review blockers of sd:${item}${r.title ? ` · ${r.title}` : ''} in ${l.repo}?`,
      ok: 'Reject and enqueue', keep: 'Leave it blocked', danger: false,
      // Every finding the review key covers, whole: the refusal's own text names only the first few (sd:9966).
      body: `${(r.review_findings || []).length} blocking finding${(r.review_findings || []).length === 1 ? '' : 's'} of the lane's review, each whole: ${(r.review_findings || []).map((f, n) => `(${n + 1}) ${f}`).join(' ')} Each is recorded as rebutted with this reason through sd-ship adjudicate; then the entry is queued again at head ${head.slice(0, 12)}: prepare reuses that review and the rebuttal clears it.`,
      // sd:10246: both steps; `lane retry` alone skips the rebuttal and the same review blocks again.
      cli: `sd-ship -C ${shell.shq(r.worktree || '')} adjudicate --item ${item} --expected-head ${r.reviewed_head || head} --json --dispositions-file <the template, each finding rebutted with the reason> && sd-ship -C ${shell.shq(l.path)} lane retry ${item} --expected-head ${head}`,
      fields: [{ name: 'reason', label: 'Reason a reader can check', required: true, multiline: true, value: '' }] });
    return yes ? String(values && values.reason || '').trim() : '';
  }
  // Fix (pack sd:8584): Send to builder on the build run that enqueued the entry, its finding the lane's, edited first.
  async function mend(l, item) {
    const r = l.rows.find(x => x.state === 'blocked' && x.item === item), key = r && `${l.path}:${item}:${r.head}`;
    if (!r) { qSaid = { ok: false, text: `${l.repo}: sd:${item} is not blocked in this read; nothing sent. Read again.` }; return queueView(); }
    if (!r.fix || !r.fix.allowed) {
      QMEND.set(key, { ok: false, text: `not sent: ${(r.fix && r.fix.reason) || 'no build run enqueued this entry'}` });
      return queueView();
    }
    const { yes, values } = await shell.ask({ title: `Fix sd:${item}${r.title ? ` · ${r.title}` : ''} in ${l.repo}?`, ok: 'Send to builder', keep: 'Cancel', danger: false,
      body: `The finding goes on the item as a note, and build run ${r.fix.run}'s bundle queues again. Its next builder resumes ${r.worktree || 'the same worktree'} on ${r.branch}, fixes the finding first and enqueues the new head.`,
      fields: [{ name: 'finding', label: 'Finding', required: true, multiline: true, value: finding(r) }] });
    const text = (values && values.finding || '').trim();
    if (!yes || !text) return;
    QV.busy = true; QMEND.set(key, { busy: true, text: 'sending to its builder…' }); queueView();
    try {
      await shell.post('/api/queue/builds/retry', { build: r.fix.build, revision: r.fix.revision, finding: text, run: r.fix.run });
      qSaid = { ok: true, text: `${l.repo}: sd:${item} sent to its builder with the lane's finding; its build queues again.` };
      QMEND.set(key, { ok: true, text: `sent to builder; build #${r.fix.build} queued` });
    } catch (err) {
      const refused = err.status >= 400 && err.status < 500;
      qSaid = { ok: false, text: refused ? `${l.repo}: sd:${item} not sent to its builder: ${err.message}`
        : `${l.repo}: not known whether sd:${item} was sent to its builder: ${err.message} Read the view before you act again.` };
      QMEND.set(key, { ok: false, text: refused ? `not sent: ${err.message}` : `not known whether sent: ${err.message} Read again before you act again.` });
    }
    QV.busy = false;
    await loadQueue();
  }
  async function laneAct(b) {
    const l = QV.lanes && QV.lanes.lanes.find(x => x.path === b.dataset.repo);
    if (QV.busy) return;
    if (!l) { qSaid = { ok: false, text: `sd:${b.dataset.item}: its lane is not in this read; nothing done. Read again.` }; return queueView(); }
    const item = Number(b.dataset.item), action = b.dataset.act, head = b.dataset.head || '', claim = b.dataset.claim || '';
    if (action === 'fix') return mend(l, item);
    let reason = '';
    if (action === 'reject' && !(reason = await rebuttal(l, item, head))) return;
    if (action === 'retry' && !(await anyway(l, item, head))) return;
    if (action === 'cancel' && !(await sure(l, item))) return;
    if (action === 'reclaim' && !(await letGo(l, item, claim))) return;
    if (action === 'approve' && !(await grant(l, item, head))) return;
    QV.busy = true; queueView();
    let failed = null;
    try {
      const body = { repo: l.path, item, action, revision: l.revision };
      if (action === 'retry' || action === 'approve' || action === 'reject') body.head = head;
      // The review the row showed: the server refuses one that changed since this read (sd:9966).
      if (action === 'reject') { body.reason = reason; body.review = (l.rows.find(x => x.state === 'blocked' && x.item === item) || {}).review || ''; }
      if (action === 'reclaim') body.claim = claim;
      const out = await shell.post('/api/queue/move', body);
      const order = out.pending ? ` Order now: ${out.pending.map(n => `sd:${n}`).join(', ')}.` : '';
      qSaid = { ok: true, text: `${l.repo}: sd:${item} ${DONE[action]}.${order} ${out.edits || ''}` };
    } catch (err) {
      failed = err; qSaid = null;
    }
    QV.busy = false;
    await loadQueue();
    // A failed write is said after the read again, and claims that read only when it listed this repo's lane.
    if (failed) {
      qSaid = { ok: false, text: notDone(l.repo, item, action, failed, !!(QV.lanes && QV.lanes.lanes.some(x => x.path === l.path))).text };
      queueView();
    }
  }
  async function buildAct(b) {
    if (QV.busy || !QV.built || QV.built.error) return;
    const r = QV.built.runs.find(x => x.run === b.dataset.run);
    if (!r) return;
    const what = r.items.map(m => `sd:${m.item}`).join(', ');
    if (!(await shell.confirm({ title: `Cancel build run ${r.run} (${what})?`,
      body: `The supervisor stops the ${r.step} step at its next beat, keeps the worktree, ends the bundle cancelled, and parks ${r.items.length > 1 ? 'its items' : 'the item'} at ready, so auto-pickup leaves ${r.items.length > 1 ? 'them' : 'it'} until Unpark on Tasks; if the reap cannot confirm the process stopped, it ends blocked instead: check the process, then Retry once the lease is released. Nothing is enqueued.`,
      cli: `sd builds cancel ${r.cancel.build} --if-revision ${r.cancel.revision}`, ok: 'Cancel build', keep: 'Keep it running' }))) return;
    QV.busy = true; queueView();
    try {
      await shell.post(`/api/builds/${r.cancel.build}/cancel`, { revision: r.cancel.revision });
      qSaid = { ok: true, text: `Run ${r.run} (${what}): cancel requested; it stops at its next beat.` };
    } catch (err) {
      qSaid = { ok: false, text: err.status >= 400 && err.status < 500 ? `Run ${r.run} not cancelled: ${err.message}`
        : `Not known whether run ${r.run} was cancelled: ${err.message} Read the view before you act again.` };
    }
    QV.busy = false;
    await loadQueue();
  }

  async function asgAct(b) {
    const a = (((QV.runner || {}).blocked) || []).find(x => String(x.id) === b.dataset.id);
    if (QV.busy || !a) return;
    const act = b.dataset.asg, what = `sd:${a.item}`;
    // sd:11049: a blocked lead's cancel ends its blocked members too; a member's own cancel takes it out of its bundle.
    const also = a.cancel.members || [];
    if (act === 'cancel' && !(await shell.confirm({ title: `Cancel build ${a.id} (${what})?`,
      body: 'The blocked build ends cancelled, and nothing builds it. The item keeps its status; Build on Tasks queues it again.'
        + (also.length ? ` It also cancels its ${also.length} blocked member${also.length === 1 ? '' : 's'}: ${also.map(i => `sd:${i}`).join(', ')}.` : '')
        + (a.lead !== a.id ? ` It leaves bundle ${a.lead}: that bundle's branch can no longer deliver it. Cancel build ${a.lead} instead to release the whole bundle.` : ''),
      cli: `sd builds cancel ${a.id} --if-revision ${a.cancel.revision}`, ok: 'Cancel build', keep: 'Keep it' }))) return;
    let finding = '';
    if (act === 'send') {
      const { yes, values } = await shell.ask({ title: `Send to builder: build ${a.id} (${what})?`, ok: 'Send', keep: 'Cancel', danger: false,
        body: `The finding goes on each blocked item of its bundle as a note, and the bundle queues again. Its next builder resumes ${a.worktree || 'the same worktree'} on its branch and fixes the finding first.`,
        fields: [{ name: 'finding', label: 'Finding', required: true, multiline: true, placeholder: 'What the builder should fix', value: a.prefill || '' }] });
      finding = (values && values.finding || '').trim();
      if (!yes || !finding) return;
    }
    const done = act === 'cancel' ? 'cancelled' : act === 'send' ? 'sent to the builder' : 'retried';
    QV.busy = true; queueView();
    try {
      if (act === 'cancel') await shell.post(`/api/builds/${a.id}/cancel`, { revision: a.cancel.revision });
      else await shell.post('/api/queue/builds/retry', { build: a.retry.build, revision: a.retry.revision, ...(finding ? { finding } : {}) });
      qSaid = { ok: true, text: act === 'cancel' ? `Build ${a.id} (${what}) cancelled.`
        : act === 'send' ? `${what}'s bundle sent to the builder with your finding.` : `${what}'s bundle queued again for build.` };
    } catch (err) {
      qSaid = { ok: false, text: err.status >= 400 && err.status < 500 ? `Build ${a.id} not ${done}: ${err.message}`
        : `Not known whether build ${a.id} was ${done}: ${err.message} Read the view before you act again.` };
    }
    QV.busy = false;
    await loadQueue();
  }

  // The Timeline (sd:5921, pack sd:7681): one chart on one time axis. First Today's four lanes, the document's `track`
  // (7 days of marks); then one lane per Activity kind, /api/activity?range=7d, read when the view first shows and on each
  // Read again after. The 1h / today / 24h / 7d tiles pick the window the chart and its table draw; ?range= keeps all but 24h.
  // Each mark links to its row, the same marks are a table in a details, and the key's four counts link to Tasks. A track
  // that was not read says so; a window with no mark says that in one line, never an empty axis. Landed links the items
  // done less than a day ago (sd:5934): Tasks' In status bucket 0, as a task has no merged or delivered status.
  const LANES = [['landed', 'Landed', 18], ['jobs', 'Jobs', 40], ...(BRIEFS ? [['briefs', 'Briefs', 58]] : []), ['live', 'Live', 74]];
  // The Activity kinds and their lanes, moved from Activity's Cadence view (sd:5064). A kind is unknown when every source
  // behind it failed to read: its lane is hatched with the reason, as unknown is not zero.
  const CORE_KINDS = !ACTIVITY ? [] : [{ id: 'merge', name: 'Merges', src: ['merge'] }, { id: 'run', name: 'Runs', src: ['run', 'job'] },
    { id: 'review', name: 'Reviews', src: ['review'] }, { id: 'command', name: 'Commands', src: ['command'] }];
  const KIND_Y = 92, KIND_STEP = 18;
  const SPAN = { '1h': 36e5, today: null, '24h': 864e5, '7d': 7 * 864e5 }, SPAN_SAID = { '1h': 'Last hour', today: 'Today', '24h': 'Last 24 hours', '7d': 'Last 7 days' };
  const asked = new URLSearchParams(location.search).get('range');
  let span = Object.hasOwn(SPAN, asked) ? asked : '24h';
  // sd:16450: the display zone's midnight before `t1`. On a day of 23 or 25 hours the clock's minutes miss it by one hour,
  // so the clock there says how far off it is.
  function midnight(t1) {
    const f = zoneFormat({ hour: 'numeric', minute: 'numeric', hourCycle: 'h23', numberingSystem: 'latn' });
    const min = t => { const p = Object.fromEntries(f.formatToParts(t).map(q => [q.type, q.value])); return +p.hour % 24 * 60 + +p.minute; };
    const t = Math.floor(t1 / 6e4) * 6e4 - min(t1) * 6e4, off = min(t);
    return t - (off > 720 ? off - 1440 : off) * 6e4;
  }
  const AV = { seen: false, doc: null, error: '', n: 0 };
  // sd:16126: Activity's document names one more kind per plugin page that has events; each is a lane under the core's.
  const allKinds = () => [...CORE_KINDS, ...((AV.doc || {}).pages || []).map(p => ({ id: p.id, name: p.name, src: [p.id], left: p.left_out }))];
  const kindWhy = k => AV.error || (AV.doc ? (k.src.every(s => AV.doc.sources[s]) ? k.src.map(s => AV.doc.sources[s]).join('; ') : '') : '');
  // Of overlapping reads only the newest draws; a failed one leaves no event from the last read.
  function loadActivity() {
    const n = ++AV.n; AV.seen = true;
    if (!ACTIVITY) return Promise.resolve();
    return shell.getJSON('/api/activity?range=7d').then(doc => { if (n === AV.n) { AV.doc = doc; AV.error = ''; } },
      err => { if (n === AV.n) { AV.doc = null; AV.error = err.message || 'the read failed'; } }).then(() => { if (n === AV.n && DOC) dayTrack(); });
  }
  // A chart's legend (sd:16283): a swatch in the mark's own class for each style the chart draws now, and no other.
  const markKey = (id, cls, list) => { $(id).hidden = !list.length;
    put($(id), html`${list.map(([shape, what]) => html`<li><svg class="${cls}" width="14" height="14" aria-hidden="true">${shape}</svg>${what}</li>`)}`); };
  const markHref = (lane, m) => lane === 'landed' || lane === 'live' ? shell.itemHref(m.item) : `?row=${encodeURIComponent(m.id)}`;
  // Activity reads 24 hours unless asked, so a 7d link carries the range, or an older event opens with no row; a 1h link
  // carries its range too, so Activity opens on the same hour (sd:11383). Activity has no Today; its 24 hours hold it.
  const eventHref = e => `/activity?kind=${encodeURIComponent(e.k)}&row=${encodeURIComponent(e.id)}${span === '24h' || span === 'today' ? '' : `&range=${span}`}`;
  const drawRange = () => put($('track-range'), shell.list.range('range', Object.keys(SPAN), span));
  function trackHead() {
    $('track-h').textContent = span === 'today' ? 'Today' : `The ${SPAN_SAID[span].toLowerCase()}`;
  }
  function dayTrack() {
    trackHead();
    const T = DOC.track || { error: 'the document carried no track' };
    if (T.error) {
      put($('track-plot'), html`<p class="why">The day track was not read: ${T.error}. Read again tries again.</p>`);
      put($('flowkey'), html``); put($('track-rows'), html``); markKey('track-marks', '', []); $('track-table').hidden = true; return;
    }
    const KINDS = allKinds(), TRACK_H = KIND_Y + KIND_STEP * KINDS.length + 12;
    const t1 = Date.parse(T.until), day0 = midnight(t1), t0 = span === 'today' ? day0 : t1 - SPAN[span], X0 = 84, W = 900;
    const x = at => (X0 + (W - X0 - 8) * (Math.max(Date.parse(at), t0) - t0) / (t1 - t0 || 1)).toFixed(1);
    const inside = at => Date.parse(at) >= t0 && Date.parse(at) <= t1;
    // A live session spans from its start or the window's, whichever is later, so Live keeps every session running now.
    const marks = LANES.flatMap(([k, label]) => T[k].filter(m => k === 'live' || inside(m.at)).map(m => ({ ...m, lane: k, label })));
    const of = k => marks.filter(m => m.lane === k).length;
    // Only the kinds with a lane here: Activity lists notifications too, and one broke the table below (sd:15785).
    const events = AV.doc ? AV.doc.events.filter(e => inside(e.at) && KINDS.some(k => k.id === e.k)) : [];
    const evs = k => events.filter(e => e.k === k.id);
    // A failed Activity read draws its hatched lanes even in a window with no mark: unknown is not zero.
    const unknown = KINDS.some(k => kindWhy(k));
    const said = `${SPAN_SAID[span]}: ${of('landed')} landed, ${plural(of('jobs'), 'job')} failed, ${BRIEFS ? `${plural(of('briefs'), 'brief')} filed, ` : ''}${plural(of('live'), 'session')} live`
      + (AV.doc || AV.error ? `; ${KINDS.map(k => kindWhy(k) ? `${k.name.toLowerCase()} not read` : `${evs(k).length} ${k.name.toLowerCase()}`).join(', ')}` : '');
    const ticks = [];
    // A tick is a whole hour in the display zone (sd:11509): each midnight for 7d, every third hour for 24h and today, and
    // every ten minutes for 1h. The scan steps a quarter hour (five minutes for 1h), so a zone off UTC by :30 or :45
    // and a DST day of 23 or 25 hours keep their ticks.
    const HOUR = zoneFormat({ hour: 'numeric', minute: 'numeric', hourCycle: 'h23' }), DAY = zoneFormat({ weekday: 'short', day: 'numeric' });
    const step = span === '1h' ? 3e5 : 9e5;
    for (let t = Math.ceil(t0 / step) * step; t <= t1; t += step) {
      const p = Object.fromEntries(HOUR.formatToParts(t).map(q => [q.type, q.value])), h = +p.hour % 24, mi = +p.minute;
      if (span === '1h' ? mi % 10 !== 0 : (mi !== 0 || (span === '7d' ? h !== 0 : h % 3 !== 0))) continue;
      const label = span === '7d' ? DAY.format(t) : `${String(h).padStart(2, '0')}:${String(span === '1h' ? mi : 0).padStart(2, '0')}`;
      if ((ticks.at(-1) || [])[1] !== label) ticks.push([t, label]);  // an hour DST repeats ticks once
    }
    const mark = m => { const at = x(m.at), tip = html`<title>${tipAt(m.at)} · ${m.what}</title>`;
      return html`<a href="${markHref(m.lane, m)}" data-id="${markId(m)}">${m.lane === 'landed' ? html`<line class="land" x1="${at}" y1="10" x2="${at}" y2="26">${tip}</line>`
        : m.lane === 'jobs' ? html`<rect class="fail" x="${(at - 4).toFixed(1)}" y="36" width="8" height="8">${tip}</rect>`
        // sd:6232: a solid dot, a shape no other lane uses, inside a clear 24-unit square that takes the press.
        : m.lane === 'briefs' ? html`<rect class="hit" x="${(at - 12).toFixed(1)}" y="46" width="24" height="24">${tip}</rect><circle class="brief" cx="${at}" cy="58" r="4.5"/>`
        : html`<rect class="sess" x="${at}" y="72" width="${Math.max(2, W - 8 - at).toFixed(1)}" height="3">${tip}</rect>`}</a>`; };
    // An Activity lane: a tick per event at its time, its state its colour; ok first, so the loudest ticks sit on top.
    // A tick links to its event on Activity.
    const ORDER = { ok: 0, queued: 0, unknown: 0, caution: 1, warning: 2 };
    const kindLane = (k, i) => {
      const y = KIND_Y + i * KIND_STEP, why = kindWhy(k);
      // A page's name may be longer than the 84 units left of the plot, so the lane cuts it and its title holds the whole.
      const label = html`<text class="lane-l" x="0" y="${y + 4}">${k.name.length > 12 ? `${k.name.slice(0, 11).trimEnd()}…` : k.name}${k.name.length > 12 || k.left ? html`<title>${k.name}${k.left ? `. ${k.left}` : ''}</title>` : ''}</text>`;
      if (!AV.doc && !AV.error) return html`${label}<text class="lane-note" x="${X0}" y="${y + 4}">reading…</text>`;
      if (why) return html`${label}<rect class="unread" x="${X0}" y="${y - 7}" width="${W - 8 - X0}" height="14"/><text class="lane-note" x="${X0 + 4}" y="${y + 4}">▨ unknown · ${k.name.toLowerCase()} not read: ${why}</text>`;
      return html`${label}${evs(k).sort((a, b) => ORDER[a.s] - ORDER[b.s]).map(e => html`<a href="${eventHref(e)}"><rect class="tick ${e.s}" x="${(+x(e.at) - 1.5).toFixed(1)}" y="${y - 6}" width="3" height="12"><title>${tipAt(e.at)} · ${e.what}</title></rect></a>`)}`;
    };
    put($('track-plot'), marks.length || events.length || unknown ? html`<svg viewBox="0 0 ${W} ${TRACK_H + 14}" role="img" aria-label="${said}">
      <defs><pattern id="track-hatch" width="7" height="7" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><line class="hatch" x1="0" y1="0" x2="0" y2="7"/></pattern></defs>
      ${ticks.map(([t, label]) => { const gx = x(new Date(t).toISOString()); return html`<line class="grid" x1="${gx}" y1="6" x2="${gx}" y2="${TRACK_H - 4}"/><text class="axis" x="${gx}" y="${TRACK_H + 10}" text-anchor="middle">${label}</text>`; })}
      ${LANES.map(([, label, y]) => html`<text class="lane-l" x="0" y="${y + 4}">${label}</text>`)}
      ${marks.map(mark)}${KINDS.map(kindLane)}<line class="now" x1="${x(T.until)}" y1="4" x2="${x(T.until)}" y2="${TRACK_H - 2}"/></svg>`
      : html`<p class="why">Nothing landed, failed, was filed or ran ${span === 'today' ? 'today' : `in the ${SPAN_SAID[span].toLowerCase()}`}.</p>`);
    const ticked = AV.doc ? events.filter(e => !kindWhy(KINDS.find(k => k.id === e.k))) : [], state = e => e.s === 'caution' || e.s === 'warning' ? e.s : '';
    markKey('track-marks', '', [[of('landed'), html`<line class="land" x1="7" y1="1" x2="7" y2="13"/>`, 'Landed'], [of('jobs'), html`<rect class="fail" x="3" y="3" width="8" height="8"/>`, 'Failed job'],
      [of('briefs'), html`<circle class="brief" cx="7" cy="7" r="4.5"/>`, 'Brief filed'], [of('live'), html`<rect class="sess" x="0" y="5.5" width="14" height="3"/>`, 'Live session'],
      ...[['', 'Event'], ['caution', 'Event with a caution'], ['warning', 'Failed event']].map(([s, what]) => [ticked.some(e => state(e) === s), html`<rect class="tick ${s}" x="5.5" y="1" width="3" height="12"/>`, what])]
      .filter(([on]) => on).map(([, shape, what]) => [shape, what]));
    const K2 = T.key;
    put($('flowkey'), html`<li><a href="/tasks?view=list&amp;status=done&amp;age=0&amp;realm=all">Landed 24h</a></li><li><b>${K2.landed}</b></li>
      <li>${ACTIVITY ? html`<a href="/activity?area=all#view=timeline">Landed today</a>` : 'Landed today'}</li><li><b>${T.landed.filter(m => Date.parse(m.at) >= day0).length}</b></li>
      <li><a href="#view=queue">Landing</a></li><li><b>${K2.landing}</b></li>
      <li><a href="/tasks?view=list&amp;due=week&amp;realm=all">Due this week</a></li><li><b>${K2.due_week}</b></li>
      <li><a href="/tasks?view=list&amp;status=blocked&amp;realm=all">Blocked</a></li><li><b>${K2.blocked}</b></li>`);
    $('track-table').hidden = !marks.length && !events.length;
    const rows = [...marks.map(m => ({ at: m.at, tr: html`<tr data-id="${markId(m)}" aria-selected="${String(row() === markId(m))}"><td class="when"><time datetime="${m.at}">${clock(m.at)}</time></td><td>${m.label}</td><td class="what"><a href="${markHref(m.lane, m)}">${m.what}</a></td></tr>` })),
      ...events.map(e => ({ at: e.at, tr: html`<tr><td class="when"><time datetime="${e.at}">${clock(e.at)}</time></td><td>${KINDS.find(k => k.id === e.k).name}</td><td class="what"><a href="${eventHref(e)}">${e.what}</a></td></tr>` }))];
    put($('track-rows'), html`${rows.sort((a, b) => a.at < b.at ? 1 : -1).map(r => r.tr)}`);
  }

  // Since yesterday (sd:6002): the document's `digest`, merged per repo with the PRs folded under the lines, failed with
  // why and one fix each, and the questions waiting on Decide. A read that failed says so, never a quiet night.
  function digest() {
    const D = DOC.digest || { error: 'the document carried no digest' };
    if (D.error) return put($('digest'), html`<p class="why">The digest was not read: ${D.error}. Read again tries again.</p>`);
    // sd:6259: a job or lane read that failed leaves the failures unknown, so the card never reads as a quiet night.
    if (!D.merged.length && !D.failed.length && !D.questions && !D.unknown) return put($('digest'), html`<p class="why">Nothing merged, failed or waiting since yesterday.</p>`);
    const waits = `${plural(D.questions, 'question')} ${D.questions === 1 ? 'waits' : 'wait'}`;
    put($('digest'), html`<ul class="lines">${D.merged.map(m => html`<li><b>${m.repo}</b>: ${m.n} merged · ${m.titles.join(', ')}${m.n > m.titles.length ? ', …' : ''}</li>`)}
      ${D.more ? html`<li>and ${plural(D.more, 'more repo')}</li>` : ''}
      ${D.failed.map(f => html`<li class="g-warning"><b>${f.what}</b> · ${f.why} · ${f.fix}</li>`)}
      ${D.unknown ? html`<li class="g-warning">Failed jobs and blocked lane entries unknown: ${D.unknown}. Read again tries again.</li>` : ''}
      ${D.questions ? html`<li>${DECIDE ? html`<a href="/decide?area=all">${waits}</a>` : waits}</li>` : ''}</ul>
      ${D.prs.length ? html`<details><summary>${plural(D.prs.length, 'merged item')}</summary><ul class="prs">${D.prs.map(p => html`<li><a href="${shell.itemHref(p.item)}">#${p.item} ${p.title}</a> · ${p.repo}${p.pr ? ` · PR #${p.pr}` : ''}</li>`)}</ul></details>` : ''}`);
  }

  // The spend line (sd:6031): the document's `spend`, spent in the last 24 hours and in each of the last 7, as bars oldest
  // first. Visibility only: no cap. A read that failed says so, never $0.00.
  const usd = n => `$${Number(n).toFixed(2)}`;
  function spendLine() {
    const S = DOC.spend || { error: 'the document carried no spend' };
    if (S.error) return put($('spend'), html`Spend not read: ${S.error}. Read again tries again.`);
    const top = Math.max(...S.days, 0.01), H = 16;
    put($('spend'), html`<span class="lbl">Spend</span> 24h <b>${usd(S.day)}</b> · 7 days <b>${usd(S.week)}</b>
      <svg class="spark" viewBox="0 0 ${S.days.length * 6} ${H}" role="img" aria-label="${`Spent per day, oldest first: ${S.days.map(usd).join(', ')}`}">${S.days.map((d, i) => {
        const h = d > 0 ? Math.max(1, Math.round(H * d / top)) : 0;
        return html`<rect x="${i * 6}" y="${H - h}" width="4" height="${h}"><title>${usd(d)}</title></rect>`; })}</svg>
      ${!window.SHELL_PAGES || window.SHELL_PAGES.Metrics ? html`<a href="/metrics">Metrics</a>` : ''}`);
  }

  // The badge is the read's own (sd:3446, now_screen._attention): Needs you's broken rows, else its look rows.
  function attend() {
    shell.attention(DOC && DOC.attention || { state: 'unknown', n: 0, what: 'rows' });
  }
  function unselect() {
    const u = new URL(location.href); u.searchParams.delete('row'); history.replaceState(null, '', u);
    put($('details'), html`<p class="why">${!DOC ? 'Nothing is selected: Today could not be read.' : NEEDS.length ? 'No row matches the filter, so nothing is selected. Esc clears it.' : 'Nothing is selected: nothing needs you.'}</p>`);
  }
  const reconcile = () => shell.reconcile({ rows: $('rows').querySelectorAll('tr[data-id]'), current: row(),
    keep: id => OTHER.has(id) || QOTHER.has(id) || isItem(id), select: id => select(id, false), clear: unselect });
  function applyFilter() { needsTable(); reconcile(); }

  // ---------- The day dial (pack sd:15867) ----------
  // One 24-hour ring at the top of the Timeline view, midnight at the top, in the display zone. Bands, outside in:
  // meetings, job slots, builder runs. Meetings are the Calendar plugin's agenda, asked only when a plugin lists the
  // route /calendar, each time the Timeline view shows; with no such plugin the band is left out and the ring closes
  // up. Job slots are `jobs_day` and runs are `builders`, open, and `runs_day`, ended (sd:16445), all in /api/now, so the
  // dial adds no read to the page's own. An ended run is a past mark from its start to its end, though it waits in the lane.
  // A band that was not read is hatched and the key says why: never a free day. The hand is the time of the read, and
  // the dial moves on a read, never on a timer. The rows beside the ring are the controls: each is a link, and the row
  // under focus or the pointer marks its arc. launchd keeps one result per job, so only a job's newest slot behind the
  // hand shows it. The list holds every fact the marks hold: the next DIAL_ROWS rows, then two folds, later and earlier.
  // A mark's hover (the shell's data-tip) says what it is and, for a failed job, `why`, as the row beside it does on focus
  // (operator 2026-12-27, sd:16092). Jobs of one minute lie on one another, so each one's tip names them all.
  // A job that runs more often than `jobs_day` draws (now_screen.DAY_SLOTS) is counted in the key and left to Jobs.
  const AG = { doc: null, error: '', n: 0, busy: false }, DIAL = { sel: null, ring: null };
  const hasCalendar = () => (window.SHELL_PLUGINS || []).some(p => p && p.route === '/calendar');
  // Of overlapping reads only the newest draws; a failed one leaves no meeting from the last read.
  function loadAgenda() {
    if (!hasCalendar()) return null;
    const n = ++AG.n; AG.busy = true;
    return shell.getJSON('/api/calendar/agenda').then(doc => { if (n === AG.n) { AG.doc = doc; AG.error = ''; } },
      err => { if (n === AG.n) { AG.doc = null; AG.error = err.message || 'the read failed'; } }).then(() => { if (n === AG.n) { AG.busy = false; if (DOC) dayDial(); } });
  }
  const DIAL_HUB = 42, DIAL_EDGE = 24, DIAL_SLOT = 4, DIAL_MIN = 8, DIAL_ROWS = 8;  // px, px, minutes each side of a slot, a span's least minutes, rows before the fold
  const dialSaid = (what, why) => html`<span class="g-unknown" aria-hidden="true">${GLYPH.unknown}</span> <b>${what}:</b> ${String(why).replace(/[.\s]*$/, '.')}`;
  function dialMarks(now, dayAt, today) {
    const marks = [], on = ms => dayAt(ms).day === today, clamp = ms => { const p = dayAt(ms); return p.day < today ? 0 : p.day > today ? 1440 : p.min; };
    // A span's minutes on the day, or null when none of it is on the day.
    const span = (a, b) => { const from = clamp(a), to = clamp(b); if (to <= from && !on(a)) return null;
      const end = Math.min(1440, Math.max(to, from + DIAL_MIN)); return [Math.min(from, end - DIAL_MIN), end]; };
    const runId = (first, n) => `sd:${first}${n > 1 ? `+${n - 1}` : ''}`, ended = (DOC.runs_day || {}).rows || [], gone = new Set(ended.map(r => r.run));
    ended.forEach(r => {
      const u = +new Date(r.ended), arc = span(+new Date(r.started), u), id = r.items.length ? runId(r.items[0], r.items.length) : `build ${r.build}`; if (!arc) return;
      marks.push({ band: 'run', arc, cls: `d-run ${r.kind}`, at: u, past: true, g: { landed: 'ok', failed: 'warning', blocked: 'caution' }[r.kind] || '', title: `${id}, ${clockAt(r.started)} to ${clockAt(r.ended)}, ${r.kind}`,
        what: `${id} ${r.kind}, started ${clockAt(r.started)}, ${r.repo}`, label: r.teammate ? 'teammate' : 'builder', href: r.items.length ? shell.itemHref(r.items[0]) : '' });
    });
    ((DOC.builders || {}).rows || []).filter(b => !gone.has(b.run)).forEach(b => {
      const start = +new Date(b.started), eta = b.eta ? +new Date(b.eta) : null, over = eta != null && now >= eta, arc = span(start, eta == null ? now : eta);
      const item = b.items[0], id = item ? runId(item.item, b.items.length) : `run ${b.run}`, late = b.teammate ? 'over budget' : 'past its usual time';
      marks.push({ band: 'run', arc, late: over ? span(eta, now) : null, cls: 'd-run', at: eta == null ? start : eta, past: false, g: over ? 'caution' : 'queued',
        title: `${id}, started ${clockAt(b.started)}, ${eta == null ? `no due time: ${b.eta_why}` : `due ${clockAt(b.eta)}`}`, lateTitle: over ? `${id}, ${mins(now - eta)} ${late}` : '',
        what: `${id} ${eta == null ? 'running, no due time' : over ? late : 'due'}, ${b.repo}`, next: `${id} is due`, label: b.teammate ? 'teammate' : 'builder', href: item ? shell.itemHref(item.item) : '' });
    });
    ((DOC.jobs_day || {}).rows || []).forEach(j => {
      const slots = j.slots.map(s => +new Date(s)).filter(on), last = slots.filter(t => t <= now).pop(), failed = j.state === 'failed', ok = j.state === 'idle' && j.last_exit === 0;
      const result = failed ? `failed with ${j.last_signal != null ? `signal ${j.last_signal}` : j.last_exit != null ? `exit ${j.last_exit}` : 'no exit code'}` : ok ? 'last run ok'
        : { running: 'running now', idle: 'no result recorded', interrupted: 'last run interrupted', unloaded: 'not loaded' }[j.state] || 'state not known';
      slots.forEach(t => { const m = dayAt(t).min, said = t > now ? 'not run yet' : t === last ? result : '';
        const more = t > now ? '' : t !== last ? 'Result not kept: launchd holds only the last one' : j.why ? `Why: ${j.why}` : '';
        marks.push({ band: 'job', arc: [Math.max(0, m - DIAL_SLOT), Math.min(1440, m + DIAL_SLOT)], cls: t === last && failed ? 'd-job failed' : 'd-job', at: t, past: t <= now,
          g: t > now || (t === last && j.state === 'running') ? 'queued' : t !== last ? '' : failed ? 'warning' : ok ? 'ok' : 'caution',
          more, title: `${j.name}, ${clockAt(t)}${said ? `, ${said}` : ''}`, what: `${j.name}${said && t <= now ? `, ${said}` : ''}`, next: `${j.name} runs`, label: 'job', href: SRC.jobs[2] }); });
    });
    ((hasCalendar() && AG.doc || {}).rows || []).forEach(e => {
      const answer = { declined: 'declined', tentative: 'maybe', needsAction: 'not answered' }[e.response] || '', no = e.response === 'declined';
      const row = { band: 'meet', cls: no ? 'd-meet no' : answer ? 'd-meet tent' : 'd-meet', declined: no, label: `meeting${answer ? `, ${answer}` : ''}`, href: '/calendar', next: `${e.title} starts` };
      // An all-day event has no arc: it is a row in the list.
      if (e.all_day) { if (e.start <= today && (today < e.end || e.start === today)) marks.push({ ...row, arc: null, allDay: true, at: -Infinity, past: false, g: 'queued', what: e.title }); return; }
      const s = +new Date(e.start), u = +new Date(e.end), arc = Number.isNaN(s) || Number.isNaN(u) ? null : span(s, u); if (!arc) return;
      marks.push({ ...row, arc, at: s, past: u <= now, g: u <= now ? '' : 'queued', title: `${e.title}, ${clockAt(e.start)} to ${clockAt(e.end)}${answer ? `, ${answer}` : ''}`, what: `${e.title}, ${Math.round((u - s) / 60000)} min` });
    });
    return marks.sort((a, b) => a.at - b.at).map((m, k) => ({ ...m, k: String(k) }));
  }
  const dialTip = m => m.more ? `${m.title}\n${m.more}` : m.title;
  function dayDial(why) {
    if (!DOC) { DIAL.ring = null; put($('dial-ring'), html``); markKey('dial-marks', 'dial', []); $('dial-sum').textContent = '';
      return put($('dial-side'), html`<p class="dial-unknown"><span class="said">${dialSaid('The day was not read', why)}</span></p>`); }
    const now = +new Date(DOC.now), z = DOC.zone && DOC.zone.name || undefined, parts = { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' };
    let fmt; try { fmt = new Intl.DateTimeFormat('en-CA', { ...parts, timeZone: z }); } catch (e) { fmt = new Intl.DateTimeFormat('en-CA', parts); }
    const dayAt = ms => { const p = {}; fmt.formatToParts(new Date(ms)).forEach(x => { p[x.type] = x.value; }); return { day: `${p.year}-${p.month}-${p.day}`, min: (+p.hour % 24) * 60 + +p.minute }; };
    const here = dayAt(now), marks = dialMarks(now, dayAt, here.day), cal = hasCalendar(), ag = AG.doc;
    DIAL.sel = null;  // a read numbers the marks again
    // Why each band is not read, '' when it was. Meetings wait for the agenda: a band that waits is not a free day.
    const unread = { run: (DOC.builders || {}).error || (DOC.runs_day || { error: 'the document carried no finished run' }).error || '', job: (DOC.jobs_day || { error: 'the document carried no job slots' }).error || '',
      meet: !cal ? '' : AG.error || (!ag ? 'the calendar is being read' : ag.state !== 'read' || (ag.unread || []).length ? ag.reason || `the calendar answered ${ag.state || 'no state'}` : '') };
    const bands = ['run', 'job', ...(cal ? ['meet'] : [])], count = b => marks.filter(m => m.band === b).length;
    const tally = [...(cal ? [unread.meet ? 'meetings not read' : plural(count('meet'), 'meeting')] : []), unread.job ? 'job slots not read' : plural(count('job'), 'job slot'), unread.run ? 'builder runs not read' : plural(count('run'), 'builder run')];
    put($('dial-sum'), html`${zoned(DOC.now, { weekday: 'short', day: 'numeric', month: 'short' })}, read at <time datetime="${DOC.now}">${clockAt(DOC.now)}</time>: ${tally.join(', ')}`);
    DIAL.ring = () => {
      const B = typeof matchMedia === 'function' && matchMedia('(pointer: coarse)').matches ? 32 : 28, R = DIAL_HUB + bands.length * (B + 2), c = R + DIAL_EDGE;
      const pt = (r, m) => { const a = m / 1440 * 2 * Math.PI; return `${(c + r * Math.sin(a)).toFixed(1)} ${(c - r * Math.cos(a)).toFixed(1)}`; };
      const inner = b => DIAL_HUB + bands.indexOf(b) * (B + 2);
      const arc = (b, [from, to], inset = 0) => { const rin = inner(b) + inset, rout = inner(b) + B - inset, big = to - from > 720 ? 1 : 0;
        return `M${pt(rout, from)}A${rout} ${rout} 0 ${big} 1 ${pt(rout, to)}L${pt(rin, to)}A${rin} ${rin} 0 ${big} 0 ${pt(rin, from)}Z`; };
      const zone = (fmtZone => { try { return fmtZone.formatToParts(new Date(now)).find(p => p.type === 'timeZoneName').value; } catch (e) { return ''; } })(zoneFormat({ timeZoneName: 'short' }));
      const picked = marks.find(m => m.k === DIAL.sel && (m.arc || m.late));
      put($('dial-ring'), html`<svg class="dial" width="${2 * c}" height="${2 * c}" viewBox="0 0 ${2 * c} ${2 * c}" role="img" aria-label="The day as a 24-hour ring, midnight at the top. The list beside it holds the same facts.">
        <defs><pattern id="dial-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><line class="d-hatch" x1="0" y1="0" x2="0" y2="6"/></pattern>
          <pattern id="dial-hatch-c" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><line class="d-hatch-c" x1="0" y1="0" x2="0" y2="6"/></pattern></defs>
        ${bands.map((b, i) => html`<circle class="d-rim" cx="${c}" cy="${c}" r="${inner(b) - (i ? 1 : 0)}"/><circle class="d-band" data-band="${b}" cx="${c}" cy="${c}" r="${inner(b) + B / 2}" stroke-width="${B}"/>${unread[b] ? html`<circle class="d-unread" data-band="${b}" cx="${c}" cy="${c}" r="${inner(b) + B / 2}" stroke-width="${B}"><title>${{ run: 'Builder runs', job: 'Job slots', meet: 'Meetings' }[b]} not read: ${unread[b]}</title></circle>` : ''}`)}
        <circle class="d-rim" cx="${c}" cy="${c}" r="${R}"/>${here.min ? html`<path class="d-gone" d="M${pt(R, 0)}A${R} ${R} 0 ${here.min > 720 ? 1 : 0} 1 ${pt(R, here.min)}"><title>The part of the day that has passed</title></path>` : ''}
        ${Array.from({ length: 24 }, (_, h) => html`<path class="d-tick" d="M${pt(R, h * 60)}L${pt(R + (h % 6 ? 3 : 6), h * 60)}"/>`)}
        <text x="${c}" y="${c - R - 9}" text-anchor="middle">00</text><text x="${c + R + 9}" y="${c + 4}" text-anchor="start">06</text><text x="${c}" y="${c + R + 19}" text-anchor="middle">12</text><text x="${c - R - 9}" y="${c + 4}" text-anchor="end">18</text>
        ${[...marks.filter(m => m.past), ...marks.filter(m => !m.past)].map(m => html`${m.arc ? html`<path class="${m.cls}" data-k="${m.k}" d="${arc(m.band, m.arc)}" data-tip="${m.band === 'job' ? marks.filter(x => x.band === 'job' && x.at === m.at).map(dialTip).join('\n') : m.title}"/>` : ''}${m.late ? html`<path class="d-late" data-k="${m.k}" d="${arc(m.band, m.late)}" data-tip="${m.lateTitle}"/>` : ''}`)}
        ${picked ? html`<path class="d-sel" data-k="${picked.k}" d="${arc(picked.band, [(picked.arc || picked.late)[0], (picked.late || picked.arc)[1]], 1)}"/>` : ''}
        <path class="d-hand" d="M${pt(DIAL_HUB - 2, here.min)}L${pt(R + 6, here.min)}"/><circle class="d-hub" cx="${c}" cy="${c}" r="${DIAL_HUB - 2}"/>
        <text class="d-clock" x="${c}" y="${c + 3}" text-anchor="middle">${clockAt(DOC.now)}</text><text x="${c}" y="${c + 19}" text-anchor="middle">read${zone ? `, ${zone}` : ''}</text></svg>`);
    };
    DIAL.ring();
    // Each ring is named with its colour, outside in, marks or none; then its other styles, when drawn (sd:16306).
    // `d-late` is a second arc on an overdue run, so it is asked of the mark's `late`, not of its class.
    const styles = new Set(marks.flatMap(m => [m.arc && m.cls, m.late && 'd-late']));
    const NAMED = { meet: ['Meetings', ['d-meet tent', 'Meeting, maybe or not answered'], ['d-meet no', 'Declined meeting']], job: ['Jobs', ['d-job failed', 'Failed job']], run: ['Builders', ['d-run landed', 'Landed build'], ['d-run ended', 'Build ended, not landed'],
      ['d-run failed', 'Failed build'], ['d-run blocked', 'Blocked build'], ['d-run cancelled', 'Cancelled build'], ['d-late', 'Builder past due']] };
    markKey('dial-marks', 'dial', [...[...bands].reverse().flatMap(b => { const [name, ...more] = NAMED[b];
      return [[`d-${b}`, name], ...more.filter(([cls]) => styles.has(cls))]; })
      .map(([cls, what]) => [html`<rect class="${cls}" x="2" y="2" width="10" height="10"/>`, what]), ...(here.min ? [[html`<path class="d-gone" d="M0 7H14"/>`, 'Day so far']] : [])]);
    const row = m => { const cells = html`<time>${m.allDay ? 'all day' : clockAt(m.at)}</time><span class="${m.g ? `g g-${m.g}` : 'g'}" aria-hidden="true">${m.g ? GLYPH[m.g] : ''}</span><span class="what">${m.what}</span><span class="band-l">${m.label}</span>`;
      return html`<li${m.declined ? html` class="declined"` : ''}>${m.href ? html`<a href="${m.href}" data-k="${m.k}"${m.more ? html` data-tip="${dialTip(m)}"` : ''}>${cells}</a>` : html`<span class="row" data-k="${m.k}">${cells}</span>`}</li>`; };
    const rest = marks.filter(m => !m.past), earlier = marks.filter(m => m.past), next = rest.find(m => m.at > now);
    const often = ((DOC.jobs_day || {}).rows || []).filter(j => !j.slots.length).length, fold = (said, list) => list.length
      ? html`<details class="dial-fold"><summary>${said}</summary><ul class="dial-next" aria-label="${said}">${list.map(row)}</ul></details>` : '';
    const key = html`<ul class="dial-key" aria-label="Bands, outside in">${cal ? html`<li>${unread.meet ? dialSaid(ag && ag.state === 'partial' ? 'Meetings, in part' : 'Meetings were not read', unread.meet) : html`Meetings: Calendar, read <time datetime="${ag.read}">${clockAt(ag.read)}</time>`}</li>` : ''}
      <li>${unread.job ? dialSaid('Job slots were not read', unread.job) : `Jobs: launchd slots and the last result${often ? `; ${plural(often, 'job')} that ${often === 1 ? 'runs' : 'run'} more often ${often === 1 ? 'is' : 'are'} ${JOBS ? 'on Jobs, ' : ''}not drawn` : ''}`}</li>
      <li>${unread.run ? dialSaid(`${(DOC.builders || {}).error ? 'Builder' : 'Finished builder'} runs were not read`, unread.run) : 'Builders: start to end, or to due while one runs'}</li></ul>`;
    const quiet = !marks.length && !unread.run && !unread.job && !unread.meet;
    put($('dial-side'), quiet ? html`<p class="dial-empty"><b>Nothing on the day yet.</b> No ${cal ? 'meeting, ' : ''}job slot or builder run.</p>${key}`
      : html`<p class="dial-lead">${next ? html`<b>Next:</b> ${next.next} at <time>${clockAt(next.at)}</time>, in ${mins(next.at - now)}.` : rest.length ? 'Nothing more starts or is due today.' : marks.length ? 'Nothing more on the day.' : 'No mark on the bands that were read.'}</p>
        <ul class="dial-next" aria-label="The rest of the day">${rest.slice(0, DIAL_ROWS).map(row)}</ul>
        ${fold(`Later today, ${rest.length - DIAL_ROWS} more`, rest.slice(DIAL_ROWS))}${fold(`Earlier today, ${plural(earlier.length, 'mark')}`, earlier)}${key}`);
  }

  // ---------- Reading (build, sd:2483): shell.read reads /api/now ----------
  // The reader (read.js, sd:2418) holds the guards: of overlapping reads only the newest draws, a row the read no longer lists
  // runs no command, a selection whose row is gone moves to the first row the filter shows, and a failed read clears the page.
  let reading = null, failed = '';
  function adopt(doc) {
    DOC = doc; runDoc(doc, ++runN); NEEDS = doc.needs || []; SNOOZED = doc.snoozed; ACTIVE = doc.active || null;
    ALL = new Map(); NEEDS.forEach(r => { ALL.set(r.id, r); (r.members || []).forEach(m => ALL.set(m.id, m)); });
    OTHER = others(doc);
    ADV = advHidden(doc); SUGG = suggested(doc); setTasks(); PARKI = parkedItems(); ADVI = advItems();
    freshRows();
    document.body.dataset.observed = doc.now;
    const items = [...[...SUGG].map(([id, r]) => SROW.has(id) ? TD.objectOf(SROW.get(id)) : { id, type: 'item', label: `#${r.id} ${r.title}`, item: r.id }),
      ...[...new Set([...PARKI.keys(), ...ADVI.keys()])].map(k => TD.objectOf(taskOf(k)))];
    return { objects: [...[...ALL.values()].map(objectOf), ...[...OTHER].map(([id, o]) => ({ id, ...o.obj })), ...items, ...SNOOZED.map(window.snooze.object),
                       { id: 'needs', type: 'needs list', label: 'Needs you' }],
             state: doc.snooze_error ? window.snooze.unread(doc.snooze_error, '/api/now') : null,
             again: Object.values(doc.observed || {}).some(seen => seen?.refreshing) };
  }
  function clear(err) { DOC = RUN = null; runWhy = err.message; runOut = runN; NEEDS = []; ALL = new Map(); OTHER = new Map(); SUGG = new Map(); PARKI = new Map(); ADVI = new Map(); ADV = new Set(); TASKS = new Map(); SROW.clear(); SAT.clear(); SNOOZED = []; ACTIVE = null; failed = err.message; delete document.body.dataset.observed; }
  function draw() {
    if (DOC) return render();
    // Nothing from the last read stays on screen: rows, counts, lamps, the observed time, the selection and the badge.
    $('subhead').textContent = `Today could not be read: ${failed}. Read again tries again.`;
    document.querySelectorAll('#annunciator .cell:not(.clock)').forEach(cell => { cell.dataset.state = 'unknown'; tip(cell, cell.dataset.src || cell.id.replace('lamp-', ''), 'Today could not be read'); put(cell.querySelector('.val'), html`<span class="ph">not read</span>`); });
    put($('tally'), html``); put($('intents'), html``);
    put($('rows'), html`<tr class="empty"><td colspan="6">Needs you could not be read: ${failed}</td></tr>`);
    runningBand();
    queueView();
    $('unread').hidden = true;
    dayDial(failed);
    put($('track-plot'), html`<p class="why">The day track was not read: ${failed}.</p>`); put($('flowkey'), html``); markKey('track-marks', '', []); $('track-table').hidden = true;
    put($('spend'), html`Spend not read: ${failed}.`);
    put($('digest'), html`<p class="why">The digest was not read: ${failed}.</p>`);
    window.snooze.draw($('snoozed'), []);
    attend();
  }
  function load() {
    PINNED.forEach(p => { if (FRAMED.has(p.id)) frame(p); });
    return reading.load();
  }
  // sd:14637: a pinned view's frame, put in on its first show and again on each read of Today, so a reload brings the
  // file as it is now. Its time is the document's Last-Modified, read by HEAD: a frame's own page cannot be read here.
  // AT counts each pin's HEADs: only the newest may write its time, so a slow older answer never replaces a newer one.
  const PINNED = window.TODAY_PINNED, FRAMED = new Set(), AT = new Map();
  const WRITTEN = new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZoneName: 'short' });
  function frame(p) {
    FRAMED.add(p.id);
    put($(`${p.id}-frame`), html`<iframe src="${p.href}" sandbox="allow-scripts allow-downloads" title="${p.label}" referrerpolicy="no-referrer" loading="lazy"></iframe>`);
    const at = $(`${p.id}-at`), n = (AT.get(p.id) || 0) + 1, say = text => { if (AT.get(p.id) === n) at.textContent = text; };
    AT.set(p.id, n);
    at.textContent = 'Reading when it was written…';
    return fetch(p.href, { method: 'HEAD', cache: 'no-store', credentials: 'same-origin' }).then(r => {
      const t = r.ok && r.headers && r.headers.get('Last-Modified'), d = t ? new Date(t) : null;
      say(d && !isNaN(d) ? `Written ${WRITTEN.format(d)}.` : r.ok ? 'When it was written is not known.' : `The document did not answer: ${r.status}.`);
    }, err => say(`When it was written was not read: ${err.message}.`));
  }

  function clearSource() { srcFilter = null; intent = null; document.querySelectorAll('.cell[data-src]').forEach(x => x.setAttribute('aria-pressed', 'false')); if (DOC) { intents(); applyFilter(); } }

  // build (sd:3521): capture's repo default is the row's: a repo row names it in its id, a pull request as owner/name.
  window.PAGE_REPO = o => o && o.type === 'repo' ? o.id.split(':')[1] : (o && o.repo) || null;

  // Read again (sd:5638): the shell's head button reads Today again; sd:6697 dropped the Observed lamp.
  // sd:8375: on the Queue view it first asks GitHub about the pull request of each item a PR row shows, at most 20: the
  // server notes a merge on its item. A pull not read, or merged with its item open, is named under the table.
  async function prCheck() {
    const items = [...new Set((((QV.lanes || {}).prs || {}).rows || []).filter(p => p.item != null).map(p => Number(p.item)))].slice(0, 20);
    if (!items.length) { QV.prCheck = null; return; }
    try { QV.prCheck = (await shell.post('/api/queue/prs/check', { items })).unread || []; }
    catch (e) { QV.prCheck = [`Pull requests not checked on GitHub: ${e.message}`]; }
  }
  // sd:15865: on the Timeline it asks the agenda again too: one that failed stayed failed until the view changed. It
  // does not wait for the agenda, which draws the dial when it answers. The header's button and the palette's command
  // are this one function: the palette's read Today alone, so there the agenda stayed failed.
  const readAgain = () => {
    const view = shell.view.current();
    if (view === 'timeline') loadAgenda();
    return view === 'queue' ? prCheck().then(load) : load();
  };
  window.PAGE_AGAIN = { title: 'Read Today again', run: readAgain };

  window.PAGE_COMMANDS = [
    { label: 'Clear the filter', icon: 'filter', run: clearSource },
    { label: 'Read Today again', icon: 'rotate-ccw', run: readAgain },
  ];

  document.addEventListener('DOMContentLoaded', () => {
    const C = shell.commands;
    const K = window.commands;
    const post = (path, body) => window.shell.post(path, body).then(out => reading.reread().then(() => out), err => { load(); throw err; });
    // jobs.retry (commands.js). build (sd:3386): it posts /api/jobs/<job>/retry with the revision the read brought, as
    // Management does; launchd starts the run. A refused retry reads Today again; one with no answer may have started, so it
    // says the outcome is not known.
    const retry = K.retry({ job: o => ({ name: o.job, failed: o.failed, exit: o.exit, capability: o.capability, sends: o.retry }),
      run: o => window.shell.post(`/api/jobs/${encodeURIComponent(o.job)}/retry`, { revision: o.revision }).then(
        out => reading.reread().then(() => K.answered(out, o.job, 'retried', `Retry started · ${o.job}`)),
        err => { load(); throw err.status ? err : new Error(`no answer (${err.message}), so whether launchd started it is not known; Today is read again`); }) });
    const open = K.openPullRequest({ pr: o => ({ repo: o.repo, number: o.number }), primary: o => !!o.repo });
    // Fix (sd:5652, sd:6709): commands.fix's label, key and icon, always claude in herdr on the row (fix_session.start_row).
    // A row whose act is something else shows that command under its own name: a job's Run now, a pull request's Open on
    // GitHub, the pull request collector's Sync from GitHub.
    const sync = K.syncCollector({ reread: () => reading.reread(), page: 'Today' });
    const prs = o => o.id === 'dark:prs';
    const session = (on, when) => ({ ...K.fix(on, { item: o => o.id, report: () => false, when, post: null }), primary: () => true,
      does: 'Asks first, then opens a Claude session (herdr) to fix this row.',
      cli: () => 'no sd verb: the dashboard runs local-herdr/herdr.sh launch', sends: o => `POST /api/sessions/rows/fix ${JSON.stringify({ row: o.id })}`,
      consequence: o => `Opens a Claude session on "${o.label}", in ${o.type === 'repo' ? 'its repo' : 'the system repo'}. Pressing Fix again opens a second session: look in herdr first.`,
      run: o => window.shell.post('/api/sessions/rows/fix', { row: o.id }).then(
        out => reading.reread().then(() => `Fix started · ${o.label} · claude in herdr workspace ${out.fix.workspace}, pane ${out.fix.pane}`),
        err => { load(); throw err.status ? err : new Error(`no answer (${err.message}), so whether a session started is not known; look in herdr before you press Fix again`); }) });
    // A group's act on every member (sd:5921): one write each, through the route a member row's own act posts.
    const each = (o, body) => Promise.all(o.members.map(m => window.shell.post('/api/snooze', body(m))))
      .then(() => reading.reread(), err => { load(); throw err; });
    const week = () => new Date(Date.now() + 7 * 864e5).toISOString();
    const BULK = 25; // shell.js asks first for a bulk act on more rows than this; a group act on more members asks too
    // A lane row's Retry and Approve (pack sd:7315): a press clears the line above Needs you; a write that did not land
    // reads Today again first, then says why on that line, as Queue's does, until the next press. Nothing retries itself.
    const needsSaid = text => { const s = $('needs-said'); s.hidden = !text; s.textContent = text || ''; s.setAttribute('role', text ? 'alert' : 'status'); };
    // queue_screen.move admits head only for retry and approve: Release posting it got a 400 (sd:14779).
    const lane = action => async o => {
      needsSaid('');
      try {
        const out = await window.shell.post('/api/queue/move', { repo: o.repoPath, item: o.item, action, revision: o.laneRevision,
          ...(['retry', 'approve'].includes(action) ? { head: o.head } : {}) });
        await reading.reread();
        return out;
      } catch (err) {
        // The read again counts for this row only when it read this repo's lane too.
        const read = await Promise.resolve(load()).catch(() => false) !== false && DOC && !DOC.sources.lane
          && !((DOC.lane || {}).unread_paths || []).includes(o.repoPath);
        const said = notDone(o.repo, o.item, action, err, read);
        needsSaid(said.text);
        throw new Error(said.why);
      }
    };
    const go = (href, said) => () => { location.href = href; return said; };
    // pack sd:7271: an item row's Details, fields and item commands are the Tasks page's (task-details.js), read from
    // /api/tasks/<id>; a write folds into the row, then Today reads again. A ready row's act is Tasks' Build
    // (commands.build), from the row the reading named, or before that from the read's ready row: ready, its repo, no
    // build holding it. Build registers ahead of TD's commands, so it is the act wherever it is on; elsewhere the act is
    // the move to the next status, as on Tasks' list (view 'list').
    const sel = () => isItem(row()) ? row() : null;
    const found = o => taskOf(o.id) || (SUGG.has(o.id) ? { id: SUGG.get(o.id).id, status: SUGG.get(o.id).status, repo: SUGG.get(o.id).repo, repo_path: SUGG.get(o.id).repo, kind: SUGG.get(o.id).kind, build: null } : null);
    // sd:8565: a live build the queue read holds the row as a Tasks row's does, and the press is said on the queue's line.
    const ready = o => { const t = found(o), a = t && runFor(t.id); return t && a && !t.build ? { ...t, build: a.status } : t; };
    // sd:9759: Clean up runs the sweep the nightly job runs: it closes each row that no longer needs you, with a note
    // naming why, and keeps any it cannot prove; Details shows what it closed, and Today reads again.
    C.register({ id: 'needs.sweep', on: 'needs list', label: 'Clean up', icon: 'sparkles', risk: 'confirm', executes: true,
      does: 'Closes each row that no longer needs you, naming why.',
      consequence: () => 'This closes each alert that cleared, pull alert no read sees, answered question and done item\'s followup, with a note naming why. A row it cannot prove stays open. Details lists what closed.',
      cli: () => 'sd reports sweep', sends: () => 'POST /api/actions/run {action: needs.sweep}',
      run: o => window.commands.runAction(o, 'needs.sweep').then(said => reading.reread().then(() => said)) });
    C.register(K.build({ row: ready, reread: () => reading.reread(), primary: () => true,
      said: (text, ok) => { qSaid = { ok, text }; queueView(); } }));
    TD = window.taskDetails.attach({ details: $('details'), rows: () => [...new Map([...ADVI, ...PARKI, ...SROW]).values()], byKey: taskOf, selected: sel,
      read: () => DOC && DOC.now, view: () => 'list', render: () => { if (sel()) TD.renderDetails(); }, reread: () => reading.reread(),
      load: () => load().then(() => !!DOC, () => false), select: (key, open) => select(key, open), lead: () => !!QV.tasks?.lead,
      got: (id, got) => { if (got.row && isItem(String(id))) keepRow(TD.shape(got.row)); return false; },
      empty: () => TD.DET.failed[sel()] ? `#${sel()} did not open: ${TD.DET.failed[sel()]}.` : `Reading #${sel()}…`,
      more: t => html`<p class="why"><a href="${shell.itemHref(t.id)}">Open #${t.id}</a>: its own page, with its notes and history.</p>` });
    // The Fix commands Today registers (pack sd:8113): a broken row with none of these live gains review-and-fix below.
    const FIXES = [session('collector', o => !prs(o) || 'Sync from GitHub fixes the pull request collector'), session('repo'), session('sessions'),
      K.fix('work item', { item: o => o.item, report: o => o.itemKind === 'report', post: (o, path) => post(path, { revision: o.revision }) }),
      { ...K.fix('report', { item: o => o.item, report: () => true, login: o => o.login, post: (o, path) => post(path, { revision: o.revision }),
        when: o => !!o.login || !o.claim || `${o.claim}: open its session in herdr, or Fix it from Reports` }), primary: o => !!o.login },
      K.fix('live item', { item: o => o.item, report: o => o.itemKind === 'report', when: o => !!o.revision || 'its revision was not read; Fix it from Tasks',
        post: (o, path) => post(path, { revision: o.revision }) })];
    const ownFix = o => FIXES.some(c => c.on === o.type && (!c.when || c.when(o) === true));
    // Fix and Fix all on flaky heads (pack sd:8113): POST /api/items {fix: [row ids]} files one task per head, each under
    // --ref flaky:<repo>:<head> with a brief the server writes from its lane read, and queues its build (the Build
    // button's build.queue). A head whose task is open files nothing: Fix opens that task. Fix all counts each outcome.
    const fixHeads = ids => window.shell.post('/api/items', { fix: ids }).then(out => reading.reread().then(() => out), err => { load(); throw err; });
    const failedText = out => out.failed.map(f => `${f.row.replace(/^flaky:/, '')}: ${f.error}`).join('; ');
    // A broken row with no Fix of its own (pack sd:8113): file a review-and-fix task under --ref broken:<row id> in the
    // row's repo (none: fleet), naming the row's what, detail and source, then queue its build; an open one opens.
    // Each takes commands.fix's label, key and icon (sd:6709) and files instead of opening a session, so it asks nothing.
    const fileFix = on => ({ ...K.fix(on, { item: () => null, report: () => false, post: null }), askFirst: false, primary: () => true, consequence: undefined, hidden: undefined, when: () => true });  // files a task: no herdr needed
    const brokenFix = on => ({ ...fileFix(on), id: `today.broken.fix.${on.replace(/\W+/g, '-')}`,
      does: 'Files a review-and-fix task and queues its build, or opens the open one.',
      when: o => o.band !== 'broken' ? 'only a broken row files a review-and-fix task' : !ownFix(o) || 'this row has its own Fix',
      cli: o => `sd task add "Review and fix: ${o.label}" --ref broken:${o.id}${o.repoPath ? ` --belongs-to ${o.repoPath}` : ''}, then sd builds build <id>`,
      sends: o => `POST /api/items {ref: broken:${o.id}, build: true}`,
      run: o => window.shell.post('/api/items', { title: `Review and fix: ${o.label}`.slice(0, 200), ref: `broken:${o.id}`, build: true,
        ...(o.repoPath ? { repo: o.repoPath } : {}),
        body: [`What: ${o.label}`, `Detail: ${o.detail || 'none given'}`, `Source: ${o.source || 'not named'}`, '',
          'Review why Today shows this row as broken, fix the cause fail-first, and say in a note what changed.'].join('\n') })
        .then(out => reading.reread().then(() => out), err => { load(); throw err; })
        .then(out => out.existing ? (shell.openItem(out.item.id), `sd:${out.item.id} is already open for this row; nothing filed`)
          : out.build_error ? `Filed sd:${out.item.id}; its build did not queue: ${out.build_error}` : `Filed sd:${out.item.id} and queued its build`) });
    C.register(
      // Each lane entry is a command object (sd:5064): its menu offers Adversarial review of the worktree the lane recorded.
      K.adversarialReview('entry', { payload: o => ({ kind: 'change', target: o.worktree, item: o.item }),
        when: o => !!o.worktree || 'the lane recorded no worktree for this entry' }),
      ...FIXES.slice(0, 3),
      { ...sync, when: o => prs(o) || 'only the pull request collector re-runs from Today' },
      retry,
      // Each row kind's commands from the page that shows it in full (sd:3449).
      K.showLog({ job: o => ({ name: o.job }) }),
      K.printJob({ job: o => ({ name: o.job, service: o.service, exit: o.exit }) }),
      open,
      // Fix (sd:3456, commands.js) on a work row, with the revision the read gave; a refused one reads Today again.
      FIXES[3],
      { id: 'today.item.open', on: 'work item', label: 'Open', does: 'Opens the item on Tasks.', key: 'o', icon: 'arrow-up-right', risk: 'safe', executes: false, primary: () => true,
        cli: o => `sd task show ${o.item}`, run: o => shell.openItem(o.item) },
      // A problem report whose output shows an expired login (sd:6964): Fix opens its Credentials row, ahead of Acknowledge.
      // Any other report's Fix is the Reports page's debug session, posted with the read's revision (pack sd:7683); one
      // another session took names who has it instead, so a second session does not start on it.
      FIXES[4],
      // A problem report (sd:5921): Acknowledge posts the Reports page's route with the revision the read gave.
      { id: 'today.report.ack', on: 'report', label: 'Acknowledge', does: 'Closes the report, not the fault: the next failure opens a new one.', key: 'a', icon: 'check', risk: 'safe', bulk: true, primary: o => !o.login,
        when: o => o.fieldsRead || `its fields cannot be read: sd reports acknowledge ${o.item}`,
        cli: o => `sd reports acknowledge ${o.item}`, sends: o => `POST /api/reports/${o.item}/acknowledge {revision}`,
        run: o => post(`/api/reports/${o.item}/acknowledge`, { revision: o.revision }).then(() => `Acknowledged · ${o.label}`) },
      { id: 'today.report.open', on: 'report', label: 'Open report', does: 'Opens the report on Tasks.', key: 'o', risk: 'safe', executes: false,
        cli: o => `sd task show ${o.item}`, run: o => shell.openItem(o.item) },
      { id: 'today.mail.open', on: 'mail thread', label: 'Open thread', does: 'Opens the thread in Gmail in a new tab.', key: 'o', icon: 'mail', risk: 'safe', executes: false, primary: () => true,
        cli: () => 'no CLI: the thread is in Gmail', run: o => { window.open(o.url, '_blank', 'noopener'); return `${o.label} opens in Gmail`; } },
      // A blocked lane entry (sd:5921): Queue's Retry and Approve, posted with the lane's revision and the head the read showed.
      // pack sd:8584: at a head no commit moved since the failure it asks first, naming what the lane said.
      { id: 'today.lane.retry', on: 'lane entry', label: 'Retry', does: 'Queues the entry again at the head it ended at.', key: 'r', icon: 'rotate-ccw', risk: 'safe', primary: () => true,
        askFirst: o => o.unchanged === true || repeated(o), consequence: o => repeated(o) ? warning(o) : o.unchanged === true ? repeats(o) : '',
        cli: o => `sd-ship -C ${o.repoPath} lane retry ${o.item} --expected-head ${o.head}`, sends: () => 'POST /api/queue/move {action: retry}',
        when: o => o.tripped ? 'the lane circuit breaker holds it: Release runs it once' : !o.head ? 'the entry recorded no head; retry it from Queue' : true, run: o => lane('retry')(o).then(() => `Queued again · sd:${o.item}`) },
      // Approve grants the merge, which nothing takes back, so it asks first as Queue's does; Retry runs at once there too.
      { id: 'today.lane.approve', on: 'lane entry', label: 'Approve', does: 'Asks first, then queues the entry again and lets the runner merge it.', key: 'p', risk: 'safe', askFirst: true,
        consequence: o => `The entry is queued again at head ${o.shown}, and the runner may merge it to the default branch. A merge is not taken back.`,
        cli: o => `sd-ship -C ${o.repoPath} lane retry ${o.item} --expected-head ${o.head} --manual`, sends: () => 'POST /api/queue/move {action: approve}',
        when: o => o.tripped ? 'the lane circuit breaker holds it: Release runs it once' : o.runnerMerge !== 'manual' ? 'this repo merges automatically, so it needs no approval' : true, run: o => lane('approve')(o).then(() => `Approved · sd:${o.item}`) },
      // sd:14254: a tripped entry (pack sd:13602) waits on a split of its item or Queue's Release, which runs it once.
      { id: 'today.lane.release', on: 'lane entry', label: 'Release', does: 'Runs the entry the lane circuit breaker holds once more.', key: 'e', icon: 'lock-open', risk: 'safe', primary: () => true,
        cli: o => `sd-ship -C ${o.repoPath} lane release ${o.item}`, sends: () => 'POST /api/queue/move {action: release}',
        when: o => o.tripped ? true : 'only a tripped entry takes Release', run: o => lane('release')(o).then(() => `Released · sd:${o.item}`) },
      { id: 'today.lane.queue', on: 'lane entry', label: 'Open in Queue', does: 'Opens its repo in the Queue view, where Cancel is.', key: 'q', risk: 'safe', executes: false,
        cli: o => `sd-ship -C ${o.repoPath} lane list`, run: o => { qOpen = repoKey(o.repoKey); qReveal(qOpen); shell.view.show('queue'); queueView(); return 'Queue opens'; } },
      // A group row (sd:5921): one act for every member.
      { id: 'today.group.triage', on: 'item group', label: 'Triage', does: 'Opens Tasks on the past-due items, every area.', key: 't', icon: 'list-checks', risk: 'safe', executes: false,
        primary: o => o.group === 'group:late', when: o => o.group === 'group:late' || 'only the past-due group triages',
        cli: () => 'sd today', run: go('/tasks?view=list&due=overdue&realm=all', 'Tasks opens on the past-due items') },
      { id: 'today.group.open', on: 'item group', label: 'Open', does: 'Opens the members on Tasks, Writing (posts to send) or Reports (pull requests).', key: 'o', icon: 'arrow-up-right', risk: 'safe', executes: false,
        primary: o => o.group !== 'group:late', when: o => o.group !== 'group:pr-attention' || JOBS || 'the Jobs plugin is off, and its Reports hold these', cli: () => 'sd today',
        run: o => { location.href = { 'group:ready': '/sdw/writing', 'group:pr-attention': '/jobs?job=pr-attention#view=reports' }[o.group] || '/tasks?view=list&realm=all'; return 'Opens'; } },
      { id: 'today.group.snooze', on: 'item group', label: 'Snooze all 1w', does: 'Hides every member for a week, one snooze each.', key: 'z', risk: 'safe',
        askFirst: o => o.members.length > BULK, consequence: o => `Writes ${o.members.length} snoozes, one per member; each member comes back on its own after a week or by Unsnooze.`,
        cli: () => 'no sd verb: the dashboard writes one snooze per member (POST /api/snooze)',
        run: o => each(o, m => ({ page: 'today', row: m.id, until: week(), seen: m.seen })).then(() => `Snoozed ${o.members.length} for a week · ${o.label}`) },
      // A flaky head (pack sd:7663): Fix (pack sd:8113), Open item, and Snooze below; its group fixes or snoozes every head.
      { ...fileFix('flaky head'), id: 'today.flaky.fix', does: 'Files a fix task and queues its build, or opens the open one.',
        cli: o => `sd task add "Flaky test in ..." --ref ${o.id}, then sd builds build <id>`, sends: o => `POST /api/items {fix: ["${o.id}"]}`,
        run: o => fixHeads([o.id]).then(out => {
          if (out.failed.length) throw new Error(failedText(out));
          const r = out.results[0];
          if (r.existing) { shell.openItem(r.item); return `sd:${r.item} is already open for this head; nothing filed`; }
          return `Filed sd:${r.item} and queued its build`; }) },
      { id: 'today.flaky.fix-all', on: 'flaky group', label: 'Fix all', does: 'Asks first, then files a task per flaky head and queues each build.',
        key: 'f', icon: 'bot', risk: 'safe', executes: true, primary: () => true, askFirst: true,
        consequence: o => `Files one task per flaky head and queues up to ${o.members.length} builds, one each. A head whose task is open files nothing.`,
        cli: () => 'sd task add --ref flaky:<repo>:<head> per head, then sd builds build <ids>', sends: o => `POST /api/items {fix: [${o.members.length} row ids]}`,
        run: o => fixHeads(o.members.map(m => m.id)).then(out => {
          const text = `Fix all · ${out.filed} filed, ${out.existing} already open, ${out.failed.length} failed`;
          if (out.failed.length) throw new Error(`${text}: ${failedText(out)}`);
          return text; }) },
      { id: 'today.flaky.open', on: 'flaky head', label: 'Open item', does: 'Opens the item whose head the gate failed, then passed.', key: 'o', icon: 'arrow-up-right', risk: 'safe', executes: false, primary: () => true,
        when: o => !!o.item || 'the lane entry named no item', cli: o => `sd task show ${o.item}`, run: o => shell.openItem(o.item) },
      { id: 'today.flaky.snooze', on: 'flaky group', label: 'Snooze all 1w', does: 'Hides every flaky head for a week, one snooze each.', key: 'z', icon: 'clock', risk: 'safe', primary: () => true,
        askFirst: o => o.members.length > BULK, consequence: o => `Writes ${o.members.length} snoozes, one per head; each comes back after a week, by Unsnooze, or when its gate fails again.`,
        cli: () => 'no sd verb: the dashboard writes one snooze per head (POST /api/snooze)',
        run: o => each(o, m => ({ page: 'today', row: m.id, until: week(), seen: m.seen })).then(() => `Snoozed ${o.members.length} for a week · ${o.label}`) },
      // The Queue view and the day track (sd:6714): a live item opens, shows its builder's build, or gets a Fix
      // session, posted with the revision the read gave; a landed item opens.
      { id: 'today.live.open', on: 'live item', label: 'Open item', does: 'Opens the item on Tasks.', key: 'o', icon: 'arrow-up-right', risk: 'safe', executes: false, primary: () => true,
        cli: o => `sd task show ${o.item}`, run: o => shell.openItem(o.item) },
      { ...K.showBuild({ primary: () => false, run: o => { select(`run:${o.run}`, true); return `Build #${o.n} shown in Details`; } }),
        id: 'today.live.build', on: 'live item', key: 'a', does: 'Shows the builder run that holds the item, with its build, in Details.', when: o => !!o.n || 'no build run holds this item' },
      FIXES[5],
      { id: 'today.landed.open', on: 'delivered item', label: 'Open item', does: 'Opens the item on Tasks.', key: 'o', icon: 'arrow-up-right', risk: 'safe', executes: false, primary: () => true,
        cli: o => `sd task show ${o.item}`, run: o => shell.openItem(o.item) },
    );
    C.register(...[...new Set([...Object.values(TYPE), 'item group'])].filter(t => t !== 'flaky head').map(brokenFix));
    // Snooze (sd:1896) on every row type that ends by time: the row leaves Today until then, and Unsnooze brings it back.
    window.snooze.register(C, { page: 'today', types: ['job', 'pull request', 'repo', 'sessions', 'collector', 'work item', 'report', 'mail thread', 'flaky head'], reread: () => load() });

    $('rows').addEventListener('click', e => {
      if (e.target.closest('.rowact')) return;
      const t = e.target.closest('[data-toggle]'), more = e.target.closest('[data-more]');
      if (t) { OPEN.has(t.dataset.toggle) ? OPEN.delete(t.dataset.toggle) : OPEN.add(t.dataset.toggle); return needsTable(); }
      if (more) { FULL.add(more.dataset.more); return needsTable(); }
      const tr = e.target.closest('tr[data-id]'); if (tr) select(tr.dataset.id, true);
    });
    // Queue (pack sd:7234): a write button acts; a repo row's name, chevron or the rest of its row opens it and closes the
    // one that was open, and a click on the open one closes it; a child row selects into Details.
    $('queue').addEventListener('click', e => {
      if (e.target.closest('.rowact')) return;
      const w = e.target.closest('button[data-act]'); if (w) { if (!w.disabled) laneAct(w); return; }
      const b = e.target.closest('button[data-build]'); if (b) { if (!b.disabled) buildAct(b); return; }
      const g = e.target.closest('button[data-asg]'); if (g) { if (!g.disabled) asgAct(g); return; }
      const ps = e.target.closest('button[data-pause]'); if (ps) { if (!ps.disabled) pauseAct(ps); return; }
      const d = e.target.closest('button[data-entry]'); if (d) { select(d.dataset.entry, true); return; }
      // pack sd:8138: a box opens its repo filtered to its rows; a second press clears, another switches. No disclosure toggle.
      const t = e.target.closest('button[data-tile]');
      if (t) { if (t.disabled) return; const { repo, tile: box } = t.dataset, same = qOpen === repo && qTile && qTile.box === box;
        qOpen = repo; qTile = same ? null : { repo, box }; return queueView(); }
      const c = e.target.closest('button[data-tile-clear]'); if (c) { qTile = null; return queueView(); }
      const p = e.target.closest('tr.repo'); if (p && !e.target.closest('a, [data-copy]')) { qOpen = qOpen === p.dataset.repo ? null : p.dataset.repo; return queueView(); }
      pickRow('tr[data-id]')(e);
    });
    // sd:10915: Advisories posts its setting row with the value this read saw, then the page reads Today again.
    // sd:15448: busy holds until that read lands; a press while it was out posted the old row and met a 409. A 409
    // left (another writer moved the row) reads again and posts once more, unless the row read already holds the
    // press. The pressed button says the outcome; only an error that is not stale writes a line.
    async function advToggle() {
      const a = DOC && DOC.advisories; if (!a || a.error || QV.busy) return;
      const show = !a.show, again = () => Promise.resolve(reading.reread()).catch(() => {});
      const send = r => shell.post('/api/settings/row', { key: r.key, value: show ? 'on' : '', before: r.row ?? null });
      QV.busy = true; qSaid = null; queueView();
      try {
        await send(a).catch(async err => {
          if (!err.stale) throw err;
          await again();
          const b = DOC && DOC.advisories;
          if (b && !b.error && b.show !== show) await send(b);
        });
      } catch (err) {
        if (!err.stale) qSaid = { ok: false, text: `Advisory items not ${show ? 'shown' : 'hidden'}: ${err.message}` };
      }
      await again();
      QV.busy = false;
      queueView();
    }
    $('queue').addEventListener('change', e => { const h = e.target.closest('select[data-hot-item]'); if (h && !h.disabled) hotAct(h); });
    // sd:15448: Auto-pickup's button sits in the filter row; its pressed state says the outcome, an error a line.
    async function pickupAct(b) {
      if (!QV.built || !QV.built.pickup) return;
      const on = b.dataset.pickup === 'on';
      QV.busy = true; qSaid = null; queueView();
      try {
        await shell.post('/api/queue/builds/pickup', { on, value: QV.built.pickup.value });
      } catch (err) {
        qSaid = { ok: false, text: `Auto-pickup not turned ${on ? 'on' : 'off'}: ${err.message}` };
      }
      QV.busy = false;
      await loadQueue();
    }
    $('queue-flow').addEventListener('click', e => { const b = e.target.closest('[data-flow-open]'); if (!b) return;
      qViewSet('table'); qOpen = b.dataset.flowOpen; queueView(); });
    $('queue-filters').addEventListener('change', e => { const F = { qhost: qHost };
      shell.list.pickChange(e, F, () => { qHost = F.qhost; qUrl(); queueView(); }); });
    // sd:16123: the view choice is the shell's layout menu, as on Tasks, in row 1 while the Queue shows.
    qViewMark = window.shell.viewPick($('qview-btn'), $('qview-menu'), QLAYOUTS, v => { qViewSet(v); queueView(); });
    qViewMark(qView);
    document.addEventListener('shell:view', e => { $('qview').hidden = e.detail.id !== 'queue'; });
    $('queue-filters').addEventListener('click', e => {
      const pb = e.target.closest('button[data-pickup]'); if (pb) { if (!pb.disabled) pickupAct(pb); return; }
      const sb = e.target.closest('button[data-pause]'); if (sb) { if (!sb.disabled) pauseAct(sb); return; }
      const b = e.target.closest('button[data-f="qshow"]'); if (!b) return;
      const v = b.dataset.v;
      if (e.target.closest('.n')) {
        // Lead review of sd:12211: a count press shows its type alone, so a pressed tile lets go.
        // Advisories follows qOnly here, not its setting row: the row is the fleet's (lane review of sd:12211).
        // sd:13784 review: the other counts count issue rows while External is on, so their press keeps it as it was.
        const ext = qShow.has('external');
        qOnly = v; qTile = null; qShow.clear(); if (v !== 'advisory') qShow.add(v); if (ext) qShow.add('external'); qUrl();
        if (!QV.tasks) loadQueue(); else qAdopt();
        return;
      }
      // Ending a count's view may flip Advisories back to its row; only a press the row decides writes it.
      const shown = !advOff(); qOnly = '';
      if (v === 'advisory') { if (shown === !advOff()) advToggle(); else queueView(); return; }
      if (!qShow.delete(v)) qShow.add(v);
      // An empty show= is every filter off (pack sd:7314): no key would turn Suggested back on at the next load.
      qUrl();
      // Suggested reads /api/tasks for its rows' tasks when no read holds it (pack sd:7334).
      if (v === 'suggested') { qAdopt(); if (qShow.has('suggested') && !QV.tasks) loadQueue(); } else queueView();
    });
    const showKey = new URLSearchParams(location.search).get('show');
    (showKey === null ? 'suggested' : showKey).split(',').filter(v => QSHOW.includes(v) && v !== 'advisory').forEach(v => qShow.add(v));
    qHost = new URLSearchParams(location.search).get('host') || '';
    document.addEventListener('shell:view', e => { if (e.detail.id === 'queue' && !QV.seen) loadQueue(); });
    // pack sd:7681: the Timeline reads its Activity lanes when it first shows; the tiles pick its window, kept in ?range=.
    document.addEventListener('shell:view', e => { if (e.detail.id === 'timeline' && !AV.seen) loadActivity(); });
    // pack sd:15867: the day dial draws when the Timeline shows, and asks the agenda each time it does; a row under focus or the pointer marks its arc.
    document.addEventListener('shell:view', e => { if (e.detail.id === 'timeline') { loadAgenda(); if (DOC) dayDial(); } });
    [['focusin', true], ['pointerover', true], ['focusout', false], ['pointerout', false]].forEach(([type, on]) => $('dial-side').addEventListener(type, e => {
      const at = on && e.target.closest('[data-k]'), k = at ? at.dataset.k : null; if (k !== DIAL.sel) { DIAL.sel = k; if (DIAL.ring) DIAL.ring(); } }));
    document.addEventListener('shell:view', e => { const p = PINNED.find(x => x.id === e.detail.id); if (p && !FRAMED.has(p.id)) frame(p); });
    drawRange();
    $('track-range').addEventListener('change', e => { const P = { range: span }; shell.list.pickChange(e, P, () => {
      span = P.range; drawRange();
      const u = new URL(location.href); if (span === '24h') u.searchParams.delete('range'); else u.searchParams.set('range', span); history.replaceState(null, '', u);
      if (DOC) dayTrack(); else trackHead();
    }); });
    if (typeof setInterval === 'function') setInterval(() => { if (QV.seen && !document.hidden && !QV.busy && shell.view.current() === 'queue') loadQueue(); }, 30000);
    // sd:6714: a plain click on a row of the Queue view or the day track selects it, as a Needs you row's
    // does, its link included; a modifier click leaves the link to the browser, so it opens a new tab.
    // sd:12787: so does a link that opens a new tab itself (Open PR, a pull request, a screenshot): a selectable row
    // that stands for a PR row carries its Open PR link, and cancelling the click left the pull request unreachable.
    const pickRow = sel => e => {
      // sd:12922 review: a folded rider's link in its lead's row opens the rider, never the lead's Details.
      const a = e.target.closest('a'); if (a && (a.target === '_blank' || e.target.closest('.riders') || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey)) return;
      const t = e.target.closest(sel); if (!t || !listed(t.dataset.id)) return;
      if (a) e.preventDefault();
      select(t.dataset.id, true);
    };
    $('track-rows').addEventListener('click', pickRow('tr[data-id]'));
    $('track-plot').addEventListener('click', pickRow('[data-id]'));
    $('intents').addEventListener('click', e => {
      const c = e.target.closest('[data-intent]'); if (!c) return;
      intent = c.dataset.intent && c.dataset.intent !== intent ? c.dataset.intent : null; intents(); applyFilter();
    });
    document.addEventListener('shell:open', e => { if (listed(e.detail)) select(e.detail, true); });
    document.addEventListener('shell:picked', e => { picked = e.detail; mark(row()); });
    $('running').addEventListener('click', e => { if (e.target.closest('.run-more')) { const d = $('running').querySelector('details'); d.open = !d.open; } });
    // The table's own control opens and hides it too, so the words follow the table; toggle does not bubble.
    $('running').addEventListener('toggle', e => $('running').querySelectorAll('.run-more').forEach(b => {
      [b.textContent] = runMore(b.dataset.n, b.dataset.stage, e.target.open);
      b.setAttribute('aria-label', runMore(b.dataset.n, b.dataset.stage, e.target.open)[1]); b.setAttribute('aria-expanded', String(e.target.open));
    }), true);
    $('annunciator').addEventListener('click', e => {
      const c = e.target.closest('button.cell'); if (!c) return;
      srcFilter = srcFilter === c.dataset.src ? null : c.dataset.src;
      if (srcFilter) window.shell.view.show('needs');
      document.querySelectorAll('.cell[data-src]').forEach(x => x.setAttribute('aria-pressed', x.dataset.src === srcFilter));
      if (DOC) applyFilter();
    });
    put($('rows-head'), COLS); // drawn before the read, so a failed one keeps the columns

    // The shell's Shapeshift bar (sd:5539) filters Needs you through shell:filter.
    document.addEventListener('shell:filter', e => { query = e.detail.q.toLowerCase(); if (DOC) { applyFilter(); queueView(); } });
    // The shell walks the rows on j / k, and Esc clears the lamp and intent through clear() (sd:3525).
    window.PAGE_LIST = { rows: () => $('rows').querySelectorAll('tr[data-id]'), select: id => select(id, false),
      clear: () => !!(srcFilter || intent) && (clearSource(), true) };

    reading = shell.read({
      source: '/api/now', what: 'the Today rows', adopt, clear, draw,
      current: row,
      first: () => $('rows').querySelector('tr[data-id]')?.dataset.id,
      // ?row= on a group member opens its group, past its first five too (sd:14715), so the selection is a row on screen.
      select: id => {
        if (OTHER.has(id) || QOTHER.has(id) || isItem(id)) return select(id, false);
        const g = NEEDS.find(r => (r.members || []).some(m => m.id === id));
        const drawn = () => [...$('rows').querySelectorAll('tr[data-id]')].some(tr => tr.dataset.id === id);
        if (g && !drawn()) { OPEN.add(g.id); FULL.add(g.id); needsTable(); }
        return drawn() ? select(id, false) : reconcile();
      },
      unselect,
    });
    wanted = row();
    load().then(() => { landed = row() || ''; restore(); });
  });
})();

// Get started (sd:15772): a machine with no repository yet (SHELL_FIRST_RUN, /ui/sections.js) has nothing on Today, so the
// page leads with the four first steps. It leaves once a repository is registered. Nothing here writes.
document.addEventListener('DOMContentLoaded', () => {
  if (!window.SHELL_FIRST_RUN) return;
  const { html, put } = window.markup, box = document.getElementById('first-run');
  put(box, html`<div class="sec-head"><h2 id="first-h">Get started</h2></div>
    <p class="why">This machine has no repository yet, so Today has nothing to show. Four steps:</p>
    <ol>
      <li><b>Register a repository.</b> In a terminal, in the sd checkout: <code>python3 bin/sd_install.py --repo ~/code/my-repo</code>, from the folder that holds sd.</li>
      <li><b>File a task.</b> Type it in the bar above and press Enter, or open <a href="/tasks">Tasks</a>.</li>
      <li><b>Add what you need.</b> <a href="/settings#view=plugins">Settings, Plugins</a> lists the plugins you can install.</li>
      <li><b>Learn the pages.</b> <a href="/help">Help</a> says what each one is for.</li>
    </ol>
    <p class="why">To see these pages with sample data first: <code>dashboard/dashboard.sh serve --sample</code>, in a terminal.</p>`);
  box.hidden = false;
});
