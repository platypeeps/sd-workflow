// Health v2 (sd:2115): the page script. It loads before shell.js, which reads what it declares.
// Views (sd:15977): the ones whose panel the document holds. Jobs holds Schedules, Machines This machine and
// Services, and the GitHub plugin's page Checkouts. Beside another script's views this one acts only while one of its own shows. Each is its own reader of /api/health/<view> (health_screen.part),
// started the first time the view opens; PAGE_VIEWS declares them to the shell's view switch, which owns #view=<id>. The
// lamps, the badge and each view's count are /api/health/summary, read at start and again after a view's read (after the
// page's first only when that answer is newer than the lamps: sd:15863); it waits on no walker, so the strip draws before
// any view's rows. State starts on the states that want something (warning, caution,
// unknown), so ok and queued rows wait until their State is pressed; with no State pressed every row shows (sd:7207). A
// State that differs from that start goes in ?state=, an empty one too; an old ?show=all link opens with none pressed.
// Show ignored (sd:5470) lists the rows Ignore hid, a snooze with no end, instead of the areas' rows, each with Unignore;
// ?show=ignored keeps it.
// Rows: the areas health_screen.document builds from the fleet child (worktree registrations),
// Operations > Ports' reader (ports), the nightly credentials heartbeat (sd:2203) and
// health_collectors (disk and merged branches, sd:2202 and sd:2204, and the machine-setup doctor, sd:3393).
// Branch protection and Security moved to the GitHub page (sd:11202, protection.js). This machine also draws /api/machines/toolbox, the other agents and drift (Management > Machine
// until sd:11202), as markup.tile draws it.
// Ported from the design source's products/system/designs/v2/health page, its stylesheet and script, at d82daa1.
// An area with no reader shows as unknown with what it does not read, never as a clean lamp.
// Most fixes are a CLI line for Copy; Re-check reads the document again. The writes are Snooze (sd:1896): an area's `snoozed` rows leave it, and snooze.js draws them, Ignore
// (sd:5470), the same write with no end, whose rows Show ignored lists, and
// the cleanups (sd:3393, sd:5105) and Clean all safe, which lists every ready one first, each behind a confirm that names what goes, posting the row's revision, and a service's
// Restart, Start and Stop (sd:3707), each a confirm that posts /api/services/<label>/<action>, `sd services`' own code.
// Markup is html`…` from markup.js: every value put in it is escaped, and put() is the only way into the page.
// The Jobs view's calendar words (sd:11304, Management > Schedules' until then): pure, so a test calls them.
// launchd calendars (StartCalendarInterval dicts) in the viewer's clock, which is the Mac's when the dashboard runs there.
// A calendar entry names any of Month, Day, Weekday, Hour and Minute; the next run is the earliest entry's next match.
function nextRun(schedule, now = Date.now()) {
  if (!Array.isArray(schedule) || !schedule.length) return '';
  const from = new Date(now); from.setSeconds(0, 0); from.setMinutes(from.getMinutes() + 1);
  const next = schedule.map(e => nextOf(e, from)).filter(Boolean).sort((a, b) => a - b)[0];
  return next ? next.toISOString().replace('.000', '') : '';
}
// Day by day with no one-week horizon, so a monthly or yearly entry has a next run; eight years reach a 29 February.
function nextOf(e, from) {
  const hours = e.Hour != null ? [e.Hour] : [...Array(24).keys()], minutes = e.Minute != null ? [e.Minute] : [...Array(60).keys()];
  for (let d = 0; d <= 8 * 366; d++) {
    const day = new Date(from.getFullYear(), from.getMonth(), from.getDate() + d);
    if ((e.Month != null && e.Month !== day.getMonth() + 1) || (e.Day != null && e.Day !== day.getDate())
      || (e.Weekday != null && e.Weekday % 7 !== day.getDay())) continue;
    for (const h of hours) for (const m of minutes) {
      const t = new Date(day.getFullYear(), day.getMonth(), day.getDate(), h, m);
      if (t >= from) return t;
    }
  }
  return null;
}
// A job's state is operations.inventory's: failed is warning, unknown and unloaded unknown, interrupted caution, the rest ok.
// job-facets.js reads it, nextRun and human too.
function jobState(j) {
  return j.state === 'failed' ? 'warning' : ['unknown', 'unloaded'].includes(j.state) ? 'unknown' : j.state === 'interrupted' ? 'caution' : 'ok';
}
function human(schedule) {
  // No calendar is a manual job (sd:4965), JOB_SCHEDULE="manual"; launchd starts it only on Run now.
  if (!Array.isArray(schedule) || !schedule.length) return 'manual';
  const W = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  const two = n => String(n).padStart(2, '0');
  const M = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  // An entry pinned to a Month, Day or Weekday names it; daily and hourly mean no such field is set.
  const pinned = e => e.Month != null || e.Day != null || e.Weekday != null;
  // 'every N min' only when the marks are evenly spaced around the hour (sd:2385); '5,30' names its marks.
  if (schedule.every(e => e.Hour == null && e.Minute != null && !pinned(e))) {
    const mins = [...new Set(schedule.map(e => e.Minute))].sort((a, b) => a - b);
    const gaps = mins.map((m, i) => (i + 1 < mins.length ? mins[i + 1] : mins[0] + 60) - m);
    if (mins.length > 1 && gaps.every(g => g === gaps[0])) return `every ${gaps[0]} min`;
    return `hourly at ${mins.map(m => `:${two(m)}`).join(', ')}`;
  }
  const date = e => e.Month != null ? `${M[e.Month - 1]}${e.Day != null ? ` ${e.Day}` : ''}` : e.Day != null ? `day ${e.Day}` : '';
  const one = e => [date(e), e.Weekday != null ? W[e.Weekday] : '', `${e.Hour != null ? two(e.Hour) : '*'}:${e.Minute != null ? two(e.Minute) : '*'}`].filter(Boolean).join(' ');
  const daily = schedule.some(pinned) ? '' : 'daily ';
  return schedule.length > 2 ? `${daily}${schedule.length}× (${one(schedule[0])}…${one(schedule.at(-1))})` : `${daily}${schedule.map(one).join(', ')}`;
}
(() => {
  const { html, put, plural, cells, tile } = window.markup;
  const GLYPH = { warning: '■', caution: '▲', queued: '◌', ok: '●', unknown: '▨' };
  const RANK = { warning: 0, caution: 1, unknown: 2, queued: 3, ok: 4 };
  const STATES = ['warning', 'caution', 'unknown', 'queued', 'ok'];
  // The design's icon and help per area; the help is page markup the shell renders with <b> and <code> only.
  const LOOK = {
    disk: ['hard-drive', '<b>Where the space went.</b> Each volume\'s use, then the biggest things the tools create: this machine\'s storage folder (its sd.bulk_storage_root) and build output left in worktrees. A merged worktree should keep no build output. A volume shows caution at 80% and warning at 90%. A storage folder on a network drive shows the drive\'s use; its folders are not measured. Largest worktree build folder lists the build folders by size, merged or not, largest first.'],
    cred: ['key-round', '<b>Presence and expiry only.</b> Token values are never read into this page. GitHub reports a classic PAT expiry in a response header; Home Assistant tokens carry none the dashboard can read.'],
    wt: ['folder-x', '<b>Registered is not present.</b> A worktree whose folder is gone still holds its branch. Prune forgets it; it never deletes a folder.'],
    br: ['git-branch', '<b>Merged but not deleted.</b> Local branches already in origin’s default branch. Delete removes only merged ones, so no work is lost. Merged worktrees are those the merge queue landed: Remove deletes the folder, its branch and origin’s, and keeps one with changed files, a running process or a branch that moved.'],
    ports: ['link-2', '<b>Who holds which port.</b> Configured service ports, then every other TCP listener the Mac shows. <b>Unknown is not free</b>: an uninspected listener says nothing about the port.'],
    doc: ['shield-check', '<b>The machine\'s own self-check.</b> Each warning and failure, one row each, and the checks that pass. A result stays good for ten minutes; a check still running, stopped at its deadline or failed is unknown, never clean.'],
    ctr: ['box', '<b>Running containers.</b> Each running Docker container, read with Ports: its image, status, project and folder, and the repo folders it mounts. A Docker that was not read is unknown, never empty. Start and stop them from the terminal.'],
    svc: ['activity', '<b>Background services that stay running.</b> Restart, Start and Stop act on the row as shown. The dashboard checks that it serves the newest code; it cannot restart itself, so a stale dashboard gives you the command to run. A one-off or scheduled job shows only when its last run failed, as a warning with no controls.'],
    gone: ['folder-x', '<b>Registered, on no host.</b> A registered repo with no checkout on this machine or in any other machine\'s fresh reading. Its line previews <code>sd db repo remove</code>; the preview\'s last line applies it. A repo an open item names keeps its row, and a host with no fresh reading leaves the area unknown.'],
    stat: ['siren', '<b>The services you depend on.</b> One row per line of Settings\' status services list, read every 5 minutes: degraded is caution, an outage a warning. A status read over 15 minutes ago, or not read, is unknown. Each service\'s providers flag their row in the Usage dropdown beside Read again.'],
  };
  // The annunciator holds 2 to 8 lamps (the design's rule). Services (sd:3707) and Containers (sd:5840) are further areas past a full strip: no lamp, their chip and section only
  // (design.md, lamp: false).
  // Service status (pack sd:9260) is one more: its view's rail count and the rail badge carry it.
  const NO_LAMP = new Set(['svc', 'ctr', 'stat']);
  const I = n => html`<svg class="i" aria-hidden="true"><use href="#i-${n}"/></svg>`;
  const $ = id => document.getElementById(id);
  // The views, for the shell's view switch: each panel is #view-<id> in the page's document. `areas` is this script's own: the
  // view an area's lamp or an ?area= value opens. health_screen.VIEWS is the same list.
  // sd:15977: a page's scripts share it. Each adds the views whose panel the document holds, and the first one to declare a
  // view owns the badge and the head's count. While another script's view shows, VIEW is null and this one draws nothing.
  const OWNER = !window.PAGE_VIEWS;
  window.PAGE_VIEWS = (window.PAGE_VIEWS || []).concat([{ id: 'checkouts', label: 'Checkouts', api: '/api/health/checkouts', areas: ['wt', 'br', 'gone'] },
    { id: 'jobs', label: 'Schedules', key: 's', api: '/api/jobs/schedules', areas: ['cred'] },
    { id: 'status', label: 'Services', key: 's', api: '/api/machines/status', areas: ['stat'] },
    { id: 'machine', label: 'This machine', key: 't', api: '/api/machines/machine', areas: ['disk', 'svc', 'ports', 'ctr', 'doc', 'aws'] },
  // sd:15784: a view is on the page that holds its panel. Jobs holds Schedules, Machines This machine and Services; Checkouts
  // is the GitHub plugin's page (its document loads this script with the one panel).
  ].filter(v => document.getElementById(`view-${v.id}`)));
  const MINE = window.PAGE_VIEWS.filter(v => v.areas), HERE = new Set(MINE.map(v => v.id)), WHOLE = HERE.has('machine'), ELSEWHERE = { checkouts: 'Checkouts', jobs: 'Jobs' };
  // A lamp whose view is another page's opens that page; with no such page installed it is not shown.
  // sd:16360: with the Jobs plugin off no text links it.
  const JOBS = window.SHELL_PAGES ? window.SHELL_PAGES.Jobs || '' : '/jobs';
  const away = l => (!HERE.has(l.view) && window.SHELL_PAGES?.[ELSEWHERE[l.view]]) || '';
  // The shell's Shapeshift bar is the text filter (sd:5539): it matches a row's repo, path and branch in every view.
  window.PAGE_FILTER = { ...window.PAGE_FILTER, ...Object.fromEntries(MINE.map(v => [v.id, 'repo, path and branch'])) };

  let DOC = null, AREAS = [], ROWS = [], SNOOZED = [], IGNORED = [], selected = null, query = '';
  let SUMMARY = null, VIEW = null, showing = 'findings', repos = 'managed';
  const S = {}, readers = {}; // each view's last reading and its reader
  // The Machine view's chooser (sd:9757): the hub first, then each machine with a stored reading. The viewer's pick is
  // kept in localStorage; the hub is no ?host=, another machine its stored reading at /api/machines/machine?host=<name>.
  const HOST_KEY = 'health.machine';
  let host = '';
  const kept = () => { try { return localStorage.getItem(HOST_KEY) || ''; } catch (_) { return host; } };
  host = kept();
  const sourceOf = view => MINE.find(v => v.id === view).api;
  // sd:16361: Machines' badge is remembered by its own address, so while that page is served its address is the one read here.
  const SUMMARY_AT = window.SHELL_PAGES?.Machines ? '/api/machines/summary' : '/api/health/summary';
  const machineSource = () => host ? `/api/machines/machine?host=${encodeURIComponent(host)}` : '/api/machines/machine';
  function chooseHost(value) {
    const hub = S.machine?.DOC?.machines?.hub;
    host = value === hub ? '' : value;
    try { localStorage.setItem(HOST_KEY, host); } catch (_) { /* blocked: the choice lasts this page */ }
    selected = null;
    return load();
  }
  function chooser() {
    const m = DOC?.machines; if (!m || VIEW !== 'machine') return '';
    // sd:11303: one machine needs no chooser and no "hub" label; a read error still shows.
    if (m.hosts.length < 2 && !DOC.host) return m.error ? html`<p class="counts machine-pick">${m.error}</p>` : '';
    const shown = DOC.host || m.hub;
    return html`<p class="counts machine-pick"><label>Machine <select id="machine-host">${m.hosts.map(h => html`<option value="${h}"${h === shown ? html` selected` : ''}>${h === m.hub ? `${h} · hub` : h}</option>`)}</select></label>${
      DOC.host ? html` · Readings of ${DOC.host}, as its own job stored them` : ''}${m.error ? html` · ${m.error}` : ''}</p>`;
  }
  const F = { state: new Set(), area: new Set() };
  const byId = id => ROWS.find(r => r.id === id);
  const rowEls = () => document.querySelectorAll(`#body-${VIEW} .ledger tbody tr[data-id]`); // the shown view's; none for another script's
  // Show: the areas' rows, or the ignored ones. State does the rest: it starts on the states that want something
  // (PROBLEMS) and Clear all returns it there, the page's home; with no State pressed every row shows (sd:7207).
  const QUIET = new Set(['ok', 'queued']);
  const PROBLEMS = STATES.filter(s => !QUIET.has(s));
  const atStart = () => F.state.size === PROBLEMS.length && PROBLEMS.every(s => F.state.has(s));
  // Repos: a row of a registered repository carries managed (health_screen._tag_managed); Managed hides the others. A row of no repo stays.
  const scoped = r => repos === 'all' || r.managed !== false;
  // An ok or queued row counts as the area's only while its State is pressed or none is: the tally and the quiet line read it.
  const drawn = r => scoped(r) && (!QUIET.has(r.state) || !F.state.size || F.state.has(r.state));
  const listed = () => (showing === 'ignored' ? IGNORED : ROWS).filter(scoped);
  const viewOf = area => MINE.find(v => v.areas.includes(area))?.id;

  // A clock time in the viewer's zone, with its label: Thu 14:05 and the local zone's abbreviation.
  const zoned = iso => new Date(iso).toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit', timeZoneName: 'short' });
  const clockCell = iso => html`<time datetime="${iso}">${zoned(iso)}</time>`;
  // The design's size wording, from a count of KiB.
  const size = kb => kb >= 1024 ** 3 ? `${(kb / 1024 ** 3).toFixed(2)} TiB` : kb >= 1024 ** 2 ? `${(kb / 1024 ** 2).toFixed(1)} GiB` : `${Math.round(kb / 1024)} MiB`;
  // A lamp's value is the summary's phrases (health_screen._lamp): `b` bold, then `t`.
  const lampValue = l => l.value.map((v, i) => html`${i ? ' · ' : ''}<span class="ph">${v.b ? html`<b>${v.b}</b> ` : ''}${v.t}</span>`);

  // The box says "repo, path, branch": a path can sit only in a row's facts (a checkout) or its list (registered worktrees).
  const text = r => [r.what, r.detail, r.kind, ...Object.values(r.facts || {}), ...(r.list || []).map(x => x.text ?? x)].join(' ').toLowerCase();
  const passes = r => drawn(r) && (!F.state.size || F.state.has(r.state)) && (!F.area.size || F.area.has(r.area))
    && (!query || text(r).includes(query));
  const filtering = () => !!(!atStart() || F.area.size || query);
  const quiet = a => a.rows.filter(r => scoped(r) && !drawn(r)).length;
  // An area stays on the page while it has a row the filters pass, or while State is at its start or empty and only the
  // Area filter names it: a lamp for an area with no reader then shows what that area does not read.
  const areaShown = a => a.rows.some(passes) || ((!F.state.size || atStart()) && !query && (!F.area.size || F.area.has(a.id)));
  const loud = { warning: 0, caution: 1, unknown: 2 };

  // The summary's lamps, with a chosen machine's own in place of the hub's Disk and Services (review round 6).
  const ownLamps = () => S.machine?.DOC?.host && S.machine.DOC.lamps;
  const lampsNow = () => {
    const L = SUMMARY ? SUMMARY.lamps : [], own = ownLamps();
    return (own ? L.map(l => own.find(o => o.id === l.id) || l) : L).filter(l => HERE.has(l.view) || (WHOLE && away(l)));
  };
  // The strip is #annunciator, or #annunciator-health on a page whose other views have strips of their own.
  const strip = () => $('annunciator-health') || $('annunciator');
  // Every area's lamp, from the summary: pressing one opens its view with its area alone, or toggles it in this view.
  function lamps() {
    const L = lampsNow();
    put(strip(), cells([...L.filter(l => !NO_LAMP.has(l.id)).map(l => ({ button: true, state: l.state, pressed: F.area.has(l.id),
      attrs: html` data-area="${l.id}"`, label: l.name, mark: I(LOOK[l.id]?.[0] || 'circle-help'), val: lampValue(l),
      sr: `state ${l.state} · ${l.view === VIEW ? `shows only ${l.name} rows` : `opens ${MINE.find(v => v.id === l.view)?.label || ELSEWHERE[l.view]}`}` }))]));
  }

  // ---------- Views ----------
  // The shell draws the switch from PAGE_VIEWS (shell.js, view:start); onView reads a view on its first shell:view.
  const hashView = () => (/(?:^#|&)view=([a-z0-9-]+)/.exec(location.hash || '') || [])[1];
  // A view's reading becomes the page's rows; an unread view has none.
  function use(id) {
    ({ DOC, AREAS, ROWS, SNOOZED, IGNORED, CRON } = S[id] || { DOC: null, AREAS: [], ROWS: [], SNOOZED: [], IGNORED: [], CRON: [] });
    if (DOC) document.body.dataset.observed = DOC.read; else delete document.body.dataset.observed;
  }
  // A view opens with its own rows, keeping only the Area values it holds; the first time, its reader starts.
  // The Machine view's jobs and agents (sd:11202, Management > Machine until then): sd_tile.py toolbox, this Mac's alone,
  // so a satellite's stored reading leaves it out. Read when the view first opens and on Read again.
  let TOOLBOX = null;
  const readToolbox = () => shell.getJSON('/api/machines/toolbox').then(d => { TOOLBOX = d; }, e => { TOOLBOX = { error: e.message }; })
    .then(() => { if (VIEW === 'machine') apply(); });
  const toolbox = () => VIEW !== 'machine' || DOC?.host ? '' : html`<section class="area" id="toolbox" aria-labelledby="h-toolbox">
    <div class="sec-head"><h2 id="h-toolbox">${I('monitor')}Jobs and agents</h2><p class="tally">This Mac's other agents and setup drift${JOBS ? html` · its scheduled jobs are in <a href="${JOBS}#view=jobs">Jobs &gt; Schedules</a>` : ''}</p></div>
    ${!TOOLBOX ? html`<p class="why">Reading the jobs and agents…</p>` : TOOLBOX.sections ? tile(TOOLBOX)
      : html`<p class="unread"><b>Not read:</b> ${TOOLBOX.error || 'the answer had no sections'}</p>`}</section>`;

  // ---------- Schedules (sd:11304; Management > Schedules until then) ----------
  // The Jobs view's document carries `schedules`: the launchd calendar jobs (management_screen.scheduled_jobs), or the
  // reason they were not read, which shows in place of the table, never as an empty one. Failed first, then by next run.
  const cronOf = doc => (doc?.schedules?.jobs || []).map(j => ({ ...j, next: nextRun(j.schedule), rank: jobState(j) }))
    .sort((a, b) => (RANK[a.rank] - RANK[b.rank]) || a.next.localeCompare(b.next) || a.name.localeCompare(b.name));
  let CRON = [];
  const cronBy = id => typeof id === 'string' && id.startsWith('cron:') ? CRON.find(c => `cron:${c.name}` === id) : null;
  // A job's last run is the cron-jobs wrapper's stamp, logs/.<job>.stamp (sd:2210); launchd keeps no run time. A stamp
  // with no end is a run in progress when launchd says running, and a run no trap saw end when it does not.
  const runOf = c => c.last_run || { state: 'unread', reason: 'not read' };
  function lastCell(c) {
    const r = runOf(c);
    if (r.state === 'finished') return html`<time class="rel" datetime="${r.ended}"></time>${r.exit ? ` · exit ${r.exit}` : ''}`;
    if (r.state === 'open') return c.state === 'running' ? html`<span class="g-queued" aria-hidden="true">◌</span> since <time class="rel" datetime="${r.started}"></time>`
      : html`<span class="g-caution" aria-hidden="true">▲</span> no end · <time class="rel" datetime="${r.started}"></time>`;
    return html`<span class="g-unknown" aria-hidden="true">▨</span> ${r.state === 'none' ? 'not stamped' : 'unread'}`;
  }
  function lastDetail(c) {
    const r = runOf(c);
    if (r.state === 'finished') return html`started <time class="rel" datetime="${r.started}" data-long></time> · ended <time class="rel" datetime="${r.ended}" data-long></time> · exit ${r.exit}`;
    if (r.state === 'open') return html`${c.state === 'running' ? 'running since' : 'no end recorded; started'} <time class="rel" datetime="${r.started}" data-long></time>`;
    return html`<span class="g-unknown" aria-hidden="true">▨</span> ${r.reason}`;
  }
  const requestDetail = r => r ? `${r.action} · ${r.status}${r.who ? ` · ${r.who}` : ''}${r.at ? ` · ${r.at}` : ''}${r.message ? ` · ${r.message}` : ''}` : 'none recorded';
  // The job's log (sd:3388): one that was not read is unknown with its reason, never an empty log.
  function logDetail(c) {
    const g = c.log, file = `${c.logs}/${c.name}.log`;
    if (!g || g.state === 'unread') return html`<h3>Log</h3><p class="unread"><b>Not read:</b> ${g ? g.reason : 'this reading carries no log'} · <span class="mono">${file}</span></p>`;
    if (g.state === 'none') return html`<h3>Log</h3><p class="why">${g.reason}.</p>`;
    return html`<h3>Log</h3><p class="why">${g.cut ? `The last ${plural(g.text.split('\n').filter(Boolean).length, 'line')} of ` : ''}<span class="mono">${file}</span>${g.written ? html`, last written <time class="rel" datetime="${g.written}" data-long></time>` : ''}.</p>
      ${g.text ? html`<pre class="code" tabindex="0" aria-label="${c.name} log">${g.text}</pre>` : html`<p class="empty">The log is empty.</p>`}`;
  }
  // The routine panel (sd:11887): a job whose prompt names a sys.routine row shows that row's body as stored, the text
  // the run reads, and each body an edit replaced, newest first. Edit routine is a command on the job (below). A
  // routine the read could not find says why; a job that names none shows no section.
  const routineHelp = r => `The prompt this job runs, from sd:${r.item}. It runs as stored; Edit routine changes it, and keeps the old text below.`;
  function routineDetail(c) {
    const r = c.routine; if (!r) return '';
    if (r.error) return html`<h3>Routine</h3><p class="unread"><b>Routine not read:</b> ${r.error}</p>`;
    return html`<h3>Routine</h3><p class="tally"><span class="mono">${r.name}</span><span>stage ${r.stage}</span><a href="${shell.itemHref(r.item)}">sd:${String(r.item)}</a></p>
      <p class="why">${routineHelp(r)}</p>${r.stage === 'paused' ? html`<p class="why"><b>Paused:</b> each scheduled run of this job skips, and its log says so, until Resume routine.</p>` : ''}
      ${r.body ? html`<pre class="code prompt" tabindex="0" aria-label="${r.name} routine">\n${r.body}</pre>` : html`<p class="empty">The routine's body is empty.</p>`}
      <h3>Routine history</h3>${r.history.length ? html`<ul class="list">${r.history.map(h => html`<li><details><summary><time class="rel" datetime="${h.at}" data-long></time> · replaced by ${h.who}</summary><pre class="code prompt">\n${h.body}</pre></details></li>`)}</ul>`
        : html`<p class="why">No edit yet: an edit here keeps the text it replaced.</p>`}`;
  }
  const SCHED_HELP ='<b>Scheduled jobs,</b> failed first, then by next run. Last 7 days has one mark per local day, read from the job\'s log: a day its calendar leaves out is not scheduled. Last run is when each run started and ended, and how it exited. Times use this browser\'s clock; the jobs use the Mac\'s.';
  // Each job's last seven local days (moved from Reports' run cadence table, sd:11304): report-details.js's marks, so a day
  // reads as it does on Reports and in a report's Details.
  const RD = window.reportDetails;
  const days = c => { const s = DOC.schedules || {}, M = { cad: s.cadence || {}, days: s.days || [] };
    return M.days.map(d => { const [st, g, t] = RD.mark(M, c.name, d); return { d, st, g, t }; }); };
  const daysCell = c => html`${days(c).map(x => html`<span title="${x.d}: ${x.t}"><span class="${RD.glyphClass(x.st)}" aria-hidden="true">${x.g}</span><span class="sr">${x.d}: ${x.t}</span></span>`)}`;
  function schedules() {
    if (VIEW !== 'jobs' || !DOC) return '';
    const s = DOC.schedules || { jobs: null, error: 'this reading carries no jobs' };
    const rows = CRON.filter(c => !query || c.name.toLowerCase().includes(query));
    const failed = CRON.filter(c => c.rank === 'warning').length;
    return html`<section class="area" id="schedules" aria-labelledby="sch-h">
    <div class="sec-head"><h2 id="sch-h">${I('calendar-clock')}Schedules<button class="help" type="button" aria-label="Help: Schedules" data-help="${SCHED_HELP}">${I('circle-help')}</button></h2>
      ${s.jobs ? html`<p class="tally">${rows.length < CRON.length ? html`<span>${shell.list.count(rows.length, CRON.length, 'job')}</span>` : ''}<span class="g-warning">${GLYPH.warning} ${failed} failed</span><span class="g-ok">${GLYPH.ok} ${CRON.length - failed} not failed</span><span>launchd · read <time class="rel" datetime="${DOC.read}"></time></span></p>` : ''}</div>
    ${s.jobs && !s.cadence ? html`<p class="unread"><b>Runs not read:</b> ${s.cadence_error || 'this reading carries no job runs'}</p>` : ''}
    ${!s.jobs ? html`<p class="unread"><b>Not read:</b> ${s.error || 'the jobs could not be read'}</p>`
      : rows.length ? html`<table class="ledger" aria-labelledby="sch-h" data-tfilter="page" data-toolbar="toolbar">
        <thead><tr><th scope="col"><span class="sr">State</span></th><th scope="col">Job</th><th scope="col">Schedule</th><th scope="col">State</th><th scope="col">Last 7 days</th><th scope="col">Last run</th><th scope="col">Next run</th><th scope="col" class="num">Exit</th><th scope="col">Fix</th></tr></thead>
        <tbody>${rows.map((c, i) => html`<tr data-id="cron:${c.name}" aria-selected="${`cron:${c.name}` === selected ? 'true' : 'false'}"${i && rows[i - 1].rank !== c.rank ? html` class="band-start"` : ''}>
          <td class="g g-${c.rank}"><span aria-hidden="true">${GLYPH[c.rank]}</span><span class="sr">${c.rank}</span></td>
          <td class="what"><button type="button">${c.name}</button></td><td class="d mono">${human(c.schedule)}</td><td class="d mono">${c.state}</td>
          <td class="d mono">${daysCell(c)}</td><td class="d mono">${lastCell(c)}</td><td class="d mono"><time class="rel" datetime="${c.next}" data-future data-empty="never"></time></td>
          <td class="d num">${c.last_signal != null ? `sig ${c.last_signal}` : c.last_exit ?? '—'}</td>
          <td class="fix">${shell.commands.rowActions(`cron:${c.name}`)}</td></tr>`)}</tbody></table>`
      : html`<p class="quiet">${CRON.length ? 'No job matches the filter.' : 'No launchd calendar job is installed.'}</p>`}
    </section>`;
  }
  function showJob(c) {
    const id = `cron:${c.name}`;
    put($('details'), html`<p class="kind"><span class="g-${c.rank}" aria-hidden="true">${GLYPH[c.rank]}</span> Schedule · ${c.state}</p><h2>${c.name}</h2>${c.about ? html`<p class="why">${c.about}</p>` : ''}
      <dl><dt>Service</dt><dd>${c.service || '—'}</dd><dt>Schedule</dt><dd>${human(c.schedule)}</dd><dt>Next run</dt><dd><time class="rel" datetime="${c.next}" data-future data-long data-empty="never"></time></dd>
      <dt>Last exit</dt><dd>${c.last_signal != null ? `signal ${c.last_signal}` : c.last_exit ?? 'not run since load'}${c.last_exit === 127 ? ' · command not found' : ''}</dd>
      <dt>Last run</dt><dd>${lastDetail(c)}</dd><dt>Run stamp</dt><dd class="mono">${c.logs}/.${c.name}.stamp</dd><dt>Last request</dt><dd>${requestDetail(c.last_request)}</dd></dl>
      <h3>Last 7 days</h3><p class="tally">${days(c).map(x => html`<span title="${x.d}: ${x.t}"><span class="${RD.glyphClass(x.st)}" aria-hidden="true">${x.g}</span> ${RD.dayName(x.d)}<span class="sr"> ${x.t}</span></span>`)}</p>
      <p><a href="/jobs?job=${encodeURIComponent(c.name)}#view=reports">Reports from ${c.name}</a></p>
      ${c.last_exit === 127 ? html`<p class="why">Exit 127: the shell could not find the command. A retry fails the same way until the path is fixed.</p>` : ''}
      <h3>Fix</h3>${shell.commands.bar(id)}${routineDetail(c)}${logDetail(c)}`);
    shell.commands.select(id);
    shell.suggest([`Why did ${c.name} exit ${c.last_exit ?? 0}?`, `What does ${c.name} do and who reads its output?`, 'Which schedules overlap tonight?']);
  }

  let left = false; // another script's view showed since: it holds the address, the clock and Details
  function onView({ id, first }) {
    if (!HERE.has(id)) { VIEW = null; left = true; return; }
    window.PAGE_LIST = LISTED; window.PAGE_AGAIN = AGAIN;
    VIEW = id; use(id);
    const keep = MINE.find(v => v.id === id).areas;
    [...F.area].forEach(a => { if (!keep.includes(a)) F.area.delete(a); });
    lamps(); window.snooze.draw($('snoozed'), SNOOZED); apply();
    const back = left; left = false;
    if (back) show(selected);
    if (!started && !OWNER) readSummary();
    // Overview's Details keep a machine for this view and open it (management.js).
    if (id === 'machine' && host !== kept()) { host = kept(); selected = null; if (!first) load(); }
    else if (back && !first) load(); // a write or an Undo on the other script's view may have changed these rows
    if (first) { readers[id] = shell.read(spec(id)); load(!started); started = true; }
  }

  // sd:5504: Activity's bar (shell.list.fbar), as on Reports: Show and State as segments with their counts, Area as a pick
  // (a lamp presses it too), the picked areas and the query as tokens, then Clear all. An area's title line counts its rows
  // while a filter hides some of them (sd:5281).
  function filters() {
    const L = listed(), list = shell.list, n = f => L.filter(f).length;
    const mine = ROWS.filter(scoped), shows = [['findings', mine.filter(r => !QUIET.has(r.state)).length], ['ignored', IGNORED.filter(scoped).length]];
    const tagged = ROWS.filter(r => 'managed' in r);
    return html`<div class="filters toolbar-2">${list.fbar(html`${list.fseg('show', 'Show', shows.map(([v, c]) => ({ v, pressed: showing === v, label: html`${v} <span class="n">${String(c)}</span>` })))}${
      tagged.length ? list.fseg('repos', 'Repos', [['managed', tagged.filter(r => r.managed).length], ['all', tagged.length]].map(([v, c]) => ({ v, pressed: repos === v, label: html`${v} <span class="n">${String(c)}</span>` }))) : ''}${
      list.fseg('state', 'State', STATES.filter(s => F.state.has(s) || L.some(r => r.state === s)).map(s => { const c = n(r => r.state === s);
        return { v: s, pressed: F.state.has(s), title: `${s}: ${c}`, label: html`<span class="g-${s}" aria-hidden="true">${GLYPH[s]}</span><span class="n">${String(c)}</span><span class="sr"> ${s}</span>` }; }))}${
      AREAS.length > 1 ? list.pick('area', 'Area', AREAS.map(a => [a.id, a.name, n(r => r.area === a.id)]), F.area, { multi: true }) : ''}${
      [...F.area].map(a => list.tok('area', a, AREAS.find(x => x.id === a)?.name || a))}${query ? list.tok('q', '', `“${query}”`) : ''}`, { clear: filtering() })}</div>`;
  }

  function areas() {
    const count = (a, s) => a.rows.filter(r => r.state === s && scoped(r)).length;
    return html`${AREAS.filter(areaShown).map(a => { const rows = a.rows.filter(passes); return html`<section class="area" id="a-${a.id}" aria-labelledby="h-${a.id}">
      <div class="sec-head"><h2 id="h-${a.id}">${I(LOOK[a.id]?.[0] || 'circle-help')}${a.name}<button class="help" type="button" aria-label="Help: ${a.name}" data-help="${LOOK[a.id]?.[1] || ''}">${I('circle-help')}</button></h2>
        <p class="tally">${rows.length < a.rows.filter(drawn).length ? html`<span>${shell.list.count(rows.length, a.rows.filter(drawn).length, 'row')}</span>` : ''}${a.read && !a.error ? STATES.filter(s => count(a, s)).map(s => html`<span class="g-${s}">${GLYPH[s]} ${count(a, s)} ${s}</span>`) : html`<span class="g-unknown">${GLYPH.unknown} not read</span>`}${a.at ? html`<span>read <time class="rel" datetime="${a.at}"></time></span>` : ''}</p></div>
      ${!a.read ? html`<p class="unread"><b>No reader yet.</b> The dashboard has no collector for this area, so nothing here is known: ${a.missing.join(', ')}.</p>`
        : a.error ? html`<p class="unread"><b>Not read:</b> ${a.error}</p>`
        : a.missing.length ? html`<p class="unread"><b>Not read here:</b> ${a.missing.join(', ')}.</p>` : ''}
      ${a.stale ? html`<p class="unread"><b>Not re-read:</b> ${a.stale}</p>` : ''}
      ${a.read && !a.error ? pre(a) : ''}
      ${rows.length ? html`<table class="ledger" aria-labelledby="h-${a.id}" data-tfilter="page" data-toolbar="toolbar">
        <thead><tr><th scope="col"><span class="sr">State</span></th><th scope="col">Finding</th><th scope="col">Fix</th></tr></thead>
        <tbody>${rows.map((r, i) => html`<tr data-id="${r.id}" aria-selected="${r.id === selected ? 'true' : 'false'}"${i > 0 && rows[i - 1].state !== r.state ? html` class="band-start"` : ''}>
          <td class="g g-${r.state}"><span aria-hidden="true">${GLYPH[r.state]}</span><span class="sr">${r.state}</span></td>
          <td class="what"><button type="button">${r.what}</button><span class="detail">${r.detail}${r.read_at ? html` · read ${clockCell(r.read_at)}` : ''}</span></td>
          <td class="fix">${shell.commands.rowActions(r.id)}</td></tr>`)}</tbody></table>` : ''}
      ${a.read && !a.error && quiet(a) && !filtering() ? html`<p class="quiet">${rows.length ? '' : 'Nothing wants you here. '}${plural(quiet(a), 'ok or queued row')} not shown: press ok or queued in State to list ${quiet(a) === 1 ? 'it' : 'them'}.</p>` : ''}
      ${a.id === 'wt' ? trees(a) : ''}
    </section>`; })}`;
  }
  // Each registered worktree (sd:15783; Management > Sessions until then, pack sd:7517), abandoned first as the fleet lists
  // them: the Worktrees area's `extra.worktrees`. An unreadable registration is neither abandoned nor live.
  const TREE = { abandoned: ['caution', 'abandoned'], unknown: ['unknown', 'unreadable'], live: ['ok', 'live'] };
  function trees(a) {
    const T = a.extra?.worktrees || []; if (!T.length) return '';
    const counts = Object.entries(TREE).map(([s, [, word]]) => [T.filter(t => t.state === s).length, word]).filter(([n]) => n);
    return html`<h3 id="h-trees">Each worktree</h3><p class="tally"><span>${plural(T.length, 'worktree')}</span>${counts.map(([n, word]) => html`<span>${`${n} ${word}`}</span>`)}</p>
      <table class="ledger" aria-labelledby="h-trees"><thead><tr><th scope="col"><span class="sr">State</span></th><th scope="col">Worktree</th><th scope="col">Repository</th><th scope="col">Branch</th><th scope="col">Path</th></tr></thead>
      <tbody>${T.map(t => { const st = TREE[t.state]?.[0] || 'unknown'; return html`<tr><td class="g g-${st}"><span aria-hidden="true">${GLYPH[st]}</span><span class="sr">${t.state}</span></td><td class="what">${t.name}</td><td class="d mono">${t.repo}</td><td class="d mono">${t.branch || '—'}</td><td class="d mono">${t.path || '(unreadable registration)'}</td></tr>`; })}</tbody></table>`;
  }

  // Show ignored (sd:5470): the rows Ignore hid, which the filters narrow, in place of the areas. A row here has no Details,
  // only Unignore, so it carries no data-id and the selection passes it by.
  function ignored() {
    const rows = IGNORED.filter(passes), name = id => AREAS.find(a => a.id === id)?.name;
    return html`<section class="area" aria-labelledby="h-ignored"><div class="sec-head"><h2 id="h-ignored">${I('eye-off')}Ignored</h2>${rows.length < IGNORED.length ? html`<p class="tally">${shell.list.count(rows.length, IGNORED.length, 'row')}</p>` : ''}</div>
      ${rows.length ? html`<table class="ledger" aria-labelledby="h-ignored" data-tfilter="page" data-toolbar="toolbar"><thead><tr><th scope="col"><span class="sr">State</span></th><th scope="col">Finding</th><th scope="col">Unignore</th></tr></thead>
        <tbody>${rows.map(r => html`<tr><td class="g g-${r.state}"><span aria-hidden="true">${GLYPH[r.state]}</span><span class="sr">${r.state}</span></td>
          <td class="what">${r.what}<span class="detail">${name(r.area)} · ${r.detail}</span></td>
          <td class="fix">${shell.commands.rowActions(`ignored:${r.id}`)}</td></tr>`)}</tbody></table>`
        : html`<p class="quiet">${IGNORED.length ? 'No ignored row matches the filter.' : 'No row here is ignored. Ignore on a row hides it until its problem changes.'}</p>`}
    </section>`;
  }

  // What an area draws above its ledger: v1's counts line and warnings.
  const warn = w => html`<p class="warn" role="status"><span class="g-unknown" aria-hidden="true">${GLYPH.unknown}</span> ${w}</p>`;
  function pre(a) {
    const x = a.extra || {};
    if (a.id === 'disk') return x.volumes?.length ? html`<div class="bars" role="group" aria-label="Volume use: ${x.volumes.map(v => `${v.name} ${v.capacity}%`).join(', ')}">${x.volumes.map(v => html`<span class="name" title="${v.mount}">${v.name}</span><svg aria-hidden="true"><rect class="track" x="0.5" y="0.5" width="99%" height="11" rx="2"/><rect class="fill" x="0.5" y="0.5" width="${(v.used_kb / v.size_kb * 100 || 0).toFixed(1)}%" height="11" rx="2"/></svg><span class="v">${v.capacity}% · ${size(v.avail_kb)} free</span>`)}</div>` : '';
    // Clean all safe (sd:5105) heads Checkouts: one button for every cleanup row there whose own command would run.
    if (a.id === 'wt') return html`<p class="counts">${plural(safe().length, 'cleanup')} ready in Checkouts · ${shell.commands.rowActions('cleanup:safe')}</p>`;
    // Service status (pack sd:9260): its counts, and Settings' status services list for add and remove.
    if (a.id === 'stat') return html`<p class="counts">${plural(Object.values(x.counts || {}).reduce((n, c) => n + c, 0), 'service')} · ${['outage', 'degraded', 'unknown', 'ok'].map(s => `${x.counts?.[s] || 0} ${s}`).join(' · ')} · <a href="${x.settings}">Add or remove services in Settings</a></p>`;
    if (a.id === 'ctr') return html`<p class="counts">${plural(x.running, 'container')} running · ${x.holding} mount a checkout under ${x.root}</p>`;
    if (a.id === 'ports') return html`<p class="counts">${x.counts.configured} configured ports · ${x.counts.listening} listening · ${x.counts.unknown} unknown</p>${x.warnings.map(warn)}`;
    return '';
  }

  function show(id) {
    const job = cronBy(id); if (job) return showJob(job);
    const r = byId(id); if (!r) return;
    const a = AREAS.find(x => x.id === r.area);
    put($('details'), html`<p class="kind"><span class="g-${r.state}" aria-hidden="true">${GLYPH[r.state]}</span> ${r.kind} · ${r.state}</p>
      <h2>${r.what}</h2>
      <dl>${Object.entries(r.facts || {}).map(([k, v]) => html`<dt>${k}</dt><dd>${v}</dd>`)}<dt>Source</dt><dd>${a.source}</dd><dt>Read</dt><dd>${r.read_at ? html`${clockCell(r.read_at)} · <time class="rel" datetime="${r.read_at}"></time>` : html`<time class="rel" data-long datetime="${a.at || DOC.read}"></time>`}</dd></dl>
      ${r.type === 'service status' && r.url ? html`<p><a class="ext" href="${r.url}" target="_blank" rel="noopener noreferrer">Status page${I('arrow-up-right')}</a></p>` : ''}
      ${r.list?.length ? html`<h3>${r.list_head || 'Rows behind it'}</h3><ul class="list">${r.list.map(x => html`<li>${x.href ? html`<a class="ext" href="${x.href}" target="_blank" rel="noopener noreferrer">${x.text}${I('arrow-up-right')}</a>` : x.text ?? x}</li>`)}</ul>` : ''}
      <h3>Fix</h3>${shell.commands.bar(r.id)}
      ${r.note ? html`<p class="why">${r.note}</p>` : ''}`);
    shell.commands.select(r.id);
    shell.suggest([`Why is this ${r.state}?`, 'What does the fix touch?', 'Which row should I fix first?']);
  }
  function select(id, open) {
    selected = id;
    rowEls().forEach(tr => tr.setAttribute('aria-selected', tr.dataset.id === id ? 'true' : 'false'));
    show(id);
    if (open) shell.openPane('tab-details');
  }

  function writeURL() {
    const q = new URLSearchParams();
    if (!atStart()) q.set('state', [...F.state].join(','));
    if (F.area.size) q.set('area', [...F.area].join(','));
    if (query) q.set('q', query);
    if (showing !== 'findings') q.set('show', showing);
    if (repos !== 'managed') q.set('repos', repos);
    shell.url(q); // the shell keeps ?row=
  }
  // The open view's panel: its filters, the filter note and its areas. Another view's panel keeps what it last drew.
  function apply() {
    if (!VIEW) return;
    put($(`body-${VIEW}`), html`${chooser()}${DOC ? filters() : ''}${DOC && showing === 'ignored' ? ignored() : html`${areas()}${toolbox()}${schedules()}`}`);
    // The selection is always a row the viewer can see: the first visible one, or none with the reason.
    // sd:9312: S[VIEW] is undefined until the view's first read settles, null after a failed one.
    shell.reconcile({ rows: rowEls(), current: selected, select: id => select(id, false),
      // Only where one stands: with none yet, a null would drop a link's ?row= before the first read.
      clear: () => { selected = null; if (shell.commands.selected?.()) shell.commands.select(null); put($('details'), html`<p class="why">${!DOC ? (S[VIEW] === undefined ? 'Nothing is selected: the view is still being read.' : 'Nothing is selected: the view could not be read.') : showing === 'ignored' ? 'Nothing is selected: an ignored row has Unignore only. Show findings to pick a row.' : !ROWS.some(scoped) ? (ROWS.length ? 'Nothing is selected: every row here is of a repo that is not managed. Repos all lists them.' : 'Nothing is selected: no area raised a row.') : filtering() ? 'No row matches the filter, so nothing is selected.' : 'Nothing is selected: no row here wants you. Press ok or queued in State to list those rows.'}</p>`); } });
    writeURL();
  }
  // Clear all returns State to its start, the problem states, not to no State pressed: the page's home is what wants you.
  function clearFilters() { const had = filtering(); F.state = new Set(PROBLEMS); F.area.clear(); query = ''; shell.filter(''); lamps(); apply(); return had; }

  // The owner's alone: on a page another script owns, the lamps say it.
  // The badge is the summary's (sd:3446, health_screen._attention over every area); the subhead says it in words.
  function attention() {
    if (!OWNER) return;
    window.PAGE_ATTENTION = SUMMARY && SUMMARY.attention || { state: 'unknown', n: 0, what: 'rows' };
    // A page of one view counts its own lamps: the summary's badge is every area's.
    // shortcut: the count is the loudest lamps' rows, not the summary's row walk; read the rows once the two differ.
    if (SUMMARY && !WHOLE) { const L = lampsNow(), state = ['warning', 'caution', 'unknown'].find(s => L.some(l => l.state === s)) || 'ok';
      window.PAGE_ATTENTION = { state, n: L.filter(l => l.state === state).reduce((n, l) => n + (l.n || 0), 0), what: state === 'warning' ? 'findings want you' : 'findings to watch' }; }
    shell.attention(window.PAGE_ATTENTION);
    const a = window.PAGE_ATTENTION, failed = lampsNow().filter(l => l.error).length;
    put($('subhead'), SUMMARY ? html`${a.n ? `${a.n} ${a.state} ${a.n === 1 ? 'row wants' : 'rows want'} you` : 'no row wants you'}${failed ? ` · ${plural(failed, 'area')} not read` : ''} · read <time class="rel" datetime="${SUMMARY.read}"></time>`
      : html`The summary could not be read.`);
  }
  // The summary: every lamp, the badge and each view's count of rows that want you, read at start and again after a view's
  // read. A failed one clears the strip; a view with an area not read has no count.
  let summarized = Promise.resolve();
  const readSummary = () => summarized = shell.getJSON(SUMMARY_AT).then(doc => { SUMMARY = doc; }, () => { SUMMARY = null; })
    .then(() => {
      attention(); lamps();
      // A chosen machine's tab counts its own areas alone: the view shows no other.
      MINE.forEach(v => { const L = v.id === 'machine' && ownLamps() || lampsNow().filter(l => l.view === v.id);
        shell.view.count(v.id, L.length && L.every(l => l.n != null) ? L.reduce((n, l) => n + l.n, 0) : null); });
    });

  // One reader per view (read.js, sd:2418) holds the guards: of overlapping re-reads only the newest draws, a row the read no
  // longer lists runs no command and loses its pick, and a failed read leaves no row, lamp or command from the last one.
  // Each puts and retires only its own view's rows; one for a view not open keeps its reading and draws nothing.
  // sd:15863: the page's first view read asked the summary a second time whatever it held. It is asked again only when the
  // view's answer is newer than the lamps on hand: an area read more than 5 s after its lamp, or one the summary lacks.
  const behind = () => { const d = S[VIEW]?.DOC;
    return !SUMMARY || !d || d.areas.some(a => { const l = SUMMARY.lamps.find(x => x.id === a.id);
      return !l || (a.at !== l.at && !(Date.parse(a.at) - Date.parse(l.at) <= 5000)); }); };
  let started = false;
  const load = first => Promise.all([readers[VIEW] && readers[VIEW].load(), VIEW === 'machine' && !host && readToolbox()])
    .then(() => first === true ? summarized.then(() => behind() && readSummary()) : readSummary());
  // Read again (sd:5638): the shell's head button reads the shown view and the lamps again; sd:6697
  // dropped the Observed lamp.
  window.PAGE_AGAIN = { title: 'Refresh this view and the status lights', run: load };
  const AGAIN = window.PAGE_AGAIN;
  const spec = view => ({
    source: view === 'machine' ? machineSource : sourceOf(view), what: `the ${MINE.find(v => v.id === view).label} rows`,
    // Each view's reading state sits in its own panel, and a late read of a view not open leaves the selection alone.
    slot: `state-${view}`, active: () => view === VIEW,
    adopt: doc => {
      const areas = doc.areas;
      // Each row carries its area: the filter reads r.area on a.rows as well as on ROWS (sd:3708).
      areas.forEach(a => { [...a.rows, ...a.snoozed].forEach(r => { r.area = a.id; }); a.rows.sort((x, y) => RANK[x.state] - RANK[y.state]); });
      // An ignored row (sd:5470) is a snooze with no end: Show ignored lists it, not the Snoozed list under the page.
      const hidden = areas.flatMap(a => a.snoozed), forever = r => r.until === window.snooze.FOREVER;
      const cron = cronOf(doc);
      S[view] = { DOC: doc, AREAS: areas, ROWS: areas.flatMap(a => a.rows), SNOOZED: hidden.filter(r => !forever(r)), IGNORED: hidden.filter(forever), CRON: cron };
      if (view === VIEW) use(view);
      const { ROWS: rows } = S[view], snoozed = hidden, failed = areas.filter(a => a.error || a.stale), source = view === 'machine' ? machineSource() : sourceOf(view);
      const jobs = cron.map(c => ({ id: `cron:${c.name}`, type: 'job', label: c.name, job: c.name, name: c.name, service: c.service, failed: c.rank === 'warning',
        running: c.state === 'running', pid: c.pid, exit: c.last_exit, revision: c.revision, caps: c.capabilities || {}, routine: c.routine || null }));
      return { objects: [...rows.map(r => ({ ...r, label: r.what })), ...jobs, ...snoozed.map(window.snooze.object)],
        state: failed.length ? { kind: 'partial', text: `${failed.map(a => `${a.name}: ${a.error || a.stale}`).join(' · ')}. The other areas are current.`, source }
          : doc.snooze_error ? window.snooze.unread(doc.snooze_error, source) : null };
    },
    // Nothing from the last read stays on screen: rows, lamps, the observed time and the badge.
    clear: () => { S[view] = null; if (view === VIEW) use(view); },
    draw: () => { if (view === VIEW) { lamps(); window.snooze.draw($('snoozed'), SNOOZED); } },
    current: () => view === VIEW ? selected : null,
    first: () => S[view]?.ROWS[0]?.id,
    // apply() reconciles against the rows the filters show; the new reading's Details are drawn here.
    select: id => { if (view !== VIEW) return; selected = id; apply(); if (byId(selected) || cronBy(selected)) show(selected); },
    unselect: () => { if (view !== VIEW) return; selected = null; apply(); },
  });

  // ---------- Commands (the design source's commands.md) ----------
  // Ids, labels and keys are the design's. Prune, Delete merged and Remove build output run here (sd:3393): each confirms
  // with the count and the names, then posts the row and the revision it showed; the server reads the subject again and
  // refuses a changed one. A row with `disabled` (a merged branch a worktree holds) names why git would refuse it.
  // None runs in the shell's bulk: its confirm names four rows at most, and its tally counts an unknown outcome as landed.
  // Clean all safe (sd:5105) is its own command instead: its confirm names every row, and an unknown outcome stops it.
  const copyOnly = o => `Not run here: copy the line from Details and run it in a terminal · ${o.label}`;
  // sd:5886: the read actions run on the server (run_actions.py) from the row's own id: `rs:<path>` or `vol:<mount>`.
  // None reads Health again after it: a reread draws Details anew, and Read again shows what a run changed.
  const run = (o, action, ids) => window.commands.runAction(o, action, ids);
  const pathOf = o => o.id.slice(o.id.indexOf(':') + 1), RECHECK = /^(doc|cred):/;
  const DOCTOR_FIX = window.commands.fix('doctor check', { item: o => o.filed.item.id, report: () => false,
    when: o => o.state === 'ok' ? 'a passing doctor line has nothing to fix' : true, post: (o, path) => shell.post(path, { revision: o.filed.revision }) });
  const names = xs => xs.length > 6 ? `${xs.slice(0, 6).join(', ')} and ${xs.length - 6} more` : xs.join(', ');
  // A 4xx wrote nothing (health_cleanup); a 502 or no answer may follow a step that landed, so the page reads again either way.
  const cleanup = o => shell.post('/api/health/cleanup', { row: o.id, revision: o.revision }).then(out => {
    load();
    const kept = out.refused.map(x => `${x.name} (${x.why})`);
    return `${o.label}: ${out.done.length} done${kept.length ? ` · kept ${kept.length}: ${kept.join(', ')}` : ''}`;
  }, e => {
    load();
    if (e.status >= 400 && e.status < 500) throw e;
    return `Not known what changed · ${o.label}: ${e.message}. The page was read again; check the row before you act again.`;
  });
  const revised = o => !!o.revision || 'the row carries no revision: read the page again';
  // The Checkouts cleanups by row type: when each runs, what it does in a few words, and its line. Each command's `when`
  // is its `ready`, and Clean all safe runs a row only where that answers true.
  const CLEAN = {
    'worktree registrations': { ready: o => o.unreadable ? `${plural(o.unreadable, 'registration')} of this checkout could not be read, and prune would judge them itself` : revised(o),
      what: o => `prunes ${names(o.list)}`, cli: o => `git -C ${shell.shq(o.repo_path)} worktree prune -v` },
    'merged branches': { ready: o => o.disabled || revised(o), what: o => `deletes ${names(o.branches)}`, cli: o => o.cli },
    'merged worktrees': { ready: o => revised(o) === true ? (o.removable.length ? true : 'every merged worktree has a reason to stay: Details lists each') : revised(o),
      what: o => `removes ${names(o.removable)} with their branches`, cli: o => o.cli },
  };
  const safe = () => (S.checkouts?.ROWS || []).filter(r => CLEAN[r.type]?.ready(r) === true);
  // It runs the rows its confirm listed, each with its own revision, so a read in between adds none the operator did not
  // see. A refusal (4xx) wrote nothing for that row and the run goes on; an unknown outcome stops it there.
  const cleanAll = async rows => {
    const said = [];
    for (const r of rows) {
      try {
        const out = await shell.post('/api/health/cleanup', { row: r.id, revision: r.revision });
        said.push(`${r.what}: ${out.done.length} done${out.refused.length ? `, kept ${out.refused.length}` : ''}`);
      } catch (e) {
        if (!(e.status >= 400 && e.status < 500)) {
          load();
          return `Clean all safe stopped · not known what changed · ${r.what}: ${e.message}.${said.length ? ` Before it: ${said.join(' · ')}.` : ''} The page was read again; check the rows before you act again.`;
        }
        said.push(`${r.what}: not changed (${e.message})`);
      }
    }
    load();
    return `Clean all safe · ${said.join(' · ')}`;
  };
  // A service write (sd:3707) answers the request launchd took and what it reads now; the page reads again either way.
  const service = action => o => shell.post(`/api/services/${encodeURIComponent(o.facts.Label)}/${action}`, { revision: o.revision }).then(out => {
    load();
    return `${o.facts.Label}: ${out.request.status} · ${out.request.message}`;
  }, e => {
    load();
    if (e.status >= 400 && e.status < 500) throw e;
    return `Not known what changed · ${o.facts.Label}: ${e.message}. The page was read again; check the row before you act again.`;
  });
  // A job write (sd:3388, sd:11304): its 200 carries launchctl's answer (commands.answered); a 4xx wrote nothing and says
  // why; any other failure, or no answer, may follow a request that was sent, so the page reads again and says it is not known.
  const capWhy = (o, action, fallback) => { const c = o.caps?.[action]; return !c ? fallback : c.allowed || c.reason || fallback; };
  const jobWrite = (action, verb, done) => o => shell.post(`/api/jobs/${encodeURIComponent(o.job)}/${action}`, { revision: o.revision }).then(out => {
    load();
    return window.commands.answered(out, o.job, verb, `${done} · ${o.job}`);
  }, e => {
    load();
    if (e.status >= 400 && e.status < 500) throw e;
    return `Not known whether ${o.job} was ${verb}: ${e.message}. The page was read again; check ${o.job} before you act again.`;
  });
  // A routine write (sd:11887): on only for a routine the read found. A 4xx wrote nothing and says why; any other
  // failure may follow a write that landed, so the page reads again and says it is not known.
  // A textarea turns U+0000 into U+FFFD, so an untouched confirm would post a changed body (sd:11887 review).
  // One save per routine at a time: two in flight answered out of order, and the older answer erased or overwrote the
  // newer draft (sd:11887 lane review).
  const SAVING = new Set();
  const routineFound = o => !o.routine ? 'this job\'s prompt names no routine' : o.routine.error
    || (!o.routine.revision ? 'the routine carries no revision: read the page again' : true);
  const routineReady = o => routineFound(o) !== true ? routineFound(o)
    : SAVING.has(o.routine.item) ? 'a save of this routine is still pending: wait for its answer'
    : o.routine.body.includes('\u0000') ? 'the prompt holds a NUL character, which a browser cannot edit: edit it with sd store' : true;
  // The server refuses a request past MAX_BODY bytes (server.py); the dialog refuses such a prompt first. The request is
  // JSON, counted as UTF-8 here (sd:11887 round 3).
  const MAX_BODY = 65536;
  const utf8 = s => { let n = 0; for (const ch of s) { const c = ch.codePointAt(0); n += c < 0x80 ? 1 : c < 0x800 ? 2 : c < 0x10000 ? 3 : 4; } return n; };
  const tooLarge = (r, body) => { const n = utf8(JSON.stringify({ revision: r.revision, body }));
    return n > MAX_BODY ? `the prompt makes a ${n.toLocaleString('en-US')} byte request; the limit is ${MAX_BODY}` : ''; };
  // A save the server refused, or whose outcome is not known, keeps what was typed: the next Edit routine opens on it,
  // with the reason. Nothing opens the dialog by itself: a late refusal could replace another open editor and discard
  // its text (sd:11887 lane review). A save that lands drops it.
  // Kept in localStorage, one key per routine item (a job may name another routine next): an expired session refuses
  // the save and the Health read, and the reload that recovers must not lose the text; one key each, so a tab that
  // read its drafts earlier never writes over another tab's (sd:11887 lane review).
  // This page's own keep wins over storage, a cleared one too (null): storage that refused a newer draft (its quota)
  // still held the older one, which hid the newer text and let an older save's answer drop or replace it (sd:11887
  // class pass). A draft storage refused lives in this page alone (UNSTORED), and the reload after five minutes hidden
  // discarded it: while one is held, the page asks before it unloads (the browser's own "leave this page?").
  const DRAFTS = new Map(), UNSTORED = new Set();
  // An open dialog holds typed text until it closes, so a reload then would discard it too (lead review at ef51c561).
  window.addEventListener('beforeunload', e => { if (UNSTORED.size || document.querySelector('dialog[open]')) { e.preventDefault(); e.returnValue = true; } }); // older engines read returnValue
  const draftKey = item => `health.routine-draft.${item}`;
  const draft = o => {
    const item = String(o.routine?.item);
    if (DRAFTS.has(item)) return DRAFTS.get(item) || undefined;
    try { const kept = localStorage.getItem(draftKey(item)); if (kept) return JSON.parse(kept); } catch (_) { /* blocked */ }
    return undefined;
  };
  const keep = (item, value) => {
    item = String(item);
    DRAFTS.set(item, value || null); UNSTORED.delete(item);
    try { if (value) localStorage.setItem(draftKey(item), JSON.stringify(value)); else localStorage.removeItem(draftKey(item)); }
    catch (_) { if (value) UNSTORED.add(item); /* blocked or full: the draft lasts this page */ }
    window.unsavedDraft = UNSTORED.size > 0; // the shell's hidden-tab reload waits while one is held (lane review)
  };
  const reopen = (o, body, why) => { keep(o.routine.item, { body, why }); return load(); };
  const editRoutine = (o, values) => {
    // The field is verbatim: what was typed is the body. A textarea turns CR LF and CR into LF, so the stored body is
    // compared after the same step: an untouched confirm posts nothing (sd:11887 review).
    const r = o.routine, body = values?.body ?? '';
    // A still-rendered button and the palette call run() without `when`: the save itself refuses a second (lane review).
    // The editor has closed by then, so its text is kept as the draft before the refusal (lane review).
    if (SAVING.has(r.item)) {
      const pending = 'a save of this routine is still pending: wait for its answer';
      return reopen(o, body, `Not saved: ${pending}; Edit routine opens on this text.`)
        .then(() => { throw Object.assign(new Error(pending), { status: 409 }); });
    }
    // Confirming the stored body posts nothing but is the operator's answer to a kept draft: it drops it, or the draft
    // outlived reloads and later showed over a newer stored body (sd:11887 lead review).
    if (body === r.body.replace(/\r\n?/g, '\n')) {
      keep(r.item, null);
      return Promise.reject(Object.assign(new Error('the body is the same'), { status: 400 }));
    }
    const big = tooLarge(r, body);
    if (big) return reopen(o, body, big).then(() => { throw Object.assign(new Error(big), { status: 413 }); });
    SAVING.add(r.item);
    // Kept before the request goes, so a reload while it is pending (the Reload control, a hidden-tab return) keeps
    // the text; a save that lands drops it unless another was kept meanwhile (sd:11887 lead review).
    keep(r.item, { body, why: 'Not known whether it was saved: the page closed while it was saving; check its body.' });
    const before = JSON.stringify(draft(o) ?? null);
    return shell.post(`/api/items/${encodeURIComponent(r.item)}`, { revision: r.revision, body }).finally(() => SAVING.delete(r.item)).then(() => {
      if (JSON.stringify(draft(o) ?? null) === before) keep(r.item, null); // a draft kept while it was pending stays
      load();
      return `Routine saved · ${r.name}`;
    }, e => {
      const known = e.status >= 400 && e.status < 500;
      const why = e.status === 409 ? `The stored prompt changed since you opened it (${e.message}); the page was read again: saving replaces the new text with yours.`
        : known ? `Not saved: ${e.message}.` : `Not known whether it was saved: ${e.message}; the page was read again.`;
      // A draft kept while this save was pending is newer than its body: it stays, and only the page is read again.
      const newer = JSON.stringify(draft(o) ?? null) !== before;
      return (newer ? load() : reopen(o, body, why)).then(() => {
        if (known) throw e;
        return `Not known whether ${r.name} was saved: ${e.message}. The page was read again; check its body before you edit again.`;
      });
    });
  };
  // Pause and Resume (sd:12286): one stage move on the routine row, active <-> paused, through the item stage route at the
  // revision Details showed (records.edit_row). launchd still starts the job; cron-jobs exec skips a run whose routine is
  // paused (system sd:12279). A 4xx moved nothing and says why; any other failure may follow a move that landed.
  const STAGE_OFF = { active: 'the routine is active: Pause stops its runs', paused: 'the routine is paused: Resume runs it again' };
  const stageFrom = from => o => routineFound(o) !== true ? routineFound(o)
    : o.routine.stage === from || STAGE_OFF[o.routine.stage] || `the routine's stage is ${o.routine.stage}, not ${from}`;
  const stageLine = to => o => `sd store set sys.routine ${shell.shq(o.routine?.name)} status ${to} --revision ${o.routine?.revision}`;
  const routineStage = (to, verb) => o => { const r = o.routine;
    return shell.post(`/api/items/${encodeURIComponent(r.item)}/stage`, { revision: r.revision, stage: to }).then(() => {
      load();
      return `Routine ${verb} · ${r.name}`;
    }, e => {
      load();
      if (e.status >= 400 && e.status < 500) throw e;
      return `Not known whether ${r.name} was ${verb}: ${e.message}. The page was read again; check its stage before you act again.`;
    }); };
  const statusHref = o =>(o.list || []).find(x => x.href)?.href || o.url || '';
  // A satellite's row is a stored reading: an action here would run on this hub, so its line is for that host.
  const local = o => !o.host || `read on ${o.host}: this hub would run it on itself; run the line on ${o.host}`;
  const can = action => o => local(o) !== true ? local(o)
    : revised(o) === true ? (o.can[action].allowed || o.can[action].reason) : revised(o);
  window.PAGE_COMMANDS = [...(window.PAGE_COMMANDS || []), { label: 'Read the shown view again', icon: 'rotate-ccw', run: () => window.PAGE_AGAIN.run() }];
  const LISTED = window.PAGE_LIST = { when: () => !!VIEW, rows: rowEls, current: () => selected, select: id => select(id, false), clear: () => !!VIEW && clearFilters() };

  document.addEventListener('DOMContentLoaded', () => {
    const C = shell.commands;
    C.put({ id: 'cleanup:safe', type: 'safe cleanups', label: 'Clean all safe' });
    C.register(
      // sd:5886: a doctor or credentials row runs its read and shows it in Details; every other check reads Health again.
      { id: 'check.recheck', on: 'check', label: 'Re-check', does: o => RECHECK.test(o.id) ? 'Runs this check again and shows its output in Details.' : 'Reads the view again.', key: 'e', icon: 'rotate-ccw', risk: 'safe', executes: true, primary: () => true,
        cli: o => o.cli, sends: o => RECHECK.test(o.id) ? `POST /api/actions/run {action: check.run, row: ${o.id}}` : `GET ${SUMMARY_AT}`,
        run: o => RECHECK.test(o.id) ? run(o, 'check.run', { row: o.id }) : (load(), 'Reading the view again') },
      // pack sd:6684: a doctor row runs the doctor again, and Fix files its finding in the system repo, or reuses the open item
      // with its ref, then starts a builder on it through the item's Fix (commands.js).
      { id: 'doctor check.run', on: 'doctor check', label: 'Run doctor', does: 'Runs the machine self-check and shows the result in Details.', key: 'e', icon: 'rotate-ccw', risk: 'safe', executes: true, primary: () => true,
        cli: o => o.cli, sends: o => `POST /api/actions/run {action: check.run, row: ${o.id}}`, run: o => run(o, 'check.run', { row: o.id }) },
      { ...DOCTOR_FIX, sends: o => `POST /api/items {title, body, ref: doctor:${pathOf(o)}}, then POST /api/sessions/items/<id>/fix {revision}`,
        consequence: o => `Files "${o.what}" in the system repo, or reuses the open item that has it, then opens a Claude session that fixes it (herdr).`,
        run: o => shell.post('/api/items', { title: o.what, body: `Doctor: ${o.detail}`, ref: `doctor:${pathOf(o)}` }).then(filed => DOCTOR_FIX.run({ ...o, filed })) },
      { id: 'storage folder.du', on: 'storage folder', label: 'Show biggest', does: 'Lists this folder\'s biggest entries in Details.', key: 'b', icon: 'chart-no-axes-column', risk: 'safe', executes: true, primary: () => true,
        cli: o => o.cli, sends: o => `POST /api/actions/run {action: storage.du, path: ${pathOf(o)}}`, run: o => run(o, 'storage.du', { path: pathOf(o) }), when: local },
      { id: 'build output.rm', on: 'build output', label: 'Remove build output', does: 'Deletes build output in merged, clean worktrees; this cannot be undone.', key: 'r', icon: 'folder-x', risk: 'confirm', executes: true, primary: () => true,
        when: o => revised(o) === true ? (o.remove.length ? true : 'every merged worktree has uncommitted changes: nothing is removed') : revised(o),
        cli: o => o.cli, consequence: o => `Deletes ${o.remove.length} build output folders in merged, clean worktrees: ${names(o.remove)}.`
          + (o.kept.length ? ` Keeps ${o.kept.length} with uncommitted changes: ${names(o.kept)}.` : '') + ' Each worktree is checked again first. This cannot be undone.', run: cleanup },
      // Volume rows are the build's: the design draws volumes as bars only. Its line shows the volume's use in a terminal.
      { id: 'volume.df', on: 'volume', label: 'Show use', does: 'Shows this volume\'s use in Details.', key: 'b', icon: 'gauge', risk: 'safe', executes: true, primary: () => true,
        cli: o => o.cli, sends: o => `POST /api/actions/run {action: volume.df, path: ${pathOf(o)}}`, run: o => run(o, 'volume.df', { path: pathOf(o) }), when: local },
      { id: 'worktree registrations.prune', on: 'worktree registrations', label: 'Prune registrations', does: 'Removes registrations of worktrees whose folders are gone; cannot be undone.', key: 'p', risk: 'confirm',
        executes: true, primary: () => true, cli: CLEAN['worktree registrations'].cli, when: CLEAN['worktree registrations'].ready,
        consequence: o => `Removes ${o.facts.Registered} worktree registrations whose directories are gone: ${names(o.list)}. No directory is touched.`, run: cleanup },
      { id: 'merged branches.delete', on: 'merged branches', label: 'Delete merged', does: 'Deletes local branches already merged; this cannot be undone.', key: 'd', risk: 'confirm', executes: true,
        primary: () => true, when: CLEAN['merged branches'].ready, cli: o => o.cli,
        consequence: o => `Deletes ${o.facts.Merged} local branches already in origin's default branch: ${names(o.branches)}. An unmerged branch is never deleted.`, run: cleanup },
      { id: 'merged worktrees.remove', on: 'merged worktrees', label: 'Remove merged', does: 'Removes worktrees the lane merged, with their branches; cannot be undone.', key: 'r', icon: 'folder-x', risk: 'confirm',
        executes: true, primary: () => true, when: CLEAN['merged worktrees'].ready, cli: o => o.cli,
        consequence: o => `Removes ${o.removable.length} worktrees the lane merged, with their build output, their local branch and origin's: ${names(o.removable)}.`
          + (o.kept.length ? ` Keeps ${o.kept.length}: ${names(o.kept.map(x => `${x.name} (${x.why})`))}.` : '') + ' Each is checked again first. This cannot be undone.', run: cleanup },
      { id: 'safe cleanups.clean', on: 'safe cleanups', label: 'Clean all safe', does: 'Runs every Checkouts cleanup that is ready, after listing each.', key: 'a', risk: 'confirm',
        executes: true, primary: () => true, when: () => safe().length ? true : 'no Checkouts cleanup is ready: each row says why',
        cli: () => safe().map(r => CLEAN[r.type].cli(r)).join('\n'),
        consequence: o => { o.listed = safe(); return `Runs ${plural(o.listed.length, 'cleanup')} in turn, each checked again first: ${o.listed.map(r => `${r.what} (${CLEAN[r.type].what(r)})`).join('; ')}. This cannot be undone.`; },
        run: o => cleanAll(o.listed || safe()) },
    );
    // Services (sd:3707): Restart, Start and Stop run sd services' code through Operations' route. sd_db.services protects the
    // dashboard's own service, and a restart from its page would end the request that asks, so that row is copy only.
    C.register(
      { id: 'service.restart', on: 'service', label: 'Restart', does: 'Restarts the service; open connections drop.', key: 'r', icon: 'rotate-ccw', risk: 'confirm', executes: true,
        primary: o => o.facts.State === 'running', when: can('restart'),
        cli: o => `sd services restart ${shell.shq(o.facts.Label)}`,
        consequence: o => `Stops ${o.facts.Label} and starts it again. Its open connections drop.`,
        run: service('restart') },
      { id: 'service.start', on: 'service', label: 'Start', does: 'Starts the service.', key: 's', icon: 'play', risk: 'confirm', executes: true,
        primary: o => o.facts.State !== 'running', when: can('start'),
        cli: o => `sd services start ${shell.shq(o.facts.Label)}`,
        consequence: o => `Starts ${o.facts.Label}.`,
        run: service('start') },
      // sd:11304: Stop came with the services from Management; it stays off the primary slot, as it was there.
      { id: 'service.stop', on: 'service', label: 'Stop', does: 'Stops the service; Start brings it back.', key: 'x', icon: 'square', risk: 'confirm', executes: true,
        primary: () => false, when: can('stop'),
        cli: o => `sd services stop ${shell.shq(o.facts.Label)}`,
        consequence: o => `Stops ${o.facts.Label} through launchd. Start brings it back.`,
        run: service('stop') },
      { id: 'dashboard service.kickstart', on: 'dashboard service', label: 'Kickstart', does: 'The dashboard cannot restart itself; gives you the command to run.', key: 'l', icon: 'rocket', risk: 'safe', executes: false,
        primary: () => true, cli: o => o.kickstart, run: copyOnly },
    );
    // Scheduled jobs (sd:11304, Management > Schedules until then). Run now, Show log and Print are commands.js's; Cancel is
    // `sd jobs cancel`, SIGTERM through launchd, behind a confirm that names the job, since the run stops part way.
    C.register(
      window.commands.retry({ job: o => ({ name: o.job, service: o.service, failed: o.failed, exit: o.exit, running: o.running, capability: o.caps.retry }),
        run: jobWrite('retry', 'retried', 'Run started') }),
      { id: 'jobs.cancel', on: 'job', label: 'Cancel', does: 'Stops the running job now; the stopped run cannot resume.', key: 'x', icon: 'ban', risk: 'confirm', primary: o => o.running,
        when: o => capWhy(o, 'cancel', o.running || 'not running'), cli: o => `sd jobs cancel ${o.job}`, sends: o => `launchctl kill SIGTERM ${o.service}`,
        consequence: o => `Stops ${o.job}${o.pid ? ` (PID ${o.pid})` : ''} now. The run stops part way through; its next scheduled run still starts.`,
        run: jobWrite('cancel', 'cancelled', 'Cancel sent') },
      window.commands.showLog({ job: o => ({ name: o.job }), run: o => { select(o.id, true); return `${o.job}'s log is in Details`; } }),
      window.commands.printJob({ job: o => ({ name: o.job, service: o.service, exit: o.exit }) }),
      // sd:11887: Edit routine writes the routine row's body through the item route, records.edit_row at the revision
      // Details showed, as Tasks edits a base row; the edit keeps the old body as a note, Routine history. No sd verb
      // replaces a whole body, so the line is the route. The dialog trims what was typed: a body that ended in a newline
      // keeps one, and a body that did not change posts nothing.
      { id: 'routine.edit', on: 'job', label: 'Edit routine', does: 'Opens the routine\'s prompt to edit; the old text stays in its history.', key: 'e', icon: 'pen-line', risk: 'confirm',
        executes: true, primary: () => false, when: routineReady,
        cli: o => `no sd verb: the dashboard writes sd:${o.routine?.item}'s body (records.edit_row); sd store get sys.routine ${o.routine?.name} --field body reads it`,
        sends: o => `POST /api/items/${o.routine?.item} {body, revision}`,
        fields: o => [{ name: 'body', label: `${o.routine?.name || o.job} prompt`, required: true, multiline: true, verbatim: true, rows: 16,
          value: draft(o)?.body ?? (o.routine?.body || ''), check: v => o.routine ? tooLarge(o.routine, v) : '' }],
        consequence: o => `${draft(o)?.why ? `${draft(o).why} ` : ''}Replaces the prompt ${o.job} runs from its next run on. The text it replaces stays in Routine history.`,
        run: (o, values) => editRoutine(o, values) },
      { id: 'routine.pause', on: 'job', label: 'Pause routine', does: 'Stops the routine\'s runs: each one skips until Resume.', key: 'z', icon: 'square', risk: 'confirm',
        executes: true, primary: () => false, when: stageFrom('active'), cli: stageLine('paused'),
        sends: o => `POST /api/items/${o.routine?.item}/stage {stage: paused, revision}`,
        consequence: o => `Moves ${o.routine?.name} to paused. Each run of ${o.job}, and of any job that reads ${o.routine?.name}, skips and logs "skipped: paused" until Resume; Run now skips too. A run going now finishes.`,
        run: routineStage('paused', 'paused') },
      { id: 'routine.resume', on: 'job', label: 'Resume routine', does: 'Lets the routine\'s runs carry out its prompt again.', key: 'u', icon: 'play', risk: 'confirm',
        executes: true, primary: o => o.routine?.stage === 'paused', when: stageFrom('paused'), cli: stageLine('active'),
        sends: o => `POST /api/items/${o.routine?.item}/stage {stage: active, revision}`,
        consequence: o => `Moves ${o.routine?.name} back to active: the next run of ${o.job} carries out its prompt again. Skipped runs are not made up.`,
        run: routineStage('active', 'resumed') },
    );
    // Ports are read-only: each line is copy only.
    C.register(
      { id: 'port.inspect', on: 'port', label: 'Inspect listener', does: 'Shows which program uses this port, in Details.', key: 'i', icon: 'search', risk: 'safe', primary: () => true, executes: true,
        when: o => !!o.port || 'no port configured: there is nothing to inspect', cli: o => `lsof -nP -iTCP:${o.port || '<port>'} -sTCP:LISTEN`,
        sends: o => `POST /api/actions/run {action: port.lsof, port: ${o.port}}`, run: o => run(o, 'port.lsof', { port: Number(o.port) }) },
      // sd:6722: one row's probe family only, so a Google check does not wait on claude mcp list.
      { id: 'credential.probe', on: 'credential', label: 'Probe again', does: 'Probes this credential again and shows the result in Details.', key: 'r', icon: 'rotate-ccw', risk: 'safe', primary: () => true, executes: true,
        cli: o => o.cli, sends: o => `POST /api/actions/run {action: check.run, row: ${o.id}}`, run: o => run(o, 'check.run', { row: o.id }) },
      // sd:6722, sd:6957: Sign in shows a Google or SSO login's URL in Details to copy into that account's browser profile; the
      // page opens none. Any other login starts in a herdr pane. Probe again reads the row after.
      { id: 'credential.signin', on: 'credential', label: 'Sign in', does: 'Shows this login\'s URL to copy into the right browser profile.', key: 'i', icon: 'log-in', risk: 'safe', executes: true,
        primary: o => o.state !== 'ok', when: o => !!o.signin || 'this credential has no sign-in', cli: o => o.signin || o.cli,
        sends: o => `POST /api/actions/run {action: credentials.signin, probe: ${o.id.replace(/^cred:/, '')}}`, run: o => run(o, 'credentials.signin', { probe: o.id.replace(/^cred:/, '') }) },
      // pack sd:9260: a service's first incident, else its status page, in a new tab. The list's add and remove are Settings'.
      { id: 'service status.open', on: 'service status', label: 'Open status page', does: 'Opens the open incident, or the service\'s status page, in a new tab.', key: 'o', icon: 'arrow-up-right', risk: 'safe', primary: () => true,
        executes: false, when: o => !!statusHref(o) || 'the reading names no status page', cli: o => `open ${statusHref(o) ? shell.shq(statusHref(o)) : '<url>'}`,
        run: o => { window.open(statusHref(o), '_blank', 'noopener'); return 'Opened in a new tab'; } },
      // sd:13614: the prune is a preview the operator reads first, so the page runs none; an open item withholds it.
      { id: 'missing checkout.prune', on: 'missing checkout', label: 'Prune registration', does: 'Gives the line that previews removing this repo\'s registration; its last line applies it.', key: 'p', icon: 'folder-x', risk: 'safe', executes: false,
        primary: () => true, when: o => o.disabled || true, cli: o => o.cli, run: copyOnly },
    );
    // Snooze (sd:1896) and Ignore (sd:5470) on every row type; an ok row wants nothing, so it has nothing to snooze.
    window.snooze.register(C, { page: 'health', ignore: true, reread: () => load(), off: o => o.state === 'ok' && 'an ok row has nothing to snooze',
      types: ['check', 'doctor check', 'storage folder', 'build output', 'volume', 'worktree registrations', 'unread registrations', 'merged branches', 'merged worktrees', 'missing checkout', 'port',
        'credential', 'service', 'dashboard service', 'launch agent', 'service status'] });

    // An ?area= link opens that area's view unless #view= names one. The shell's first shell:view fires after this listener.
    let u = new URLSearchParams(location.search);
    const asked = viewOf((u.get('area') || '').split(',')[0]);
    if (asked && !hashView()) { history.replaceState(null, '', `${location.pathname}${location.search}#view=${asked}`); shell.view.show(asked); }
    // The query is this script's only when the page opens on one of its views.
    if (!HERE.has(shell.view.current())) u = new URLSearchParams();
    // No ?state= is the start; an empty one is no State pressed, as is an old ?show=all link (sd:7207).
    F.state = new Set(u.get('state') !== null ? u.get('state').split(',').filter(s => STATES.includes(s)) : u.get('show') === 'all' ? [] : PROBLEMS);
    (u.get('area') || '').split(',').filter(Boolean).forEach(a => F.area.add(a));
    query = (u.get('q') || '').trim().toLowerCase(); // the shell's bar reads ?q= too
    showing = u.get('show') === 'ignored' ? 'ignored' : 'findings';
    repos = u.get('repos') === 'all' ? 'all' : 'managed';

    // Each panel: its filter bar (segments, tokens, Clear all) and a row.
    MINE.forEach(v => $(`view-${v.id}`).addEventListener('click', e => {
      if (e.target.closest('[data-fclear]')) { clearFilters(); return; }
      const c = e.target.closest('[data-f]');
      if (c && c.dataset.f === 'show') { if (c.dataset.v !== showing) { showing = c.dataset.v; apply(); } return; }
      if (c && c.dataset.f === 'repos') { if (c.dataset.v !== repos) { repos = c.dataset.v; apply(); } return; }
      if (c && c.dataset.f === 'q') { query = ''; shell.filter(''); apply(); return; }
      if (c) { const set = F[c.dataset.f]; set.has(c.dataset.v) ? set.delete(c.dataset.v) : set.add(c.dataset.v); lamps(); apply(); return; }
      if (e.target.closest('.rowact') || e.target.closest('.help')) return;
      const tr = e.target.closest('tbody tr[data-id]'); if (tr) select(tr.dataset.id, true);
    }));
    MINE.forEach(v => $(`view-${v.id}`).addEventListener('change', e => {
      if (e.target.id === 'machine-host') { chooseHost(e.target.value); return; }
      shell.list.pickChange(e, F, () => { lamps(); apply(); });
    }));
    // A lamp is the Area pick's value for its area: pressing it adds the area to the filter, pressing it again takes it out.
    strip().addEventListener('click', e => {
      const c = e.target.closest('button.cell'); if (!c) return;
      const id = c.dataset.area, lamp = lampsNow().find(l => l.id === id);
      if (lamp && away(lamp)) { location.href = `${away(lamp)}?area=${encodeURIComponent(id)}`; return; }
      if (lamp && lamp.view !== VIEW) { F.area.clear(); F.area.add(id); shell.view.show(lamp.view); return; }
      F.area.has(id) ? F.area.delete(id) : F.area.add(id);
      lamps(); apply();
    });
    // The text filter is the shell's Shapeshift bar (sd:5539).
    document.addEventListener('shell:filter', e => { const q = e.detail.q.toLowerCase(); if ((!e.detail.view || HERE.has(e.detail.view)) && q !== query) { query = q; apply(); } });
    document.addEventListener('shell:open', e => {
      const at = MINE.find(v => S[v.id]?.ROWS.some(r => r.id === e.detail) || S[v.id]?.CRON.some(c => `cron:${c.name}` === e.detail)); if (!at) return;
      if (at.id !== VIEW) shell.view.show(at.id);
      select(e.detail, true);
    });
    document.addEventListener('shell:picked', e => { rowEls().forEach(tr => tr.toggleAttribute('data-picked', e.detail.includes(tr.dataset.id))); });

    document.addEventListener('shell:view', e => onView(e.detail));
    if (OWNER) readSummary();
  });
})();
