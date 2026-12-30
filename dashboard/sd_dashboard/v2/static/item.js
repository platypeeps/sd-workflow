// An item's page (sd:11215), /items/<id>: the item formatted to read in the main column, its fields and the commands its
// kind takes in Details (task-details.js, as Tasks draws them). One read, /api/tasks/<id>, feeds both: task-details.js reads
// it (readDet) and hands it here (got), which makes the item the page's one row. A write folds into the row and reads the
// item again; a read that failed says why in place of the item, never an empty page.
addEventListener('DOMContentLoaded', () => {
  const { html, put } = window.markup;
  const S = window.shell, C = S.commands, $ = id => document.getElementById(id);
  const ID = (location.pathname.match(/^\/items\/([1-9][0-9]{0,18})\/?$/) || [])[1] || null;
  let T = [], DOC = null, READ = null;
  const TD = window.taskDetails.attach({ details: $('details'), rows: () => T, selected: () => T.length ? ID : null, read: () => READ,
    view: () => 'list', render: () => { TD.renderDetails(); draw(); }, reread: () => load(), load: () => load(),
    select: () => { C.select(ID); TD.renderDetails(); }, lead: () => !!DOC?.lead,
    got: (id, got) => { if (String(id) !== ID || !got.row) return false;
      DOC = got; READ = got.read; T = [TD.shape(got.row)]; C.put(TD.objectOf(T[0])); draw(); return true; },
    empty: () => !ID ? 'This address names no item.' : TD.DET.failed[ID] ? `#${ID} was not read: ${TD.DET.failed[ID]}.` : `Reading #${ID}…`,
    more: () => "" });

  // The Preview panel (sd:16350, preview.panel): a preview item's switch, addresses, size and slices, and its
  // four controls (sd:16352), each offered or off as the server says.
  const SWITCH = { everyone: 'On for everyone.', here: 'On in this preview only.', off: 'Off.', none: 'Not a preview item yet.' };
  const SLICE = { building: 'Building', lane: 'In the lane', waiting: 'Waiting', landed: 'Landed' };
  const place = p => p.error ? html`<p class="why">The preview of ${p.repo} was not read: ${p.error}</p>`
    : p.address ? html`<p><a href="${p.address}" rel="noopener noreferrer">${p.address}</a></p>` : html`<p class="why">${p.repo} runs no preview.</p>`;
  const counts = slices => Object.keys(SLICE).map(state => [slices.filter(s => s.state === state).length, SLICE[state].toLowerCase()])
    .filter(([n]) => n).map(([n, word]) => `${n} ${word}`).join(', ');
  // The size check (sd:16351): how much is not on main yet, and what to do about it. It recommends and blocks nothing.
  const SIZE = { fine: 'Fine', big: 'Getting big', too_big: 'Too big', unknown: 'Not known' };
  const many = (n, one) => `${n.toLocaleString('en-US')} ${one}${n === 1 ? '' : 's'}`;
  const size = s => html`<h3>Size <span class="n">${SIZE[s.state]}</span></h3>${s.why.length ? html`<p>${s.why.join('; ')}. ${s.advice}</p>` : ''}
    ${s.unread.map(why => html`<p class="why">Not read: ${why}</p>`)}
    <dl><dt>Lines not on main</dt><dd>${s.lines.toLocaleString('en-US')} in ${many(s.paths, 'path')} and ${many(s.commits, 'commit')}</dd>
      <dt>Slices that wait for review</dt><dd>${String(s.waiting)}</dd>
      <dt>Last landing</dt><dd>${s.landed_at ? html`<time class="rel" datetime="${s.landed_at}"></time>` : 'none yet'}</dd>
      ${s.gate_seconds === null ? '' : html`<dt>Last gate</dt><dd>${String(Math.round(s.gate_seconds / 60))} min</dd>`}
      ${s.pulls.length ? html`<dt>Pull requests that wait for a reviewer</dt><dd>${s.pulls.join(', ')}</dd>` : ''}</dl>`;
  const preview = p => html`<section aria-labelledby="preview-h"><h2 id="preview-h">Preview</h2>${p.error
    ? html`<p class="why">The preview switch was not read: ${p.error}</p>`
    : html`<p>${SWITCH[p.state]}</p>
      ${p.restart ? html`<p>The switch changed after this dashboard started. To apply it, restart it: <code>${p.restart}</code></p>` : ''}
      <div class="acts" aria-label="Preview actions">${C.bar(`preview:${ID}`)}</div>${p.state === 'none' ? '' : html`${p.places.length ? p.places.map(place) : html`<p class="why">No repository names an address for this preview.</p>`}
      ${size(p.size)}
      ${p.slices.length ? html`<h3>Slices <span class="n">${counts(p.slices)}</span></h3><ol>${p.slices.map(s => html`<li><span>${s.title}</span>
        <span class="meta">${SLICE[s.state]}${s.why ? `: ${s.why}` : ''} · ${s.repo}${s.at ? html` · <time class="rel" datetime="${s.at}"></time>` : ''}</span></li>`)}</ol>`
        : html`<p class="why">No slice yet.</p>`}`}`}</section>`;

  function draw() {
    if (!DOC) {
      $('title').textContent = ID ? `#${ID}` : 'No item';
      put($('item'), html`<p class="why">${!ID ? 'This address names no item: /items/ takes an item number.'
        : TD.DET.failed[ID] ? `#${ID} was not read: ${TD.DET.failed[ID]}. Read again tries again.` : `Reading #${ID}…`}</p>`);
      return;
    }
    // A failed read after a mark clears T (Details leaves the row); the header keeps the last row read (sd:11216).
    const it = DOC.item, t = T[0] || TD.shape(DOC.row), text = TD.DET.body[ID]?.text;
    document.title = `#${it.id} ${it.title} · system`;
    $('title').textContent = `#${it.id} ${it.title}`;
    $('sub').textContent = [it.kind, TD.slabel(t.status), t.p ? `P${t.p}` : '', t.repo, t.due ? `due ${t.due}` : ''].filter(Boolean).join(' · ');
    const brief = briefObject();
    if (DOC.preview && !DOC.preview.error) C.put({ id: `preview:${ID}`, type: 'preview', item: +ID, label: it.title, controls: DOC.preview.controls, turns: DOC.preview.turns });
    put($('item'), html`${brief ? html`<div class="acts" aria-label="Brief actions">${C.bar(brief.id)}</div>` : ''}${DOC.preview ? preview(DOC.preview) : ''}${window.itemView.article(DOC, text)}`);
  }
  // The Briefs plugin holds the read mark: with it off, no brief is marked and Mark read is not offered (sd:16354).
  const MARKS = !window.SHELL_PAGES || !!window.SHELL_PAGES.Briefs;
  // A brief (sd:11229): Mark read, Make task and Open source act on it from the main column. Opening the page marks it
  // read once per read that finds it new; a failed mark says why and leaves it new.
  const briefObject = () => {
    if (!DOC?.brief) return null;
    const o = { id: `brief-page:${ID}`, type: 'brief page', item: +ID, label: DOC.item.title, new: !!DOC.brief.new, source: DOC.brief.source };
    C.put(o); return o;
  };
  // The mark moves the item's revision: the item is read again, or Details writes at the old one and is refused as stale.
  // It sends the sha256 of the text this page shows: a brief that grew since stays new (`changed`), never read unseen.
  // Until the read after the mark lands, Details holds the old revision: it leaves the row meanwhile (sd:11216 lane review).
  const markRead = () => { T = []; TD.renderDetails(); return S.post('/api/briefs/read', { items: [{ item: +ID, sha256: DOC.brief.sha256 }] }).then(async out => {
    const grew = (out?.changed || []).length > 0;
    if (!grew) DOC.brief.new = false;
    await TD.readDet(ID, true);
    // Lane review of sd:11216: Details holds the revision the mark moved; with no fresh read it leaves the row, and
    // Details says it was not read, with Read again, rather than offer writes the server refuses as stale.
    if (TD.DET.failed[ID]) { T = []; S.toast(`#${ID} was not read again: ${TD.DET.failed[ID]}`); }
    draw(); TD.renderDetails();
    if (grew) throw new Error(`#${ID} grew since this page read it; it stays new, the page now shows the new text`);
    return `Read · #${ID}`;
  }, e => { if (DOC?.row) { T = [TD.shape(DOC.row)]; TD.renderDetails(); } throw e; }); };
  if (MARKS) C.register(
    { id: 'item.brief.read', on: 'brief page', label: 'Mark read', does: 'Marks the brief read; it reads new again when its text grows.', key: 'm', risk: 'safe',
      when: o => o.new || 'read already', cli: () => 'no sd verb: the dashboard writes fields.read (POST /api/briefs/read)', run: () => markRead() });
  C.register(
    { id: 'item.brief.task', on: 'brief page', label: 'Make task', does: 'Opens Capture with the brief\'s title, to file it as a task.', key: 'k', risk: 'safe',
      cli: o => `sd task add --priority 3 ${S.shq(o.label)}`, run: o => { S.capture(o, o.label); return 'Check the title, then Capture'; } },
    { id: 'item.brief.source', on: 'brief page', label: 'Open source', does: 'Opens the source the brief names in its frontmatter.', key: 's', risk: 'safe', executes: false,
      when: o => !!o.source || 'the brief names no source', cli: o => `open ${S.shq(o.source)}`,
      run: o => { window.open(o.source, '_blank', 'noopener'); return 'Source opens'; } });
  // A press writes one row and the item is read again. A refusal reads it again too: the control was offered on an older reading.
  const press = (o, action) => S.post('/api/tasks/preview', { item: o.item, action }).then(async () => { await load(false); },
    async e => { if (!e.status) e.unknown = true; if (e.stale || e.unknown) await load(false); throw e; });
  const turns = o => o.turns.length ? o.turns.join('; ') : 'it names no page, route or job';
  C.register(...[
    { action: 'start', label: 'Start preview', risk: 'safe', does: 'Names the item in its repository\'s preview. That preview shows the item\'s pages once SD_PREVIEW names it too.' },
    { action: 'stop', label: 'Stop preview', risk: 'safe', does: 'Takes the item out of its repository\'s preview. It changes no code and no data.' },
    { action: 'on', label: 'Turn on for everyone', risk: 'confirm', does: 'Adds the item to sd.preview, so every dashboard shows its pages after a restart.',
      consequence: o => `Turns on sd:${o.item} for everyone: ${turns(o)}. A page shows once the dashboard restarts.` },
    { action: 'off', label: 'Turn off', risk: 'confirm', does: 'Takes the item out of sd.preview, so its pages hide again after a restart.',
      consequence: o => `Turns off sd:${o.item} for everyone: ${turns(o)}. A page hides once the dashboard restarts.` },
  ].map(({ action, ...c }) => ({ ...c, id: `item.preview.${action}`, on: 'preview', when: o => o.controls[action].why || true,
    cli: () => 'no sd verb: sd replaces the whole row, so a copied line would undo a change made since', run: o => press(o, action) })));
  // A read that failed leaves the page's last reading, named; the first one that failed draws why in its place.
  async function load(mark = true) {
    if (!ID) { draw(); TD.renderDetails(); return false; }
    await TD.readDet(ID, true);
    if (TD.DET.failed[ID]) { if (!DOC) draw(); else S.toast(`#${ID} was not read again: ${TD.DET.failed[ID]}`); TD.renderDetails(); return false; }
    if (mark && MARKS && DOC?.brief?.new) await markRead().catch(e => S.toast(`#${ID} was not marked read: ${e.message}`));
    return true;
  }
  // Below 1240 Details is a closed bottom sheet: this button opens it, as a row click does on Tasks.
  $('open-details').addEventListener('click', () => window.shell.openPane('tab-details'));
  window.PAGE_AGAIN = { title: 'Read the item again', run: () => load() };
  // A note filed through capture moves the item's notes and revision: read it again, or the next edit is stale (sd:11382).
  // That read marks nothing: a brief that grew while the page was open stays new, and Mark read is the operator's (sd:15979).
  // A feedback is an item of its own: this one is not read again (sd:15969).
  window.SHELL_CAPTURE = async o => { const said = await window.shell.fileCapture(o); if (o.kind !== 'feedback') await load(false); return said; };
  draw();
  load();
});
