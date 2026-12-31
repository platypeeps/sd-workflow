// Your issues (sd:4628), on Issues (pack sd:7682; GitHub from sd:5781, Today from sd:5645, Tasks before): each repo's
// Jira and GitHub issues assigned to or filed by the operator, and those the operator watches (sd:11381).
// Issue intake (sd:4840), Issues' Issue Intake view (GitHub's Intake until pack sd:7682), is at the end.
// pack sd:7682: only issues.html loads this script, after github.js, so the Issues page's views are declared here.
window.PAGE_VIEWS = [{ id: 'issues', label: 'Your tickets', key: 'y' }, { id: 'intake', label: 'Ticket Intake' }];
// The rows are /api/issues' `issues` (issues.document over sd_db.repos.mine_issues); github.js hands them over
// with an issues:read event after each read, `error` set when the read failed. A failure is a row naming it, never an empty list.
// Markup is html`…` from markup.js: every value is escaped, and only an https address the server kept becomes a link.
// sd:5877: a row of either list, its title or a press on the row, opens its Details in the right pane, as a pull request
// row does (sd:5633): what sd shadow sync stored, said not stored where it keeps nothing, and Open in Jira or Open on
// GitHub and Open item, commands of the row's type the shell runs. The selection is named in ?row= as iss:<key>.
// sd:5899: one Jira and GitHub list: the operator's GitHub issues the Pull requests view listed are here too
// (issues.with_github), and `github` names that read when it failed. State open, the default, hides a closed row; with
// closed (?iss=closed) shows it, as the Pull requests view's State does.
// sd:6175: Hide and Unhide on a row of either list post /api/issues/view, the view state Contributions' Hide writes,
// each with Undo. A hidden row leaves its list, the tally and the tab count; Open | Hidden (sd:6701), at the left of
// each list's filter bar and kept as ?hidden=1, lists the hidden rows alone, with Unhide. A view store the read could not read hides nothing and turns
// both commands off with its reason.
// pack sd:7708: local categories for Jira issues, in the same view store; nothing is written to Jira. The Jira rows of Your
// issues group by category, one group open at a time, as GitHub's Pull requests group by repo (today-github.js, sd:7664):
// a press on a group opens it and closes the open one, a press on the open one closes it, and the selected row's group, or
// the first with a row, opens on the first draw. Uncategorized is the last group. pack sd:7753: GitHub rows group by repo,
// one group per repo, before the categories, by repo name with case ignored; the same one open group covers both kinds,
// and a repo group has no Actions. Each row gets an Actions cell (the ⋯ menu); Set category (jira issue.category) and the Category select in
// Details post /api/issues/view with the category, each with Undo. A group's Rename and Remove post
// /api/issues/categories with the list the page read; Remove asks nothing, offers Undo, and leaves the group's
// issues uncategorized. sd:11204: the list itself is a lines box in Settings; the section head links there. A view store not read groups nothing: a line says why, and the commands are off.
// pack sd:7841: a GitHub row whose issue a pull request closes (`pulls`, issues.with_pulls) shows a pull request icon that
// opens the first on GitHub in a new tab, as Today's pull request icon does (pack sd:7776); Details' Open PR opens the
// same one. The first is the newest open one, else the newest settled: the open one is the work in flight. Details' Pull
// requests names each, and links the others, which no command opens. A row with none draws neither.
(() => {
  const { html, put, plural } = window.markup;
  const $ = id => document.getElementById(id);
  let ISSUES = [], STORE = '', CATS = [];
  // sd:15772: both lists hold the rows of the area the rail's Area pick shows; its counts are of every area's open rows.
  const inArea = r => window.shell?.view?.inArea?.(r) ?? true;
  // The open group, a repo's or a category's: undefined until the first draw picks one, null once every group is closed.
  let OPEN;
  const I = n => html`<svg class="i" aria-hidden="true"><use href="#i-${n}"/></svg>`;
  const jira = r => r.tracker === 'Jira';
  const actions = id => window.shell?.commands?.rowActions ? window.shell.commands.rowActions(id) : '';
  // pack sd:7752: the category pickers list by name, case ignored; the groups keep the stored order.
  const byName = () => [...CATS].sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }));
  const repoOf = r => r.repo || r.slug || 'GitHub';
  // pack sd:7754: a registered checkout's row has its short label as repo, a with_github row owner/name, so a repo keys on
  // its GitHub name (slug), case ignored, where the row has one; the group shows a checkout's short label.
  const repoKey = r => `repo:${r.slug ? r.slug.toLowerCase() : repoOf(r)}`;
  const groupOf = r => !jira(r) ? repoKey(r) : r.category && CATS.includes(r.category) ? `cat:${r.category}` : 'none';
  // pack sd:7753: the GitHub rows in view, one group per repo, by repo name with case ignored.
  const repoGroups = rows => [...new Set(rows.map(repoKey))]
    .map(key => { const of = rows.filter(r => repoKey(r) === key); return { key, name: repoOf(of.find(r => r.repo_path) || of[0]), rows: of }; })
    .sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: 'base' }));
  // The Jira rows in view by category, in the list's order, then Uncategorized; under Hidden an empty category is left out.
  function groups(rows) {
    const G = CATS.map(name => ({ key: `cat:${name}`, name, rows: rows.filter(r => groupOf(r) === `cat:${name}`) }));
    const none = rows.filter(r => groupOf(r) === 'none');
    return [...G.filter(g => g.rows.length || !showHidden()), ...(none.length ? [{ key: 'none', name: 'Uncategorized', rows: none }] : [])];
  }
  const groupRow = g => { const on = OPEN === g.key, at = g.rows.map(r => r.updated_at).filter(Boolean).sort().pop();
    return html`<tr class="repo" data-cat="${g.key}" aria-expanded="${String(on)}">
      <td class="what" colspan="2"><button type="button" class="disc" data-cat-open="${g.key}" aria-expanded="${String(on)}" aria-label="${on ? 'Close' : 'Open'} ${g.name}">${I('chevron-right')}</button><button type="button" class="pick" data-cat-open="${g.key}">${g.name}</button></td>
      <td class="repo"></td><td class="why">${plural(g.rows.length, 'issue')}</td>
      <td class="when">${at ? html`<time class="rel" datetime="${at}"></time>` : ''}</td>
      <td class="act">${g.key.startsWith('cat:') ? actions(`isscat:${g.name}`) : ''}</td></tr>`; };
  const hid = () => window.shell.aside.mode('hidden'), showHidden = () => hid() === 'aside';
  const inView = r => window.shell.aside.shows(hid(), r.hidden);
  // The read's view state: why Hide is off, or '' when it read.
  const storeOff = store => !store ? 'the read carried no view state' : store.available ? '' : store.reason || 'the view store was not read';
  const hiddenSeg = (open, hidden) => window.shell.aside.seg('hidden', 'Hidden', hid(), { open, aside: hidden });
  const oid = r => `iss:${r.key}`;
  const title = r => html`<button type="button" data-iss-open="${oid(r)}">${r.title || r.ref}</button>`;
  const pullsOf = r => Array.isArray(r.pulls) ? r.pulls.filter(p => /^https:\/\/github\.com\//.test(String(p?.url || ''))) : [];
  const prIcon = r => { const P = pullsOf(r); if (!P.length) return '';
    const more = P.length > 1 ? `; Details name ${plural(P.length - 1, 'more pull request')}` : '';
    return html`<a class="icon-btn" href="${P[0].url}" target="_blank" rel="noopener noreferrer" aria-label="${`Open pull request ${P[0].ref} on GitHub`}" data-tip="${`Pull request ${P[0].ref} (${P[0].state}) closes this issue: opens on GitHub in a new tab${more}`}">${I('git-pull-request')}</a>`; };
  const selected = r => html` data-id="${oid(r)}" aria-selected="${String(window.shell?.row?.() === oid(r))}"`;
  let READ = {};
  const isOpen = r => (r.state || 'open') === 'open';
  const closedToo = () => new URLSearchParams(location.search).get('iss') === 'closed';
  // sd:11381: a watched issue is listed as its own type, watching; ?isst= keeps the one type the bar picked.
  const TYPES = [['assigned', 'assigned'], ['filed', 'filed'], ['watched', 'watching']];
  const whyOf = r => r.reason === 'watched' ? 'watching' : r.reason;
  const pickedType = () => new URLSearchParams(location.search).get('isst');
  // A row's type: the shadow read's reason, or for a with_github row (its own why in reason) the assigned flag, else filed.
  const kindOf = r => TYPES.some(([t]) => t === r.reason) ? r.reason : r.assigned ? 'assigned' : 'filed';
  // sd:15772: the list mixes trackers (GitHub, Jira, a plugin's own), so Tracker picks one; ?isstr= keeps it.
  const pickedTracker = () => new URLSearchParams(location.search).get('isstr') || '';
  const ofTracker = r => !pickedTracker() || r.tracker === pickedTracker();
  const ofType = r => !pickedType() || kindOf(r) === pickedType() || (pickedType() === 'filed' && !!r.filed);  // filed and assigned: both
  // sd:16103: the ids Your tickets draws, filled as each row is drawn: a row a filter hides or a closed group holds is not in it.
  let DRAWN = new Set();
  const issueRow = r => { DRAWN.add(oid(r)); return html`<tr${selected(r)}>
        <td class="ref">${r.url ? html`<a href="${r.url}">${r.tracker} ${r.ref}</a>` : html`${r.tracker} ${r.ref}`}</td>
        <td class="what">${title(r)}${r.assigned ? html` <span class="tag real">assigned to you</span>` : ''}</td>
        <td class="repo">${r.repo}</td>
        <td class="why">${isOpen(r) ? whyOf(r) : `${r.state} · ${whyOf(r)}`}</td>
        <td class="when">${r.updated_at ? html`<time class="rel" datetime="${r.updated_at}"></time>` : ph(r)}</td>
        <td class="act">${prIcon(r)}${actions(oid(r))}</td></tr>`; };
  // The GitHub repo groups, then the Jira category groups; a view store not read groups no Jira row and says so above them.
  function body(rows) {
    const J = rows.filter(jira), G = [...repoGroups(rows.filter(r => !jira(r))), ...(STORE ? [] : groups(J))];
    const has = k => G.some(g => g.key === k), sel = rowOf(window.shell?.row?.() || '');
    if (OPEN === undefined || (OPEN && !has(OPEN))) OPEN = sel && has(groupOf(sel)) ? groupOf(sel) : (G.find(g => g.rows.length) || G[0] || {}).key;
    const shown = html`${G.map(g => html`${groupRow(g)}${OPEN === g.key ? g.rows.map(issueRow) : ''}`)}`;
    if (STORE) return html`${shown}${J.length ? html`<tr class="empty"><td colspan="6">Categories were not read: ${STORE}. The Jira issues below are not grouped. Read again tries again.</td></tr>` : ''}${J.map(issueRow)}`;
    return shown;
  }
  function draw({ issues = [], error = '', github = '', filed = '', store, categories } = READ) {
    READ = { issues, error, github, filed, store, categories };
    ISSUES = error ? [] : issues.filter(inArea); STORE = storeOff(store); CATS = STORE ? [] : categories || []; // none sent while the Jira plugin is off (sd:16365)
    objects();
    // Every count below is of the rows in view: the unhidden ones, or the hidden ones under Hidden.
    const pool = ISSUES.filter(r => inView(r) && ofType(r) && ofTracker(r)), open = pool.filter(isOpen), rows = closedToo() ? pool : open, L = window.shell?.list;
    const hiddenN = ISSUES.filter(r => r.hidden && (closedToo() || isOpen(r))).length, openN = ISSUES.filter(r => !r.hidden && (closedToo() || isOpen(r))).length;
    DRAWN = new Set();
    put($('issues'), error ? html`<tr class="empty"><td colspan="6">Issues could not be read: ${error}. Read again tries again.</td></tr>`
      : html`${rows.length || (CATS.length && !showHidden()) ? body(rows)
      : html`<tr class="empty"><td colspan="6">${showHidden() ? `No ${closedToo() ? '' : 'open '}issue is hidden.`
        : `No ${closedToo() ? '' : 'open '}issue is assigned to you, filed by you or watched.`}</td></tr>`}${
        github ? html`<tr class="empty"><td colspan="6">Your GitHub issues outside the repos' issue sources were not read: ${github}. Read again tries again.</td></tr>` : ''}${
        filed ? html`<tr class="empty"><td colspan="6">The issues you filed were not all read: ${filed}. Read again tries again.</td></tr>` : ''}`);
    if (!SHOWN) unpick();
    put($('issues-cats'), error || !categories ? html`` : html`<a class="btn quiet sm" href="/settings#f-issues.categories">Edit categories in Settings</a>`);
    put($('issues-tally'), pool.length && !error ? html`<span>${open.length} ${showHidden() ? 'hidden' : 'open'}</span>${closedToo() ? html`<span>${pool.length - open.length} closed in 7 d</span>` : ''}` : html``);
    if (L) put($('issues-filters'), error ? html`` : L.fbar(html`${hiddenSeg(openN, hiddenN)}${L.fseg('iss', 'State',
      // pack sd:7084: Open | Hidden already says open; one chip adds the issues closed in 7 days, a second press drops them.
      [{ v: closedToo() ? 'open' : 'closed', pressed: closedToo(), label: html`with closed <span class="n">${String(pool.length - open.length)}</span>` }])}${
      L.fseg('isst', 'Type', TYPES.map(([t, label]) => ({ v: pickedType() === t ? 'all' : t, pressed: pickedType() === t,
        label: html`${label} <span class="n">${String(ISSUES.filter(r => inView(r) && kindOf(r) === t && (closedToo() || isOpen(r))).length)}</span>` })))}${
      L.pick('tracker', 'Tracker', [...new Set(ISSUES.map(r => r.tracker).filter(Boolean))].sort().map(t => [t, t, ISSUES.filter(r => inView(r) && r.tracker === t && (closedToo() || isOpen(r))).length]), pickedTracker())}`));
    // The Your issues tab (sd:5080): the open rows not hidden, whichever list shows.
    window.shell?.view?.count('issues', error ? null : ISSUES.filter(r => isOpen(r) && !r.hidden).length);
    window.shell?.view?.areaCounts?.(error ? null : issues.filter(r => isOpen(r) && !r.hidden), 'issues');
  }
  document.addEventListener('issues:read', e => draw(e.detail));
  $('issues-filters')?.addEventListener?.('change', e => {
    if (e.target?.dataset?.pick !== 'tracker') return;
    const p = new URLSearchParams(location.search);
    if (e.target.value) p.set('isstr', e.target.value); else p.delete('isstr');
    window.shell.url(p.toString()); draw();
    $('issues-filters').querySelector('select[data-pick="tracker"]')?.focus();
  });
  document.addEventListener('shell:area', () => { INTAKE = EVERY.filter(inArea); draw(); drawIntake(); });
  // State: open, or with closed; the param is written around the page's others (shell.url keeps ?row=).
  function pickState(v) {
    const p = new URLSearchParams(location.search);
    if (v === 'closed') p.set('iss', 'closed'); else p.delete('iss');
    window.shell.url(p.toString()); draw();
    $('issues-filters').querySelector?.('[data-f="iss"]')?.focus();
  }
  // Type (sd:11381): one type, or every type again on a second press.
  function pickType(v) {
    const p = new URLSearchParams(location.search);
    if (TYPES.some(([t]) => t === v)) p.set('isst', v); else p.delete('isst');
    window.shell.url(p.toString()); draw();
    $('issues-filters').querySelector?.('[data-f="isst"]')?.focus();
  }
  // Open | Hidden (sd:6175, sd:6701): one ?hidden= for both lists, as Contributions keeps it.
  function pickHidden(bar, v) {
    const p = new URLSearchParams(location.search), param = window.shell.aside.param(v);
    if (param) p.set('hidden', param); else p.delete('hidden');
    IL.page = 1; window.shell.url(p.toString()); draw(); drawIntake();
    $(bar).querySelector?.(`[data-aside="hidden"][data-v="${v}"]`)?.focus();
  }
  // A Hide or Unhide that landed moves its row at once; the page then reads again (github.js), and a refusal reads again too.
  function landed(key, hidden) {
    [...ISSUES, ...INTAKE].filter(r => r.key === key).forEach(r => { r.hidden = hidden; });
    draw(); drawIntake();
  }
  const NO_VIEW_CLI = 'no CLI: view state; the dashboard writes it (POST /api/issues/view)';
  // pack sd:7787: a bulk Hide sends one write per row, BULK_RUNS at a time (shell.js, pack sd:7852); the page reads
  // again once, after the group (shell.afterBulk), and after a refusal too.
  const settled = () => window.shell.afterBulk('issues', () => window.githubIssues?.again());
  const view = (o, hidden) => window.shell.post('/api/issues/view', { key: o.key, hidden })
    .then(v => { landed(o.key, hidden); settled(); return v; }, e => { settled(); throw e; });
  // pack sd:7708: a category set or cleared moves its row at once and opens the group it went to; the page then reads again.
  const NO_CAT_CLI = 'no CLI: issue categories are view state; the dashboard writes them';
  const categorize = (key, category) => window.shell.post('/api/issues/view', { key, category })
    .then(v => { ISSUES.filter(r => r.key === key).forEach(r => { r.category = category; }); OPEN = category ? `cat:${category}` : 'none';
      draw(); redetail(key); window.githubIssues?.again(); return v; }, e => { window.githubIssues?.again(); throw e; });
  const categories = body => window.shell.post('/api/issues/categories', body)
    .then(v => { READ = { ...READ, categories: v.categories }; draw(); window.githubIssues?.again(); return v; }, e => { window.githubIssues?.again(); throw e; });
  // Details showing the row redraw with its new category.
  const redetail = key => { const id = `iss:${key}`; if (window.shell?.commands?.selected?.()?.id === id) details(id, false); };

  // Issue intake (sd:4840), on GitHub: each policy.issues read or ask repo's open third-party issues no item carries (issues.intake over
  // sd_db.repos.intake_issues). File as item posts /api/items with the issue's title, repo and ref, the item `sd task add
  // --ref github:<owner>/<repo>#N` files. pack sd:7787: a filed row leaves the list at once, and a read that still lists
  // it (one begun before the write) keeps it out; the toast names the item. A refusal, such as a ref another item already
  // carries, stays on the row. Rows are keyed by that ref. File as item is the command `github issue.file`: the row's
  // button, Details' Act bar and the shell's bulk bar run it, so each says the same thing.
  // Bulk (pack sd:7787): a checkbox per row and one in the head pick rows into the shell's picked set (commands.pick, as
  // Tasks' boxes do); the shell's bulk bar offers File as item, Hide or Unhide where every picked row allows it, runs each
  // row's own call, and names each row not changed with its reason. The head box picks the rows shown: one page, under Open
  // or Hidden alone; a pick no longer on screen (filed, hidden, unhidden, on another page, or another view shows) is
  // dropped, so a bulk run does not reach a row that left the screen.
  let INTAKE = [], EVERY = [], FAILED = '';
  const FILED = new Map(), REFUSED = new Map(), BUSY = new Set();
  let PICKED = new Set(); // a mirror of the shell's picked rows (shell:picked)
  function control(r) {
    return html`<button type="button" class="btn quiet sm" data-key="${r.key}"${BUSY.has(r.key) ? html` disabled` : ''}>File as item</button>
      ${REFUSED.has(r.key) ? html`<p class="refused" role="alert">${REFUSED.get(r.key)}</p>` : ''}`;
  }
  // sd:16087: Repo picks one repo's issues; ?inrepo= keeps it, as owner/name, case ignored: a repo's short
  // label changes with the repos listed beside it. The head box, a bulk run and the tally follow it.
  const pickedRepo = () => (new URLSearchParams(location.search).get('inrepo') || '').toLowerCase();
  const slugOf = r => r.key.replace(/^github:|#\d+$/g, '').toLowerCase();
  const ofRepo = r => !pickedRepo() || slugOf(r) === pickedRepo();
  // sd:16106: the list pages, so its sort and the Shapeshift text (shell:filter) are the page's own and act on every page.
  // onScreen is the page shown: the rows drawn, the ones the head box picks, and the only ones a bulk run reaches.
  const IL = { sort: '', dir: 1, page: 1, size: 50 };
  let QUERY = '', HEAD = '';
  const COLS = [['', html`<label class="pick"><input type="checkbox" id="intake-all" aria-label="Select every intake issue shown"><span></span></label><label class="all-l" for="intake-all">Select all shown</label>`, 'sel'],
    ['ref', 'Issue'], ['title', 'Title'], ['repo', 'Repo'], ['author', 'Opened by'], ['', html`<span class="sr">File</span>`]];
  const ofText = r => { const hay = ['GitHub', r.ref, r.title, r.repo, r.author].join(' ').toLowerCase(); return QUERY.toLowerCase().split(/\s+/).every(w => hay.includes(w)); };
  const shownIntake = () => { const out = FAILED ? [] : INTAKE.filter(r => inView(r) && !FILED.has(r.key) && ofRepo(r) && ofText(r));
    return IL.sort ? out.sort((a, b) => IL.dir * String(a[IL.sort] ?? '').localeCompare(String(b[IL.sort] ?? ''), undefined, { numeric: true, sensitivity: 'base' })) : out; };
  const onScreen = () => window.shell.list.pageOf(shownIntake(), IL);
  // Many picks at once (the head box, a redraw's unpick) paint once, after the last.
  let QUIET = false, SHOWN = false; // SHOWN: Ticket Intake is the view on screen
  const picks = ids => { const C = window.shell?.commands; if (!C?.pick || !ids.length) return;
    QUIET = true; try { ids.forEach(id => C.pick(id)); } finally { QUIET = false; } paintIntake(); };
  const pickBox = r => html`<label class="pick"><input type="checkbox" data-intake-pick="${oid(r)}" aria-label="Select GitHub ${r.ref}"${PICKED.has(oid(r)) ? html` checked` : ''}><span></span></label>`;
  // Each pick the view on screen does not draw leaves the picked set; with `all`, every intake pick does (another view shows).
  // Your tickets lists some of the same issues: while it shows, its own rows count (DRAWN), not Intake's Repo filter.
  function unpick(all = false) {
    if (!PICKED.size) return;
    const shown = SHOWN ? new Set(onScreen().map(oid)) : DRAWN, ours = new Set((all ? INTAKE : rows()).map(oid));
    picks([...PICKED].filter(id => ours.has(id) && (all || !shown.has(id))));
  }
  function paintIntake() {
    // pack sd:7794: the box with focus, read before the redraw replaces it: after, the browser has moved focus to the body.
    const f = document.activeElement?.dataset?.intakePick, L = window.shell.list, total = shownIntake().length, rows = onScreen(), head = `${IL.sort} ${IL.dir}`;
    if (HEAD !== head) { HEAD = head; put($('intake-head'), L.sortHead(COLS, IL)); } // only a new order: a redraw would take the head box's focus
    put($('intake-pager'), total ? L.pager(total, IL, 'issues') : html``);
    put($('intake'), FAILED ? html`<tr class="empty"><td colspan="6">Issue intake could not be read: ${FAILED}. Read again tries again.</td></tr>`
      : rows.length ? html`${rows.map(r => html`<tr${selected(r)}${BUSY.has(r.key) ? html` aria-busy="true"` : ''}${PICKED.has(oid(r)) ? html` data-picked` : ''}>
        <td class="sel">${pickBox(r)}</td>
        <td class="ref">${r.url ? html`<a href="${r.url}">GitHub ${r.ref}</a>` : html`GitHub ${r.ref}`}</td>
        <td class="what">${title(r)}</td>
        <td class="repo">${r.repo}</td>
        <td class="why">${r.author}</td>
        <td class="act">${prIcon(r)}${control(r)}</td></tr>`)}`
      : html`<tr class="empty"><td colspan="6">${QUERY ? `No ${showHidden() ? 'hidden' : 'waiting'} issue matches “${QUERY}”.` : pickedRepo() ? `No ${showHidden() ? 'hidden' : 'waiting'} issue in ${INTAKE.find(ofRepo)?.repo || pickedRepo()}. Repo: All shows the rest.` : showHidden() ? 'No intake issue is hidden.' : 'No third-party issue waits for an item in a repo with GitHub issues on.'}</td></tr>`);
    // The head box: on when every row shown is picked, mixed when some are, off with no row to pick.
    const all = $('intake-all'), n = rows.filter(r => PICKED.has(oid(r))).length;
    if (all) { all.checked = !!rows.length && n === rows.length; all.indeterminate = n > 0 && n < rows.length; all.disabled = !rows.length; }
    // A redraw replaced the box that had focus: focus its replacement, so Tab and Space go on from it.
    if (f) [...($('intake').querySelectorAll?.('[data-intake-pick]') || [])].find(b => b.dataset.intakePick === f)?.focus();
  }
  // A selected issue that another page, the Repo filter or the text takes off the screen is deselected, so no key acts on it unseen.
  // One just filed or hidden stays in Details, which shows its item or Unhide.
  function unselect() {
    const id = SHOWN && !FAILED ? window.shell.commands?.selected?.()?.id : null, r = id && INTAKE.find(x => oid(x) === id);
    if (!r || FILED.has(r.key) || !inView(r) || onScreen().includes(r)) return;
    window.shell.commands.select(null); put($('details'), html`<p class="why">Press an issue for its details.</p>`);
  }
  // The row a reload or a link names: Intake turns to its page. False when the Repo filter or the text hides it: it is not selected.
  function reveal(id) {
    const r = SHOWN && !FAILED ? INTAKE.find(x => oid(x) === id) : null;
    if (!r || FILED.has(r.key) || !inView(r) || onScreen().includes(r)) return true;
    const at = shownIntake().indexOf(r); if (at < 0) return false;
    IL.page = Math.floor(at / IL.size) + 1; drawIntake(); return true;
  }
  function drawIntake() {
    unpick(); unselect(); paintIntake();
    const left = INTAKE.filter(r => !FILED.has(r.key)), waiting = left.filter(r => !r.hidden).length, hiddenN = left.length - waiting;
    put($('intake-tally'), INTAKE.length && !FAILED ? html`<span>${shownIntake().length} ${showHidden() ? 'hidden' : 'waiting'}</span>` : html``);
    const L = window.shell?.list;
    if (L) put($('intake-filters'), FAILED ? html`` : L.fbar(html`${hiddenSeg(waiting, hiddenN)}${
      L.pick('inrepo', 'Repo', [...new Map(left.map(r => [slugOf(r), r.repo]))].sort((a, b) => a[1].localeCompare(b[1], undefined, { sensitivity: 'base' })).map(([v, n]) => [v, n, left.filter(r => inView(r) && slugOf(r) === v).length]), pickedRepo())}`));
    window.shell?.view?.count('intake', FAILED ? null : waiting); // the Intake tab
    window.shell?.view?.areaCounts?.(FAILED ? null : EVERY.filter(r => !FILED.has(r.key) && !r.hidden), 'intake');
    objects();
  }
  // Files one intake row: resolves to the new item's id, or rejects with why it did not file. An answer that names no
  // item, or no answer at all, is not known to have filed or not: it says so, and the page reads again to settle it.
  function file(key) {
    const r = INTAKE.find(x => x.key === key);
    if (!r) return Promise.reject(new Error('the issue is no longer listed'));
    if (FILED.has(key)) return Promise.reject(new Error(`already filed as sd:${FILED.get(key).id}`));
    if (BUSY.has(key)) return Promise.reject(new Error('it is being filed now'));
    BUSY.add(key); REFUSED.delete(key); drawIntake();
    const unknown = why => Object.assign(new Error(`not known if it filed: ${why}; Read again shows whether an item carries it`), { unknown: true });
    return window.shell.post('/api/items', { title: r.title, repo: r.repo_path, ref: r.key })
      .then(out => { const id = out?.item?.id; if (id == null) throw unknown('the answer named no item');
        FILED.set(key, { id, at: window.githubIssues?.reads?.() ?? 0 }); return id; },
        e => { throw e.status ? e : unknown(e.message); })
      .catch(e => { REFUSED.set(key, e.unknown ? `Not known if it filed: ${e.message.replace(/^not known if it filed: /, '')}` : `Not filed: ${e.message}`);
        if (e.unknown) window.githubIssues?.again(); throw e; })
      .finally(() => { BUSY.delete(key); drawIntake(); });
  }
  $('intake-filters')?.addEventListener?.('change', e => {
    if (e.target?.dataset?.pick !== 'inrepo') return;
    const p = new URLSearchParams(location.search);
    if (e.target.value) p.set('inrepo', e.target.value); else p.delete('inrepo');
    IL.page = 1; window.shell.url(p.toString()); drawIntake();
    $('intake-filters').querySelector('select[data-pick="inrepo"]')?.focus();
  });
  $('intake-pager')?.addEventListener?.('click', e => { const L = window.shell.list; if (L.paging(e, IL)) L.keepFocus(e, drawIntake); });
  $('intake-head')?.addEventListener?.('click', e => { const L = window.shell.list; if (L.sortBy(e, IL)) L.keepFocus(e, drawIntake); });
  document.addEventListener('shell:filter', e => {
    const q = String(e.detail?.q || '').trim();
    if (e.detail?.view !== 'intake' || q === QUERY) return;
    QUERY = q; IL.page = 1; if (EVERY.length) drawIntake();
  });
  let FILE_CMD = null;
  // The row's File as item runs the command, so it toasts as Details and the bulk bar do; without the shell's commands
  // (a page stand-in) it files alone, and its refusal stays on the row.
  function fileRow(key) {
    const C = window.shell?.commands, o = C?.get?.(`iss:${key}`);
    if (FILE_CMD && o && C.run) return C.run(FILE_CMD, o);
    file(key).catch(() => {});
  }
  document.addEventListener('intake:read', e => {
    const { intake = [], error = '', store, read } = e.detail || {};
    // A filed issue the read no longer lists is done. pack sd:7794: one it still lists stays out only of a read begun
    // before the filing landed (`read`, github.js's count, at or below the count then); a read begun after it is the
    // server's answer, so the row shows again and File as item is on for it.
    FILED.forEach((f, k) => { if (!intake.some(r => r.key === k) || !(read <= f.at)) FILED.delete(k); });
    EVERY = intake; INTAKE = intake.filter(inArea); FAILED = error; STORE = storeOff(store); REFUSED.clear(); drawIntake();
  });
  // The shell owns the picked set and its bar; the rows and the head box show it. Its x key picks the selected row, which a
  // filter may hide: that pick is dropped here on either view (sd:16103), and one made on Your tickets as Intake opens.
  document.addEventListener('shell:picked', e => { PICKED = new Set(e.detail || []); if (!QUIET) { unpick(); paintIntake(); } });
  document.addEventListener('shell:view', e => { SHOWN = e.detail?.id === 'intake'; unpick(!SHOWN); unselect(); });
  document.addEventListener('change', e => {
    const t = e.target, C = window.shell?.commands; if (!t || !C?.pick) return;
    if (t.id === 'intake-all') return picks(onScreen().map(oid).filter(id => PICKED.has(id) !== !!t.checked));
    if (t.dataset?.intakePick) C.pick(t.dataset.intakePick);
  });
  document.addEventListener('click', e => {
    const s = e.target?.closest?.('#issues-filters [data-f="iss"]');
    if (s) return pickState(s.dataset.v);
    const t = e.target?.closest?.('#issues-filters [data-f="isst"]');
    if (t) return pickType(t.dataset.v);
    const h = e.target?.closest?.('#issues-filters [data-aside="hidden"], #intake-filters [data-aside="hidden"]');
    if (h) return pickHidden(h.closest?.('#intake-filters') ? 'intake-filters' : 'issues-filters', h.dataset.v);
    const b = e.target && e.target.closest && e.target.closest('#intake button[data-key]');
    if (b) return fileRow(b.dataset.key);
    const opened = e.target?.closest?.('[data-iss-open]');
    if (opened) return details(opened.dataset.issOpen);
    // A category group (pack sd:7708): its chevron, name or the rest of its row opens it and closes the open one.
    const g = e.target?.closest?.('[data-cat-open]') || (!e.target?.closest?.('a, button') && e.target?.closest?.('#issues tr.repo'));
    if (g) return toggle(g.dataset.catOpen ?? g.dataset.cat);
    // A press on a row's checkbox picks it (the change listener above); it opens no Details.
    const tr = e.target?.closest && !e.target.closest('a, button, label, input') && e.target.closest('#issues tr[data-id], #intake tr[data-id]');
    if (tr) details(tr.dataset.id);
  });

  function toggle(key) { OPEN = OPEN === key ? null : key; draw(); }
  // Details' Category select runs Set category with the picked value, so it toasts and offers Undo as the command does.
  document.addEventListener('change', e => {
    const s = e.target?.closest?.('[data-iss-cat]'), C = window.shell?.commands, o = s && C?.get(s.dataset.issCat);
    const c = o && REG_CAT; if (!c) return;
    C.run({ ...c, fields: null, run: x => c.run(x, { category: s.value }) }, o);
  });
  let REG_CAT = null;

  // ---------- Details (sd:5877) ----------
  // Both lists' rows by object id; an intake row filed here names its item until the next read.
  const rows = () => [...ISSUES, ...(FAILED ? [] : INTAKE).map(r => ({ ...r, intake: true, ...(FILED.has(r.key) ? { item: FILED.get(r.key).id } : {}) }))];
  const rowOf = id => rows().find(r => oid(r) === id);
  const TYPE = { GitHub: 'github issue', Jira: 'jira issue' };
  const typeOf = r => TYPE[r.tracker || 'GitHub'];
  let PUT = new Set();
  // Each draw puts one command object per row; a row no read lists is retired, so no command runs on it.
  function objects() {
    const C = window.shell?.commands; if (!C) return;
    const keep = new Set();
    rows().forEach(r => { keep.add(oid(r)); C.put({ id: oid(r), type: typeOf(r), label: `${r.tracker || 'GitHub'} ${r.ref} ${r.title}`.trim(),
      url: r.url, item: r.item, ref: r.ref, slug: r.slug, key: r.key, hidden: !!r.hidden, category: r.category || null,
      intake: !!r.intake, repo_path: r.repo_path, title: r.title, pulls: pullsOf(r) }); });
    // pack sd:7708: each category is an object for its group row's Rename and Remove.
    if (!FAILED_ISSUES()) {
      CATS.forEach(name => { keep.add(`isscat:${name}`); C.put({ id: `isscat:${name}`, type: 'issue category', label: name, name }); });
    }
    // pack sd:7794: a retired row's pick goes first, as read.js retires: the shell refuses to toggle a pick on a type no
    // bulk command is on, and the bulk bar would run on the retired object.
    picks([...PICKED].filter(id => PUT.has(id) && !keep.has(id)));
    PUT.forEach(id => { if (!keep.has(id)) C.put({ id, type: 'not listed', label: `${C.get(id)?.label || id} (no longer listed)` }); });
    PUT = keep;
  }
  // A fact the store did not record says so; one it could not read says that.
  const ph = r => html`<span class="ph">${r.unread ? 'not read' : 'not stored'}</span>`;
  const fact = (r, v) => v || ph(r);
  const FAILED_ISSUES = () => !!READ.error;
  // Details' Category (pack sd:7708): a Jira row's select, or why there is none to pick.
  const category = r => !jira(r) ? '' : html`<dt>Category</dt><dd>${STORE ? html`<span class="ph">not read: ${STORE}</span>`
    : !CATS.length ? html`<span class="ph">none yet: Edit categories in Settings, in the list's head, adds one</span>`
    : html`<select class="cap-in" data-iss-cat="${oid(r)}" aria-label="Category">${[...byName().map(n => [n, n]), ['', 'None (Uncategorized)']].map(([v, l]) => html`<option value="${v}"${(r.category || '') === v ? html` selected` : ''}>${l}</option>`)}</select>`}</dd>`;
  // pack sd:7841: the pull requests that close the issue; Open PR opens the first, so only the others are links.
  const pullsFact = r => { const P = pullsOf(r); if (!P.length) return '';
    return html`<dt>${P.length > 1 ? 'Pull requests' : 'Pull request'}</dt><dd>${P.map((p, i) => html`${i ? ', ' : ''}${i
      ? html`<a href="${p.url}" target="_blank" rel="noopener noreferrer">${p.ref}</a>` : p.ref} · ${p.state}`)}</dd>`; };
  const stamp = (r, v) => v ? html`<time class="rel" data-long datetime="${v}"></time>` : ph(r);
  function details(id, open = true) {
    const r = rowOf(id); if (!r) return;
    const tracker = r.tracker || 'GitHub';
    document.querySelectorAll('#issues tr[data-id], #intake tr[data-id]').forEach(tr => tr.setAttribute('aria-selected', String(tr.dataset.id === id)));
    put($('details'), html`<p class="kind">${tracker} issue · ${r.state || 'state not stored'}</p>
      <h2>${r.title || r.ref}</h2>
      <dl><dt>Issue</dt><dd>${tracker} ${r.ref}</dd><dt>Repo</dt><dd>${r.repo}${r.slug ? ` · ${r.slug}` : ''}</dd>
        <dt>State</dt><dd>${fact(r, r.state)}${r.status ? ` · ${r.status}` : ''}</dd>
        ${r.reason ? html`<dt>Why</dt><dd>${whyOf(r)}</dd>` : ''}${category(r)}${pullsFact(r)}
        <dt>Assignee</dt><dd>${fact(r, r.assignee)}</dd><dt>Reporter</dt><dd>${fact(r, r.reporter || r.author)}</dd>
        <dt>Opened</dt><dd>${stamp(r, r.created_at)}</dd><dt>Updated</dt><dd>${stamp(r, r.updated_at)}</dd>
        <dt>Labels</dt><dd><span class="ph">not stored</span></dd><dt>Priority</dt><dd><span class="ph">not stored</span></dd>
        <dt>Description</dt><dd><span class="ph">not stored: sd shadow sync keeps no labels, priority or description</span></dd>
        <dt>Item</dt><dd>${r.item ? html`<a href="${window.shell.itemHref(r.item)}">sd:${r.item}</a>` : html`<span class="ph">${r.unread ? 'not read' : 'none filed under this issue'}</span>`}</dd></dl>
      ${r.unread ? html`<p class="why">The stored issue was not read: ${r.unread}. Read again tries again.</p>` : ''}
      <h3>Act</h3>${window.shell.commands.bar(id)}`);
    window.shell.commands.select(id);
    if (open) window.shell.openPane('tab-details');
  }
  function register() {
    const C = window.shell.commands, item = on => ({ id: `${on}.item`, on, label: 'Open item', does: 'Opens the work item filed under this issue.',
      key: 'i', risk: 'safe', when: o => !!o.item || 'no item is filed under this issue', cli: o => `sd task show ${o.item}`, run: o => window.shell.openItem(o.item) });
    const opens = (on, label, cli) => ({ id: `${on}.open`, on, label, does: `${label}: the issue in a new tab.`, key: 'o', icon: 'arrow-up-right',
      risk: 'safe', primary: () => true, when: o => !!o.url || 'the stored address is not a web address', cli,
      run: o => { window.open(o.url, '_blank', 'noopener'); return `${label} in a new tab`; } });
    // sd:6175: Hide and Unhide, the view state Contributions' Hide writes; Undo posts the other value. Nothing expires it.
    // pack sd:7787: on a GitHub issue each is a bulk command too, for Issue Intake's picked rows.
    const hides = on => [[true, 'hide', 'Hide', 'Hides this issue from its list and counts; Undo shows it again.', 'eye-off', 'Hidden', '. Hidden lists it.'],
      [false, 'unhide', 'Unhide', 'Shows this issue in its list again; Undo hides it.', 'eye', 'Unhidden', '']].map(([hidden, id, label, does, icon, done, after]) => (
      { id: `${on}.${id}`, on, label, does, key: 'h', icon, risk: 'undo', bulk: on === 'github issue',
        when: o => o.hidden === hidden ? (hidden ? 'already hidden' : 'not hidden') : STORE ? `Hide is off: ${STORE}` : true,
        cli: () => NO_VIEW_CLI,
        run: o => view(o, hidden).then(() => `${done} · ${o.label}${after}`),
        undo: o => view(o, !hidden) }));
    // pack sd:7708: Set category and the category list's commands; every one is a local view-state write with Undo.
    const off = () => STORE ? `Categories are off: ${STORE}` : true;
    REG_CAT = { id: 'jira issue.category', on: 'jira issue', label: 'Set category', key: 'g', risk: 'undo', bar: false,
      does: 'Puts this Jira issue in a category, or in none. Jira is not changed.',
      when: o => off() !== true ? off() : CATS.length ? true : 'no category yet: add one in Settings',
      fields: o => [{ name: 'category', label: 'Category', value: o.category || byName()[0],
        options: [...byName().map(n => ({ value: n, label: n })), { value: '', label: 'None (Uncategorized)' }] }],
      cli: () => NO_CAT_CLI,
      run: (o, v) => { const was = o.category || null, to = v?.category || null;
        return categorize(o.key, to).then(() => ({ text: to ? `Category ${to} · ${o.label}` : `Category cleared · ${o.label}`, was })); },
      undo: (o, v) => categorize(o.key, v ? v.was : o.category || null) };
    // pack sd:7787: File as item, the intake row's button, in Details' Act bar and the shell's bulk bar: one POST
    // /api/items per row, as `sd task add --ref` files it in the issue's repo. Filing has no Undo: the item is the record.
    FILE_CMD = { id: 'github issue.file', on: 'github issue', label: 'File as item', key: 'f', risk: 'safe', bulk: true,
      does: 'Adds a task linked to this issue in its repo; the row leaves.',
      when: o => !o.intake ? 'only a Ticket Intake row files an item here' : o.item ? `filed as sd:${o.item}`
        : BUSY.has(o.key) ? 'it is being filed now' : true,
      cli: o => `cd ${window.shell.shq(o.repo_path || '')} && sd task add --ref ${window.shell.shq(o.key)} ${window.shell.shq(o.title || '')}`,
      run: o => file(o.key).then(id => `Filed sd:${id} · ${o.label}`) };
    // pack sd:7841: Open PR, the pull request the row's icon opens: the shared Open on GitHub of a pull request
    // (commands.openPullRequest), under its own id, label and key, since this type's Open on GitHub opens the issue.
    const firstPull = o => { const p = o.pulls?.[0]; return p ? { repo: String(p.ref || '').split('#')[0], number: p.number, url: p.url } : {}; };
    const PR_CMD = { ...window.commands.openPullRequest({ on: 'github issue', pr: firstPull, primary: () => false }),
      id: 'github issue.pr', label: 'Open PR', key: 'p', icon: 'git-pull-request',
      does: 'Opens the pull request that closes this issue on GitHub, in a new tab.',
      when: o => o.pulls?.length ? true : 'no pull request closes this issue' };
    const listOf = w => w.categories;
    C.register(
      opens('jira issue', 'Open in Jira', o => `open ${window.shell.shq(o.url || '')}`), item('jira issue'), ...hides('jira issue'),
      opens('github issue', 'Open on GitHub', o => o.slug ? `gh issue view ${o.ref.replace('#', '')} --repo ${o.slug} --web` : `open ${window.shell.shq(o.url || '')}`),
      item('github issue'), ...hides('github issue'), FILE_CMD, PR_CMD,
      REG_CAT,
      { id: 'issue category.rename', on: 'issue category', label: 'Rename', key: 'r', risk: 'undo',
        does: 'Renames this category; its issues stay in it.', when: off,
        fields: o => [{ name: 'to', label: 'New name', required: true, value: o.name }], cli: () => NO_CAT_CLI,
        run: (o, v) => { const at = CATS.indexOf(o.name);
          return categories({ rename: o.name, to: v.to, before: [...CATS] }).then(w => ({ text: `Category ${o.name} renamed ${listOf(w)[at]}`, from: o.name, to: listOf(w)[at], after: listOf(w) })); },
        undo: (o, v) => categories({ rename: v.to, to: v.from, before: v.after }) },
      { id: 'issue category.remove', on: 'issue category', label: 'Remove', key: 'd', risk: 'undo',
        does: 'Removes this category; its issues go to Uncategorized. Undo puts them back.', when: off, cli: () => NO_CAT_CLI,
        run: o => { const before = [...CATS];
          return categories({ categories: before.filter(n => n !== o.name), before }).then(w => ({ text: `Category ${o.name} removed · its issues are uncategorized`, before, after: listOf(w) })); },
        undo: (o, v) => categories({ categories: v.before, before: v.after }) });
  }
  document.addEventListener('DOMContentLoaded', () => {
    register();
    document.addEventListener('shell:open', e => { const id = String(e.detail || ''); if (id.startsWith('iss:')) details(id); });
    // A page opened with ?row=iss:… shows its row once a read lists it: on intake:read, which github.js sends right after
    // issues:read. Selected at the first, a ticket both lists hold was cleared as Intake drew page 1 (sd:16585).
    document.addEventListener('intake:read', () => { const id = window.shell.row(); if (!id?.startsWith('iss:') || !rowOf(id)) return;
      if (reveal(id)) details(id, false); else window.shell.commands.select(null); });
  });
  window.issues = { file, details, register };
})();
