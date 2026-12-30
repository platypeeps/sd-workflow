// Decide's Ideas and Followups (sd:11216), the tabs beside Scoring. It loads after decide.js and before shell.js.
// One read, /api/tasks?decide=1 (tasks_screen.document, the rows these tabs list and no other: sd:15863), feeds both: Tasks lists neither kind (tasks_screen.decide_queue).
// A done, parked or scheduled idea or followup is Tasks' again (tasks_screen.on_decide), where Unpark reaches it.
// Ideas: one card at a time, the oldest first, every idea kind (a vault plugin row by its base), a chip per sub-kind.
// The card is the item formatted to read (item-view.js, the item page's renderer), from /api/tasks/<id>, and its age.
// Keys p Promote (kind task with a repository and an acceptance check, asked inline: sd:11219), k Park (parked, the edit route) and d Decline (status done, the status
// route), each with Undo; a vault row moves by its stage, so its card offers none of the three: its page does. s Skip
// moves past any card, writing nothing, so no idea hides the ones behind it.
// An idea with a repository takes Promote → task instead (p too): it asks first and has no Undo, as no one edit undoes it.
// A blog idea takes a Accept → piece (sd:15336): it becomes a Writing piece at Accepted; it asks first and has no Undo.
// News leads, under Ideas (sd:14362): the newsroom's inbox leads and their bulk Decline, from /api/decide/leads.
// Followups: "I owe" by due date, overdue first; "Others owe me" (fields.owed_by `others`) by days waited, the longest
// first, with Draft nudge (the draft-email route: a Gmail draft, never sent). Done (status done) and Snooze (due a week
// out, the edit route) per row, each with Undo; a repeating followup's Done asks first and has none (it opens the next). Every write sends the revision the read gave; a refusal reads again.
// Markup is html`…` from markup.js: every value put in it is escaped, and put() is the only way into the page.
addEventListener('DOMContentLoaded', () => {
  const { html, put, plural } = window.markup;
  const S = window.shell, C = S.commands, $ = id => document.getElementById(id);
  let ROWS = null, IDEAS = new Set(), FAILED = '', PICK = '', CARD = null, CARD_FAILED = '';
  // Skip's turn per idea: a skipped idea goes behind every unskipped one, the least lately skipped first.
  const SKIPPED = new Map(); let turn = 0;
  const DAY = 864e5;
  const today = () => new Date(new Date().toDateString());
  const dayOf = s => s ? new Date(`${String(s).slice(0, 10)}T00:00:00`) : null;
  const daysSince = s => s ? Math.max(0, Math.floor((today() - dayOf(s)) / DAY)) : null;
  const subKind = t => t.base || t.kind;
  const vault = t => !!t.base;
  const byCreated = (a, b) => String(a.created || '').localeCompare(String(b.created || '')) || a.id - b.id;
  // sd:15783: the Area pick narrows Ideas, Stale ideas and Followups by each row's `place`, as Tasks'. News leads carry none.
  const here = t => S.view.inArea({ area: t.place }), areas = rows => rows.map(t => ({ area: t.place }));
  // Which tab lists a row is shell.onDecide, the one copy Tasks asks too.
  // An idea untouched 90 days (`stale`, tasks_screen.stale_idea) waits in Stale ideas, out of the queue (sd:11220).
  const ideas = () => (ROWS || []).filter(t => S.onDecide(t, IDEAS) === 'ideas' && !t.stale).sort(byCreated);
  const staleIdeas = () => (ROWS || []).filter(t => S.onDecide(t, IDEAS) === 'ideas' && t.stale && !t.gone).sort(byCreated);
  const shown = () => ideas().filter(here).filter(t => !PICK || subKind(t) === PICK).sort((a, b) => (SKIPPED.get(a.id) || 0) - (SKIPPED.get(b.id) || 0));
  const followups = () => (ROWS || []).filter(t => S.onDecide(t, IDEAS) === 'followups');
  const overdue = t => !!t.due && dayOf(t.due) < today();
  // I owe: overdue first, then the soonest due, undated last; Others owe me: the longest waited first.
  const iOwe = () => followups().filter(t => t.owed_by !== 'others').sort((a, b) =>
    (overdue(b) - overdue(a)) || (!a.due - !b.due) || String(a.due || '').localeCompare(String(b.due || '')) || a.id - b.id);
  const owedMe = () => followups().filter(t => t.owed_by === 'others').sort(byCreated);
  const inPick = () => S.view.area() ? ' in this area' : '';
  const label = t => `#${t.id} ${t.title}`;
  const objOf = (t, type) => ({ id: `${type}:${t.id}`, type, label: label(t), row: t });

  // Each write posts the revision the read gave and folds the answer's revision into the row, so Undo sends the new one.
  function write(t, path, body) {
    return S.post(path, { ...body, revision: t.revision }).then(out => {
      if (out && out.revision) t.revision = out.revision;
      return out;
    }, e => { load(); throw e; });
  }
  const edit = (t, ch) => write(t, `/api/items/${t.id}`, ch);
  const status = (t, to) => write(t, `/api/items/${t.id}/status`, { status: to });
  // A landed write leaves its row: the next card, or the list without it, shows at once; Undo brings it back.
  const leave = (t, text) => () => { t.gone = true; draw(); return text; };
  const back = t => () => { t.gone = false; return load(); };

  // ---------- Ideas ----------
  // A writing piece is no card (shell.onDecide, sd:15336): it moves through sd writing on its own page.
  const vaultWhy = t => vault(t) ? `a ${t.base} row moves by its stage: open its page` : true;
  // Closing a repeating row opens its next occurrence and moves the rule there, so a move back leaves two open rows:
  // that close asks first and offers no Undo, as Tasks' Done → next occurrence does (class pass of sd:11216).
  const repeats = t => !!t.recurrence;
  const linked = t => !!t.repo_path;
  const closeOn = t => (t.allowed || []).includes('done') || 'its status cannot move to done';
  // Promote asks the repository and the acceptance check inline (sd:11219), so the task it makes is build-ready: one edit
  // writes kind task, the repository and the description with an "Acceptance criteria:" line, as the build brief's spec
  // reads them (build_run.DRAFT). The description is the card's, read at the row's revision, so Promote waits on it.
  let REPOS = null;
  const cardBody = t => CARD && CARD.id === t.id && CARD.revision === t.revision && CARD.doc ? window.itemView.bodyText(CARD.doc.item.body) : undefined;
  const bodyWhy = t => cardBody(t) === undefined ? `#${t.id}'s description is still being read` : cardBody(t) === null ? 'its description does not parse: open its page' : true;
  const promoted = (text, check) => `${text ? `${text.replace(/\s+$/, '')}\n\n` : ''}Acceptance criteria:\n- ${check}`;
  const promoteFields = o => {
    const own = o.row.repo_path, list = [...(REPOS || [])];
    if (own && !list.some(r => r.path === own)) list.push({ path: own, name: o.row.repo || own });
    return [{ name: 'repo', label: 'Repository', required: true, value: own || '', help: 'The checkout the task is built in.',
      options: [{ value: '', label: 'Pick a repository' }, ...list.map(r => ({ value: r.path, label: r.name || r.path }))] },
    { name: 'check', label: 'Acceptance check', required: true, placeholder: 'a check and its result, such as make test passes',
      help: 'One check whose result says the task is done; it joins the description.' }];
  };
  const promoteCli = (o, v) => `sd task edit ${o.row.id} --kind task --belongs-to ${S.shq(v.repo || '<repo>')} --body ${S.shq(promoted(cardBody(o.row) || '', v.check || '<check>'))}`;
  const promoteRun = (o, v) => { const was = cardBody(o.row) || '';
    return edit(o.row, { kind: 'task', repo: v.repo, body: promoted(was, v.check) }).then(leave(o.row, `Promoted to a task · ${o.label}`)).then(text => ({ text, was })); };
  C.register(
    // Every act here is one write, so none stops half done (last class pass of sd:11216). An idea may carry a repository
    // (sd:5142), and a move back to kind idea must clear it in the same edit (workflow.REPO_LESS_KINDS): no one edit
    // undoes that idea's Promote, so it takes Promote → task, which asks first and offers no Undo.
    { id: 'idea.promote', on: 'idea', label: 'Promote', does: 'Makes the idea a task with a repository and acceptance check; Undo reverts it.', key: 'p', risk: 'undo',
      when: o => vaultWhy(o.row) !== true ? vaultWhy(o.row) : linked(o.row) ? 'it has a repository: Promote → task moves it' : bodyWhy(o.row),
      fields: promoteFields, cli: promoteCli, run: promoteRun,
      undo: (o, v) => edit(o.row, { kind: 'idea', repo: null, body: (v && v.was) || '' }).then(back(o.row)) },
    { id: 'idea.promote-linked', on: 'idea', label: 'Promote → task', does: 'Makes this idea, which has a repository, a task with its acceptance check.', key: 'p', risk: 'confirm', executes: true,
      when: o => vaultWhy(o.row) !== true ? vaultWhy(o.row) : !linked(o.row) ? 'it has no repository: Promote moves it' : bodyWhy(o.row),
      fields: promoteFields, cli: promoteCli,
      consequence: (o, v) => `Makes ${o.label} a task in ${(v && v.repo) || o.row.repo || o.row.repo_path}. A task goes back to an idea only without its repository, so there is no Undo: the Kind field on its page moves it back and clears the repository.`,
      run: promoteRun },
    { id: 'idea.park', on: 'idea', label: 'Park', does: 'Parks the idea; Undo unparks it.', key: 'k', risk: 'undo',
      when: o => vaultWhy(o.row), cli: o => `sd task edit ${o.row.id} --park`,
      run: o => edit(o.row, { parked: true }).then(leave(o.row, `Parked · ${o.label}`)),
      undo: o => edit(o.row, { parked: false }).then(back(o.row)) },
    { id: 'idea.decline', on: 'idea', label: 'Decline', does: 'Closes the idea as done; Undo opens it again.', key: 'd', risk: 'undo',
      when: o => vaultWhy(o.row) !== true ? vaultWhy(o.row) : repeats(o.row) ? 'it repeats: Done on its page opens the next occurrence' : closeOn(o.row),
      cli: o => `sd task status ${o.row.id} done`,
      run: o => { const was = o.row.status; return status(o.row, 'done').then(leave(o.row, `Declined · ${o.label}`)).then(text => ({ text, was })); },
      undo: (o, v) => status(o.row, (v && v.was) || 'planning').then(back(o.row)) },
    // sd:15336: a blog idea, which moves by its stage, takes Accept → piece: `writing.promote`, as `sd writing promote`,
    // makes the row a Writing piece at Accepted and scaffolds its file in one press. No one write undoes it: it asks first.
    { id: 'idea.piece', on: 'idea', label: 'Accept → piece', does: 'Accepts the blog idea as a Writing piece at Accepted.', key: 'a', risk: 'confirm', executes: true,
      when: o => o.row.base === 'blog-idea' || 'only a blog idea becomes a writing piece',
      fields: () => [{ name: 'slug', label: 'Slug', placeholder: 'from the title', help: 'The piece folder, content/<year>/<slug>; blank takes the title.' }],
      cli: (o, v) => `sd writing promote ${o.row.id}${v && v.slug ? ` --slug ${S.shq(v.slug)}` : ''}`,
      consequence: o => `Accepts ${o.label} as a Writing piece at Accepted and writes its index.md from the piece template. The row becomes the piece, so there is no Undo: the piece's page moves it on or declines it.`,
      run: (o, v) => write(o.row, '/api/decide/piece', { item: o.row.id, slug: (v && v.slug) || '' }).then(leave(o.row, `Accepted as a writing piece · ${o.label}`)) },
    // The card shows the oldest idea, and a vault row takes none of the three: Skip moves past any card, writing nothing.
    { id: 'idea.skip', on: 'idea', label: 'Skip', does: 'Shows the next idea; this one waits at the back of the queue.', key: 's', risk: 'safe', executes: true,
      cli: () => 'no sd verb: the page changes which idea it shows', run: o => { SKIPPED.set(o.row.id, ++turn); drawIdeas(); return `Skipped · ${o.label}`; } });

  // Revive (sd:11220): a note is the touch, so the idea is fresh again and joins the queue; one write. A second press
  // sends the revision the first one moved, and the refusal reads the queue again.
  C.register({ id: 'idea.revive', on: 'stale-idea', label: 'Revive', does: 'Brings the idea back into the queue; a note on it records the revive.', key: 'v', risk: 'safe', icon: 'rotate-ccw',
    primary: () => true, cli: o => `sd task note ${o.row.id} ${S.shq('Revived from Stale ideas')} --kind comment`,
    run: o => write(o.row, `/api/items/${o.row.id}/notes`, { body: 'Revived from Stale ideas', kind: 'comment' })
      .then(() => { o.row.stale = false; draw(); return `Revived · ${o.label}`; }) });

  // A vault idea's words are its base body (`tasks_screen.details`), not the item body (lead review of sd:11216).
  const cardText = doc => window.itemView.bodyText(doc.item.body) || (doc.base && doc.base.body) || '';
  function readCard(t) {
    CARD = { id: t.id, revision: t.revision, doc: null }; CARD_FAILED = '';
    return S.getJSON(`/api/tasks/${t.id}`).then(doc => { if (CARD && CARD.id === t.id) { CARD.doc = doc; drawIdeas(); } },
      e => { if (CARD && CARD.id === t.id) { CARD_FAILED = (e && e.message) || String(e); drawIdeas(); } });
  }
  function drawIdeas() {
    const every = ideas().filter(t => !t.gone), all = every.filter(here);
    window.decideCount('ideas', ROWS ? all.length : null); S.view.areaCounts(ROWS ? areas(every) : null, 'ideas');
    const kinds = [...new Set(all.map(subKind))].sort();
    // A kind whose last idea left takes its option with it, so it filters no more (class pass of sd:11216).
    if (PICK && !kinds.includes(PICK)) PICK = '';
    const list = shown().filter(t => !t.gone), t = list[0];
    // A parked idea is Tasks' (tasks_screen.on_decide): the tally links it there, under All, where Unpark is.
    const aside = (ROWS || []).filter(x => IDEAS.has(x.kind) && x.status !== 'done' && x.parked).length;
    put($('ideas-kind'), kinds.length > 1 ? html`<div class="toolbar-2">${S.list.pick('ikind', 'Kind', kinds.map(k => [k, k]), PICK)}</div>` : html``);
    put($('ideas-tally'), ROWS ? html`<span>${plural(list.length, 'idea')} left</span>${aside
      ? html` · <a href="/tasks?parked=1">${aside} parked, on Tasks</a>` : ''}` : html``);
    if (!ROWS) { put($('idea-card'), html`<p class="why">${FAILED ? `The ideas were not read: ${FAILED}.` : 'Reading the ideas…'}</p>`); return; }
    // No card, no selection: the keys must not act on the idea that just left (lead review of sd:11216).
    if (!t) { CARD = null; if (S.view.current() === 'ideas') C.select(null); put($('idea-card'), html`<p class="filtered">No idea waits${PICK ? ` under ${PICK}` : ''}${inPick()}.</p>`); return; }
    // A row read at a new revision reads its details again, as Tasks Details does (lead review of sd:11216).
    if (!CARD || CARD.id !== t.id || CARD.revision !== t.revision) readCard(t);
    // The card is the selection while Ideas shows, so its keys p, k and d act on it.
    const o = objOf(t, 'idea'); C.put(o); if (S.view.current() === 'ideas') C.select(o.id);
    const age = daysSince(t.created);
    put($('idea-card'), html`<article class="idea-card item-page" data-id="${o.id}" aria-labelledby="idea-h">
      <header><h3 id="idea-h"><a href="${S.itemHref(t.id)}">#${t.id} ${t.title}</a></h3>
        <p class="meta">${subKind(t)} · ${age == null ? 'age not known' : age === 0 ? 'filed today' : `${plural(age, 'day')} old`}</p></header>
      ${CARD.doc ? window.itemView.article(CARD.doc, cardText(CARD.doc), { notes: false }) : html`<p class="why">${CARD_FAILED ? `#${t.id} was not read: ${CARD_FAILED}.` : `Reading #${t.id}…`}</p>`}
      <div class="acts">${C.bar(o.id)}</div>
    </article>`);
  }

  function drawStale() {
    const rows = ROWS ? staleIdeas().filter(here) : [];
    const el = $('ideas-stale'); el.hidden = !rows.length;
    put($('stale-tally'), html`<span>${plural(rows.length, 'idea')} untouched 90 days</span>`);
    put($('stale-list'), rows.length ? html`<table class="ledger decisions stale" aria-labelledby="stale-h"><tbody>${rows.map(t => {
      const o = objOf(t, 'stale-idea'); C.put(o);
      return html`<tr data-id="${o.id}"><td class="what"><a href="${S.itemHref(t.id)}"><span class="id">#${t.id}</span> ${t.title}</a></td>
        <td>${subKind(t)}</td><td class="act">${C.rowActions(o.id)}</td></tr>`; })}</tbody></table>` : html``);
  }

  // ---------- News leads (sd:14362) ----------
  // The newsroom's inbox rows with the shared bulk Decline (commands.js, sd:8014), from a read of its own: it lists each
  // row's age as the Decline judges it (triage.pool), and one that failed hides no idea.
  let LEADS = null, LEADS_FAILED = '';
  const readLeads = () => S.getJSON('/api/decide/leads').then(doc => { LEADS = doc; LEADS_FAILED = ''; },
    e => { LEADS = null; LEADS_FAILED = (e && e.message) || String(e); }).then(drawLeads);
  C.register(window.commands.decline({ post: (path, body) => S.post(path, body).then(out => { load(); return out; }, e => { load(); throw e; }) }));
  function drawLeads() {
    const pool = LEADS ? LEADS.pool : [], gone = LEADS ? LEADS.declined : [];
    $('leads-sec').hidden = !LEADS_FAILED && !pool.length && !gone.length;
    put($('leads-tally'), LEADS ? html`<span>${plural(pool.length, 'lead')} waiting</span>` : html``);
    if (!LEADS) { put($('leads-list'), LEADS_FAILED ? html`<p class="why">The leads were not read: ${LEADS_FAILED}.</p>` : html``); return; }
    const o = { id: 'queue:lead', type: 'queue', kind: 'lead', label: 'News leads', scored: true, pool, defaults: LEADS.defaults };
    C.put(o);
    const item = r => html`<td class="what"><a href="${S.itemHref(r.item)}"><span class="id">#${r.item}</span> ${r.title}</a></td>`;
    const label = window.commands.declineLabel(o);
    put($('leads-list'), html`<p><button class="btn sm risky" type="button" data-cmd="queue.decline" data-obj="${o.id}"${!pool.length ? html` disabled title="no lead waits"` : ''}>${label}</button></p>
      ${pool.length ? html`<details class="ruling-group"><summary class="ruling-session">Waiting ${pool.length}</summary><table class="ledger decisions" aria-label="Waiting news leads"><tbody>${pool.map(r => html`<tr>${item(r)}
        <td>${r.score == null ? 'no score' : `score ${r.score}`}</td><td>${r.age == null ? 'age not known' : `${plural(r.age, 'day')} old`}</td></tr>`)}</tbody></table></details>` : ''}
      ${gone.length ? html`<details class="ruling-group"><summary class="ruling-session">Declined ${gone.length}</summary><table class="ledger decisions" aria-label="Declined news leads"><tbody>${gone.map(r => html`<tr>${item(r)}
        <td>${r.at ? `declined ${iso(new Date(r.at))}` : 'declined at a time not recorded'}${r.by ? ` by ${r.by}` : ''}</td></tr>`)}</tbody></table></details>` : ''}`);
  }

  // ---------- Followups ----------
  const SNOOZE_DAYS = 7;
  const iso = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  C.register(
    { id: 'followup.done', on: 'followup', label: 'Done', does: 'Closes the followup; Undo opens it again.', key: 'x', risk: 'undo', icon: 'check',
      primary: o => o.row.owed_by !== 'others',
      when: o => repeats(o.row) ? 'it repeats: Done → next occurrence closes it' : closeOn(o.row), cli: o => `sd task status ${o.row.id} done`,
      run: o => { const was = o.row.status; return status(o.row, 'done').then(leave(o.row, `Done · ${o.label}`)).then(text => ({ text, was })); },
      undo: (o, v) => status(o.row, (v && v.was) || 'planning').then(back(o.row)) },
    { id: 'followup.complete', on: 'followup', label: 'Done → next occurrence', does: 'Closes this repeating followup and opens its next occurrence.', key: 'x', risk: 'confirm', executes: true, icon: 'calendar-clock',
      primary: o => o.row.owed_by !== 'others', when: o => repeats(o.row) ? closeOn(o.row) : 'it does not repeat: Done closes it', cli: o => `sd task status ${o.row.id} done`,
      consequence: o => `Closes ${o.label} and opens its next occurrence${o.row.next_due ? `, due ${o.row.next_due}` : ''} (${o.row.recurrence}); with no next date the series ends. A move back would leave two open followups, so there is no Undo.`,
      run: o => status(o.row, 'done').then(leave(o.row, `Done · ${o.label}`)).then(text => { load(); return text; }) },
    { id: 'followup.snooze', on: 'followup', label: 'Snooze', does: `Moves the due date ${SNOOZE_DAYS} days out; Undo puts it back.`, key: 'z', risk: 'undo',
      when: o => o.row.edit?.allowed !== false || o.row.edit.reason, cli: o => `sd task edit ${o.row.id} --due ${iso(new Date(+today() + SNOOZE_DAYS * DAY))}`,
      run: o => { const was = o.row.due || null, to = iso(new Date(+today() + SNOOZE_DAYS * DAY));
        // The row stays at its new date: the queue lists a followup whatever its due (`onDecide`), so a row that
        // left came back on the next read (lead review of sd:11216). A repeating one may now open later, scheduled and
        // Tasks' again (reads.opens_on_clause): it leaves until the queue reads again, so its Done cannot close an
        // occurrence that has not opened (review of sd:11216).
        return edit(o.row, { due: to }).then(() => { o.row.due = to; if (repeats(o.row)) o.row.gone = true; draw(); return load(); })
          .then(() => ({ text: `Snoozed to ${to} · ${o.label}`, was })); },
      undo: (o, v) => edit(o.row, { due: v ? v.was : null }).then(back(o.row)) },
    // It asks first, as Tasks' Draft email does (the mail plugin): the run sends the item's title and notes to Claude and
    // writes a draft to Gmail, so a stray key or click must not (class pass of sd:11216).
    { id: 'followup.nudge', on: 'followup', label: 'Draft nudge', does: 'Has Claude draft a Gmail nudge to whoever owes it; nothing is sent.', key: 'n', risk: 'safe', icon: 'mail',
      askFirst: true, executes: true, sends: o => `POST /api/items/${o.row.id}/draft-email {revision}`,
      consequence: o => `Claude writes an email from #${o.row.id}'s title and notes and saves it as a Gmail draft with no recipient. Nothing is sent. A note on the item names the draft.`,
      primary: o => o.row.owed_by === 'others',
      // The draft goes to the account of the followup's own area, or of the sweep that filed it (`swept`, review of
      // build/sd-3481), and the route refuses one with neither (round 3 of sd:11218).
      when: o => o.row.owed_by !== 'others' ? 'only a followup someone else owes takes a nudge'
        : o.row.area_set || o.row.swept || 'it has no area of its own: set Area on its page, so the draft goes to that account', cli: o => `POST /api/items/${o.row.id}/draft-email`,
      run: o => write(o.row, `/api/items/${o.row.id}/draft-email`, {}).then(() => `Nudge drafted, not sent · ${o.label}`) });

  const row = (t, mine) => {
    const o = objOf(t, 'followup'); C.put(o);
    const late = overdue(t), waited = daysSince(t.created);
    return html`<tr data-id="${o.id}"><td class="g${late ? ' g-warning' : ''}" title="${late ? 'overdue' : ''}">${late ? '■' : ''}</td>
      <td class="what"><a href="${S.itemHref(t.id)}"><span class="id">#${t.id}</span> ${t.title}</a>${t.repo ? html`<span class="repo">${t.repo}</span>` : ''}</td>
      <td>${mine ? (t.due ? html`${late ? 'overdue · ' : ''}due ${t.due}` : 'no due date') : waited == null ? 'not known' : `waited ${plural(waited, 'day')}`}</td>
      <td class="act">${C.rowActions(o.id)}</td></tr>`;
  };
  function drawFollowups() {
    const mine = iOwe().filter(t => !t.gone && here(t)), theirs = owedMe().filter(t => !t.gone && here(t));
    window.decideCount('followups', ROWS ? mine.length + theirs.length : null);
    S.view.areaCounts(ROWS ? areas(followups().filter(t => !t.gone)) : null, 'followups');
    const table = (id, rows, isMine, none) => rows.length ? html`<table class="ledger decisions followups" aria-labelledby="${id}"><tbody>${rows.map(t => row(t, isMine))}</tbody></table>`
      : html`<p class="filtered">${none}</p>`;
    if (!ROWS) { put($('owe-list'), html`<p class="why">${FAILED ? `The followups were not read: ${FAILED}.` : 'Reading the followups…'}</p>`); put($('owed-list'), html``); return; }
    put($('owe-tally'), html`<span>${plural(mine.length, 'followup')}${mine.some(overdue) ? `, ${mine.filter(overdue).length} overdue` : ''}</span>`);
    put($('owed-tally'), html`<span>${plural(theirs.length, 'followup')}</span>`);
    put($('owe-list'), table('owe-h', mine, true, `You owe no followup${inPick()}.`));
    put($('owed-list'), table('owed-h', theirs, false, `Nobody owes you a followup${inPick()}.`));
  }

  function draw() { drawIdeas(); drawStale(); drawFollowups(); }
  async function load() {
    try {
      const doc = await S.getJSON('/api/tasks?decide=1');
      ROWS = doc.rows || []; IDEAS = new Set(doc.ideas || []); FAILED = '';
      // Promote's repository choice (sd:11219); a failed read leaves the idea's own repository the only choice.
      if (!REPOS && S.repos) S.repos().then(list => { REPOS = list; }, () => {});
    } catch (e) { FAILED = (e && e.message) || String(e); if (!ROWS) ROWS = null; }
    draw();
    await readLeads();
    return !FAILED && !LEADS_FAILED;
  }
  // Decide's views share the shell's one selection: another view takes the card off it, or p, k and d act on an idea no
  // one sees; Scoring clears only its own question (review of sd:11216).
  document.addEventListener('shell:view', e => { if (e.detail && e.detail.id === 'ideas') drawIdeas();
    else if (C.selected?.()?.type === 'idea') C.select(null); });
  // A row the pick hides leaves the selection, or a key would act on it unseen (as sd:16103's picks).
  document.addEventListener('shell:area', () => { const row = C.selected?.()?.row; if (row && !here(row)) C.select(null); draw(); });
  $('ideas-kind').addEventListener('change', e => { const F = { ikind: PICK }; S.list.pickChange(e, F, () => { PICK = F.ikind; CARD = null; drawIdeas(); }); });
  window.decideQueue = { load };
  load();
});
