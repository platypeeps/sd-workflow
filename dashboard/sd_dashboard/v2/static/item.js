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

  function draw() {
    if (!DOC) {
      $('title').textContent = ID ? `#${ID}` : 'No item';
      put($('item'), html`<p class="why">${!ID ? 'This address names no item: /items/ takes an item number.'
        : TD.DET.failed[ID] ? `#${ID} was not read: ${TD.DET.failed[ID]}. Read again tries again.` : `Reading #${ID}…`}</p>`);
      return;
    }
    const it = DOC.item, t = T[0], text = TD.DET.body[ID]?.text;
    document.title = `#${it.id} ${it.title} · system`;
    $('title').textContent = `#${it.id} ${it.title}`;
    $('sub').textContent = [it.kind, TD.slabel(t.status), t.p ? `P${t.p}` : '', t.repo, t.due ? `due ${t.due}` : ''].filter(Boolean).join(' · ');
    put($('item'), window.itemView.article(DOC, text));
  }
  // A read that failed leaves the page's last reading, named; the first one that failed draws why in its place.
  async function load() {
    if (!ID) { draw(); TD.renderDetails(); return false; }
    await TD.readDet(ID, true);
    if (TD.DET.failed[ID]) { if (!DOC) draw(); else S.toast(`#${ID} was not read again: ${TD.DET.failed[ID]}`); TD.renderDetails(); return false; }
    return true;
  }
  // Below 1240 Details is a closed bottom sheet: this button opens it, as a row click does on Tasks.
  $('open-details').addEventListener('click', () => window.shell.openPane('tab-details'));
  window.PAGE_AGAIN = { title: 'Read the item again', run: load };
  // A note filed through capture moves the item's notes and revision: read it again, or the next edit is stale (sd:11382).
  window.SHELL_CAPTURE = async o => { const said = await window.shell.fileCapture(o); await load(); return said; };
  draw();
  load();
});
