// Settings (sd:3438): the theme buttons are theme.js's; this script wires the sections width to shell.railWidth (sd:3445)
// and says Saved after a change. Plugins (sd:12087) lists each registered plugin's declared keys, and (sd:15418) each
// plugin with Update and Remove, the Install list, and the Restart a change needs. Fleet (sd:3989) lists the sd.* keys one value serves on every machine, Sweeps (sd:5109)
// the Run sweep settings, and Dashboard (sd:5109) the dashboard lists and the adversarial review's model, from /api/settings.
// It loads before shell.js, so it reads the shell once the page has loaded.
window.PAGE_ATTENTION = { state: 'ok', n: 0, what: 'settings' };
document.addEventListener('DOMContentLoaded', () => {
  const S = window.shell, set = document.getElementById('rail-width'), out = document.getElementById('rail-width-out');
  // A preset's value is its width in px; Default's is empty (tokens.css --rail, 216 px). A dragged width checks no preset.
  // A change autosaves and says so quietly (foundation patterns.md § Forms).
  const show = (w, saved) => {
    for (const r of set.querySelectorAll('input')) r.checked = r.value === (w ? String(w) : '');
    out.textContent = (w ? `${w} px` : 'default, 216 px') + (saved ? ' · Saved' : '');
  };
  set.addEventListener('change', e => show(S.railWidth(e.target.value || null), true));
  // The rail's edge and its keys set the width too; the shell says so once the width is kept.
  document.addEventListener('shell:rail-width', e => show(e.detail, true));
  // theme.js stores the choice on its own click listener; this one only says Saved.
  document.getElementById('theme').addEventListener('click', e => {
    if (e.target.closest('[data-theme-choice]')) document.getElementById('theme-saved').textContent = 'Saved';
  });
  show(S.railWidth());
  sections(S);
});

// Fleet (sd:3989), Sweeps and Dashboard (sd:5109), from one read of /api/settings. A single value autosaves through its
// section's POST and says Saved, or names the value the set replaced when it is not the one shown. A refusal keeps what
// was typed and says why. A set past its bound has an unknown outcome, and a row changed since the read refuses (409):
// either way the row says so, and the page reads the values again. A row post names the row value shown; an empty value
// unsets. A list (lines) saves on its Save button through /api/settings/list with the digest of what the page showed; a
// text its grammar refuses keeps what was typed and names each problem.
function sections(S) {
  const { html, put } = window.markup;
  const SECTIONS = {
    fleet: { post: '/api/settings/fleet', name: k => `sd.${k.key}`, ok: 'One value serves every machine. A change saves at once.' },
    // sd:12087: each registered plugin's declared keys, named <prefix>.<key>; sd checks the manifest's pattern.
    plugins: { post: '/api/settings/plugin', name: k => k.key, ok: "Each registered plugin's declared settings. A change saves at once." },
    sweeps: { post: '/api/settings/row', name: k => k.key, before: true,
              ok: 'What Run sweep reads on Tasks, for every machine. A change saves at once; an empty value unsets it.' },
    dashboard: { post: '/api/settings/row', name: k => k.key, before: true,
                 ok: 'What the dashboard pages read. A field saves at once; a list saves on Save. Empty unsets.' },
  };
  const SOURCE = { database: 'workflow database', file: 'config.json on this machine', default: 'unset · default applies', unset: 'unset' };
  const LIST_SOURCE = { database: 'workflow database', unset: 'unset' };
  const KEYS = {};
  const field = k => k.choices ? html`<select class="fld" id="f-${k.key}" data-key="${k.key}" aria-labelledby="f-${k.key}-h">${k.value === null ? html`<option value="" selected disabled>unset</option>` : ''}${k.choices.map(c => html`<option value="${c}"${c === k.value ? html` selected` : ''}>${c}</option>`)}</select>`
    : html`<input class="fld" id="f-${k.key}" data-key="${k.key}" type="text" value="${k.value ?? ''}" placeholder="unset" spellcheck="false" autocapitalize="off" autocomplete="off" aria-labelledby="f-${k.key}-h">`;
  const row = (k, name) => k.lines ? html`<li class="list" data-key="${k.key}">
    <div class="what"><h3 id="f-${k.key}-h">${name}</h3><p>${k.description}</p></div>
    <div class="control">
      <textarea class="fld" id="f-${k.key}" data-list="${k.key}" rows="6" placeholder="unset" spellcheck="false" autocapitalize="off" autocomplete="off" aria-labelledby="f-${k.key}-h">\n${k.value ?? ''}</textarea>
      <div class="act"><button class="btn" type="button" data-save="${k.key}">Save</button>
      <span class="src">${k.problem ? `not read: ${k.problem}` : LIST_SOURCE[k.source] || k.source}</span></div>
      <span class="saved" id="f-${k.key}-out" role="status"></span>
    </div></li>` : html`<li data-key="${k.key}">
    <div class="what"><h3 id="f-${k.key}-h">${name}</h3><p>${k.description}</p></div>
    <div class="control">
      ${field(k)}
      <span class="src">${SOURCE[k.source] || k.source}</span>
      <span class="saved" id="f-${k.key}-out" role="status"></span>
    </div></li>`;
  const say = (key, text) => { const out = document.getElementById(`f-${key}-out`); if (out) out.textContent = text; };
  // What a draw would drop: each field whose text is not what its row drew, and what its status says. A key in `said`
  // has its answer, so its field shows the value read.
  const edits = (id, said) => (KEYS[id] || []).filter(k => !(k.key in said)).map(k => ({ k, f: document.getElementById(`f-${k.key}`) }))
    .filter(({ k, f }) => f.value !== k.drawn)
    .map(({ k, f }) => ({ k, text: f.value, status: document.getElementById(`f-${k.key}-out`).textContent,
                          at: document.activeElement === f && [f.selectionStart, f.selectionEnd] }));
  function putBack({ k, text, status, at }) {
    const f = document.getElementById(`f-${k.key}`), typing = at && text !== k.sent;
    f.value = text;
    say(k.key, typing ? 'Not saved yet' : status);
    if (!at) return;
    f.focus();
    f.setSelectionRange?.(...at);
    // The browser fires no change for text a script put back, so leaving the field sends it, unless a change just did.
    if (typing) f.addEventListener('blur', () => { if (f.value !== k.sent) f.dispatchEvent(new Event('change', { bubbles: true })); }, { once: true });
  }
  // `only` names the sections to draw again: a plugin action draws the plugin parts alone, so a list typed and not
  // saved in another section stays as typed (review of build/sd-4700). A section drawn keeps its unsaved fields.
  async function read(said = {}, only = Object.keys(SECTIONS)) {
    let doc;
    try { doc = await S.getJSON('/api/settings'); } catch (err) { doc = { reason: `the page did not read it: ${err.message}` }; }
    for (const [id, section] of Object.entries(SECTIONS).filter(([id]) => only.includes(id))) {
      // An unsaved row stays as it was drawn, with its value and digest, so its save still finds a change made elsewhere.
      // A key the read skipped keeps such a row; a key a whole read leaves out is gone, with its plugin or its manifest.
      const now = doc[id] || [], part = !doc[id] || doc[`${id}_reason`];
      const held = edits(id, said).filter(h => part || now.some(k => k.key === h.k.key)), keys = held.map(h => h.k);
      KEYS[id] = [...now.map(k => keys.find(o => o.key === k.key) || k), ...keys.filter(o => !now.some(k => k.key === o.key))];
      put(document.getElementById(id), html`${KEYS[id].map(k => row(k, section.name(k)))}`);
      for (const k of KEYS[id]) k.drawn = document.getElementById(`f-${k.key}`).value;
      held.forEach(putBack);
      // A read section can still name a part it skipped (one plugin's keys): the note says both.
      document.getElementById(`${id}-note`).textContent = doc[id] ? section.ok + (doc[`${id}_reason`] ? ` Not read: ${doc[`${id}_reason`]}.` : '')
        : `Not read: ${doc[`${id}_reason`] || doc.reason}.`;
    }
    for (const [key, text] of Object.entries(said)) say(key, text);
    drawPlugins(doc);
  }
  // sd:15418: each registered plugin, its description and the commit the dashboard loaded; the Install list; and, while
  // what is registered differs from what the dashboard loaded at its start, the note and the Restart control.
  const declares = a => [a.pages ? 'pages' : '', a.kinds.length ? `kinds: ${a.kinds.join(', ')}` : '',
    a.config.length ? `settings: ${a.config.join(', ')}` : ''].filter(Boolean).join(', ') || 'no pages, kinds or settings';
  const served = p => p.skipped ? `Not served: ${p.skipped}` : !p.loaded ? 'Not loaded yet'
    : p.loaded_head ? `Loaded at ${p.loaded_head.slice(0, 12)}` : 'Loaded, from a folder outside git';
  function drawPlugins(doc) {
    put(document.getElementById('plugin-list'), html`${(doc.installed || []).map(p => html`<li>
      <div class="what"><h3>${p.prefix || p.root}</h3><p>${p.description || 'No description'}</p>
      <p class="src">${p.root}</p><p class="src">${served(p)}</p>${p.problem ? html`<p class="src">${p.problem}</p>` : ''}</div>
      <div class="control act"><button class="btn quiet" type="button" data-update="${p.root}" data-label="${p.prefix || p.root}">Update</button>
      <button class="btn quiet" type="button" data-remove="${p.root}" data-label="${p.prefix || p.root}">Remove</button></div></li>`)}`);
    put(document.getElementById('plugin-install'), html`${(doc.available || []).map(a => html`<li>
      <div class="what"><h3>${a.prefix || a.root}</h3><p>${a.description || 'No description'}</p>
      <p class="src">${a.root}</p><p class="src">Declares ${declares(a)}</p></div>
      <div class="control">${a.why ? html`<span class="src">${a.why}</span>`
        : html`<button class="btn" type="button" data-install="${a.root}">Install</button>`}</div></li>`)}`);
    const changes = doc.restart || [];
    put(document.getElementById('plugin-restart'), changes.length ? html`<p class="note">Restart pending: ${changes.map(c => `${c.name} ${c.change}`).join(', ')}.
      The dashboard reads its plugins when it starts.</p><button class="btn" type="button" data-restart>Restart dashboard</button>` : html``);
  }
  // As in save: only a 4xx says nothing changed; no answer or a 5xx leaves the outcome unknown.
  const failed = (done, err) => err.status && err.status < 500 ? `Not ${done}: ${err.message}` : `Outcome unknown: ${err.message}`;
  const DONE = { add: 'Installed', update: 'Updated', remove: 'Removed' };
  // A row names its plugin by folder: two folders can hold one prefix (sd:2540), and sd takes a prefix as the earlier.
  async function verb(v, name, label = name) {
    const out = document.getElementById('plugins-out');
    if (v === 'remove' && !await S.confirm({ title: `Remove ${label}?`, ok: 'Remove',
      body: 'Its checkout and its settings stay. The dashboard drops its pages at the next restart.' })) return;
    out.textContent = `${{ add: 'Installing', update: 'Updating', remove: 'Removing' }[v]} ${label}…`;
    try {
      await S.post('/api/settings/plugins', { verb: v, name });
      out.textContent = `${DONE[v]} ${label}.`;
    } catch (err) { out.textContent = failed(DONE[v].toLowerCase(), err); }
    await read({}, ['plugins']);
  }
  // The names of the fields whose text differs from what the page drew: a list not saved, or a value sd refused.
  const unsaved = () => [...document.querySelectorAll('[data-list], input[data-key]')].filter(f => f.value !== f.defaultValue)
    .map(f => document.getElementById(`${f.id}-h`).textContent).join(', ');
  // The restart drops open pages for a few seconds: it asks first, then waits for /health to answer from a new process.
  // The reload would drop an unsaved edit, and the new process refuses this page's token, so an edit is saved first.
  async function restart() {
    const out = document.getElementById('plugins-out'), held = unsaved();
    if (held) { out.textContent = `Not restarted: ${held} holds an unsaved edit. Save it, or reload the page to drop it.`; return; }
    if (!await S.confirm({ title: 'Restart the dashboard?', ok: 'Restart',
      body: 'Open pages lose the dashboard for a few seconds while it starts again with the plugins registered now.' })) return;
    let was;
    out.textContent = 'Checking that the dashboard can start again…';
    try { was = await S.post('/api/settings/restart', {}); } catch (err) { out.textContent = failed('restarted', err); return; }
    out.textContent = 'Restarting the dashboard…';
    for (let i = 0; i < 90; i++) {
      await new Promise(done => setTimeout(done, 1000));
      try {
        const health = await (await fetch('/health', { cache: 'no-store' })).json();
        if (health.pid && health.pid !== was.pid) {
          const typed = unsaved();
          if (typed) out.textContent = `Restarted. ${typed} holds an unsaved edit: copy it, then reload the page to save.`;
          else location.reload();
          return;
        }
      } catch (err) { /* down while it restarts */ }
    }
    out.textContent = 'The dashboard did not answer within 90 seconds. Health names its kickstart line.';
  }
  const on = (id, f) => document.getElementById(id).addEventListener('click', f);
  on('plugin-list', e => {
    const up = e.target.closest?.('[data-update]'), rm = e.target.closest?.('[data-remove]');
    if (up) verb('update', up.dataset.update, up.dataset.label); else if (rm) verb('remove', rm.dataset.remove, rm.dataset.label);
  });
  on('plugin-install', e => { const b = e.target.closest?.('[data-install]'); if (b) verb('add', b.dataset.install); });
  on('plugin-restart', e => { if (e.target.closest?.('[data-restart]')) restart(); });
  on('plugin-path-add', () => { const path = document.getElementById('plugin-path').value.trim(); if (path) verb('add', path); });
  // One answer for every write: a 409 reads again, another refusal keeps what was typed, a failure past the bound is unknown.
  // A draw can replace the row while the write runs, so its status is found again each time.
  async function save(key, shown, post) {
    say(key, 'Saving…');
    let set;
    try { set = await post(); }
    catch (err) {
      if (err.status === 409) return read({ [key]: `Not saved: ${err.message}. The value shown is the one read now.` });
      if (err.status && err.status < 500) return say(key, `Not saved: ${err.message}`);
      return read({ [key]: `Outcome unknown: ${err.message}. The value shown is the one read after.` });
    }
    await read({ [key]: set.was === shown ? 'Saved' : `Saved · it held ${set.was ?? 'unset'}, not ${shown ?? 'unset'} as shown` });
  }
  for (const [id, section] of Object.entries(SECTIONS)) {
    const list = document.getElementById(id);
    list.addEventListener('change', e => {
      const key = e.target.dataset?.key, shown = KEYS[id].find(k => k.key === key);
      if (!shown || shown.lines) return;
      shown.sent = e.target.value;
      save(key, section.before ? shown.row : shown.value,
           () => S.post(section.post, section.before ? { key, value: e.target.value, before: shown.row } : { key, value: e.target.value }));
    });
    list.addEventListener('click', e => {
      const key = e.target.closest?.('[data-save]')?.dataset.save, shown = KEYS[id].find(k => k.key === key);
      if (!shown) return;
      const text = document.getElementById(`f-${key}`).value;
      // The list's `was` is its row; an unset list had none, so Saved compares with the row shown.
      save(key, shown.source === 'database' ? shown.value : null,
           () => S.post('/api/settings/list', { key, text, before: shown.digest }));
    });
  }
  // A link to one row, as Health's and Today's to the status services and usage providers lists (pack sd:9260),
  // names its field: the rows draw after the read, so the browser's own jump to the anchor finds nothing.
  read().then(() => location.hash && document.getElementById(decodeURIComponent(location.hash.slice(1)))?.focus());
}
