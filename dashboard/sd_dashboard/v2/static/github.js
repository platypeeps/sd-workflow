// GitHub (sd:5781) and Issues (pack sd:7682): the two pages' script. It loads before issues.js, today-github.js and
// shell.js, which read what it declares. GitHub's views: Pull requests (today-github.js, sd:5608), Dependabot, Tracked and
// Protection (protection.js, sd:11202);
// Issues' views: Your issues (sd:4628) and Issue Intake (sd:4840), GitHub's until pack sd:7682 and Today's Issues view
// until sd:5781. It declares GitHub's views; issues.js, which only the Tickets page loads, declares the Issues page's after it. The Issues page is the Tickets plugin's (plugins/issues/); this script stays the core's, as GitHub's page loads it too. Your issues and Intake are one read, /api/issues (issues.document, issues.intake),
// made when either view first shows and on Read again; issues.js draws them from the issues:read and intake:read events,
// and counts each tab. A failed read is each table's row naming it, never an empty list.
// Sync from GitHub (sd:6175, pack sd:6702): the same read, on GitHub's page /api/github/sync (sd:16363), carries shadow-sync-nightly, the job that runs sd shadow
// sync (issues.sync_job), and `synced`, when GitHub was last read. It is the shared Run now (commands.js, jobs.retry),
// which posts /api/jobs/<name>/retry with the revision the read brought, as a plugin page's Refresh now does, and shows on all
// three views. launchd runs it in the background: while it runs the page reads again every SYNC_POLL ms, and the read
// after it ends draws every view from what it stored, Pull requests and Dependabot too (githubPulls.again,
// githubDependabot.again; pack sd:7515: Dependabot is dependabot.js's own read, /api/github/dependabot), and Tracked
// (githubTracked.again; pack sd:7525: tracked.js's own read, /api/github/tracked).
// sd:15772: the rail's Area pick narrows each list of both pages; every row carries its `area` (pages/github.py).
window.PAGE_AREAS = ['pulls', 'dependabot', 'tracked', 'issues', 'intake'];
// By name (operator 2026-12-24); Pull requests still opens first. Settled is a view of Metrics (settled.js).
window.PAGE_VIEWS = [{ id: 'open', label: 'Contributions' }, { id: 'dependabot', label: 'Dependabot' }, { id: 'protection', label: 'Protection' },
  { id: 'pulls', label: 'Pull requests', first: true }, { id: 'tracked', label: 'Tracked' }];
// moved:start
// pack sd:7682: an old /github address of Your issues or Intake opens the Issues page, keeping its query (?row=, ?hidden=). sd:16363: with the Tickets plugin off nothing serves that page.
{
  const was = window.SHELL_PAGES?.Tickets && (/^#view=(issues|intake)$/.exec(location.hash) || [])[1];
  if (was && location.pathname === '/github') location.replace(`/issues${location.search}#view=${was}`);
}
// moved:end
(() => {
  const READ = document.body.dataset.page === 'Tickets' ? '/api/issues' : '/api/github/sync';
  const SYNC_POLL = 15000, JOB = 'job:shadow-sync-nightly';
  let reads = 0, started = false, SYNC = null, SYNCED = null, polling = 0;
  async function load() {
    const n = ++reads; started = true;
    let detail;
    try { detail = await window.shell.getJSON(READ); } catch (e) { detail = { issues_error: e.message, intake_error: e.message }; }
    if (n !== reads) return; // of overlapping reads only the newest draws
    document.dispatchEvent(new CustomEvent('issues:read', { detail: { issues: detail.issues || [], error: detail.issues_error || '', github: detail.github_error || '', filed: detail.filed_error || '', store: detail.store, categories: detail.categories || [] } }));
    document.dispatchEvent(new CustomEvent('intake:read', { detail: { intake: detail.intake || [], error: detail.intake_error || '', store: detail.store, read: n } }));
    const was = SYNC?.state === 'running';
    SYNC = detail.sync || null; SYNCED = detail.synced || null; drawSync();
    if (SYNC?.state === 'running') poll(); else if (was) { window.githubPulls?.again(); window.githubDependabot?.again(); window.githubTracked?.again(); window.githubProtection?.again(); }
  }
  function poll() { if (!polling) polling = setTimeout(() => { polling = 0; load(); }, SYNC_POLL); }

  // The job's facts in the shape jobs.retry reads; a job not installed or not read is off with its reason.
  const facts = () => ({ name: SYNC?.name || 'shadow-sync-nightly', service: SYNC?.service, failed: SYNC?.state === 'failed', exit: SYNC?.last_exit,
    capability: !SYNC ? { allowed: false, reason: 'the sync job was not read' } : SYNC.error ? { allowed: false, reason: SYNC.error } : SYNC.capabilities?.retry });
  const LINES = ['pulls-sync', 'issues-sync', 'intake-sync', 'dependabot-sync', 'tracked-sync', 'protection-sync'];
  const TIP = 'Gets the latest pull requests and issues from GitHub. Changes nothing on GitHub.';
  function drawSync() {
    const { html, put } = window.markup;
    // Each page holds its own views' lines: a line the page lacks is skipped.
    const lines = LINES.filter(id => document.getElementById(id));
    if (!SYNC) return lines.forEach(id => { put(document.getElementById(id), html``); put(document.getElementById(id.replace('-sync', '-said')), html``); });
    window.shell.commands.put({ id: JOB, type: 'job', label: SYNC.name, job: SYNC.name });
    const c = facts().capability, running = SYNC.state === 'running', off = !c?.allowed;
    const said = running ? 'The refresh is running in the background; every view reads again when it ends.'
      : off ? `Sync from GitHub is off: ${c?.reason || 'launchd refuses a run now'}`
        : 'It runs in the background; every view reads again when it ends.';
    const at = SYNCED?.last_success_at ? html` GitHub read <time class="rel" datetime="${SYNCED.last_success_at}"></time>.` : ' GitHub not read yet.';
    // pack sd:7084: the button sits in each view's section head tools; what it does and when GitHub was read stay under it.
    // pack sd:7675: while the run goes the button is busy, its icon turns, and its words say it refreshes.
    const button = html`<button class="btn quiet sm" type="button" title="${TIP}" data-cmd="jobs.retry" data-obj="${JOB}"${off ? html` disabled` : ''}${running ? html` aria-busy="true"` : ''}><svg class="i" aria-hidden="true"><use href="#i-rotate-ccw"/></svg><span>${running ? 'Syncing from GitHub' : 'Sync from GitHub'}</span></button>`;
    lines.forEach(id => { put(document.getElementById(id), button); put(document.getElementById(id.replace('-sync', '-said')), html`${said}${at}`); });
  }
  document.addEventListener('DOMContentLoaded', () => {
    const retry = window.commands.retry({ job: facts,
      run: () => window.shell.post(`/api/jobs/${encodeURIComponent(SYNC.name)}/retry`, { revision: SYNC.revision }).then(
        out => { poll(); return window.commands.answered(out, SYNC.name, 'started', 'Sync from GitHub started in the background · every view reads again when it ends'); },
        e => { load(); throw e; }) });
    window.shell.commands.register({ ...retry, label: 'Sync from GitHub', does: TIP, primary: () => true });
  });
  document.addEventListener('shell:view', e => { if (['pulls', 'issues', 'intake', 'dependabot', 'tracked', 'protection'].includes(e.detail && e.detail.id) && !started) load(); });
  // Read again (sd:5638): every view that has been read reads again; Pull requests is today-github.js's own read.
  window.PAGE_AGAIN = { title: 'Read GitHub again', run: () => Promise.all([window.githubPulls && window.githubPulls.again(), window.githubDependabot?.again(), window.githubTracked?.again(), window.githubProtection?.again(), started && load()]) };
  // issues.js reads again after a Hide or Unhide (sd:6175). reads() is the count of reads begun: an intake:read event's
  // `read` at or below the count when a filing landed began before it (pack sd:7794).
  window.githubIssues = { again: () => load(), reads: () => reads };
})();
