// Places (sd:5663): the page of a realm with a report family of its own id, at /places?realm=<id>. It runs before places.js
// and shell.js: it names the page after the realm (SHELL_REALMS, from /ui/sections.js, so the rail marks its entry), and
// points its Overview at /api/place/<id>/overview, which places.js reads when it shows. Its rows are the core pages': each
// link there picks the area (sd:15783). Without ?realm= the page lists the realm places.
(() => {
  const { html } = window.markup;
  const $ = id => document.getElementById(id);
  const ID = /^[a-z0-9][a-z0-9-]*$/;
  const realms = (window.SHELL_REALMS || []).filter(r => ID.test(r.id));
  const id = new URLSearchParams(location.search).get('realm') || '';
  if (!ID.test(id)) {
    const places = realms.filter(r => r.place);
    window.PAGE_STATE = places.length
      ? { kind: 'empty', title: 'Pick an area', text: html`${places.map((r, i) => html`${i ? ' · ' : ''}<a href="/places?realm=${r.id}">${r.label}</a>`)}` }
      : { kind: 'empty', title: 'This area has no page', text: 'It has no report family. Add a report family with its id on Settings: family|<id>|<label>|<icon>|<job>,...' };
    return;
  }
  const realm = realms.find(r => r.id === id);
  // The shell finds the rail entry by [data-section="<label>"]: a label with a quote or a backslash is left to the id.
  // sd:15772: Personal is the framework's own area, in no realm list: what no plugin's area claims.
  const own = id === 'personal';
  const label = own ? 'Personal' : realm && !/["\\]/.test(realm.label) ? realm.label : id;
  document.body.dataset.page = label;
  document.body.dataset.place = id;
  document.title = `${label} · system`;
  $('title').textContent = label;
  $('subhead').textContent = own ? 'Your own area: what no plugin\'s area claims.' : !realm ? `dashboard.realms names no area ${id}, or it was not read.`
    : realm.place ? `The area ${label}.`
    : `Not in the rail: dashboard.report_families has no family ${id}.`;
  document.querySelectorAll('[data-place-view]').forEach(b => { b.dataset.api = `/api/place/${id}/${b.dataset.placeView}`; });
  // An area no plugin page stands for is in no Area pick: the core pages place its rows under Personal (places.placer), by
  // the operator's ruling on sd:15772. The links open Personal, so the page says that other rows stand there too.
  const picked = (window.SHELL_AREAS || []).some(a => a.id === id) ? id : 'personal';
  document.querySelectorAll('[data-area-pick]').forEach(a => { a.dataset.areaPick = picked; });
  if (picked !== id) $('lists-pick').textContent = `No plugin page stands for ${label}, so its rows count as Personal. These open Personal, which holds other rows too:`;
  $('lists').hidden = false;
  // Read again (sd:5638): the shell's head button reads the shown view again (places.js, which loads after this script).
  window.PAGE_AGAIN = { title: 'Read the shown view again', run: () => window.places.again() };
})();
