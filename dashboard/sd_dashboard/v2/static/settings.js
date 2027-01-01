// Settings (sd:3438): the theme buttons are theme.js's; this script wires the sections width to shell.railWidth (sd:3445)
// and says Saved after a change. Plugins (sd:12087) lists each registered plugin's declared keys, and (sd:15418) each
// plugin with Update and Remove, the Install list, and the Restart a change needs. Fleet (sd:3989) lists the sd.* keys one value serves on every machine,
// and Dashboard (sd:5109) the dashboard lists and the adversarial review's model, from /api/settings.
// It loads before shell.js, so it reads the shell once the page has loaded.
window.PAGE_ATTENTION = { state: 'ok', n: 0, what: 'settings' };
// sd:15772: one view per registered plugin, under Plugins in the rail, sorted by name (SHELL_INSTALLED). Its id carries `p-`, so
// no prefix meets a core view's; its key is a digit, as several plugins share a first letter.
const PLUGINS = (window.SHELL_INSTALLED || []).filter(p => /^[a-z]{2,8}$/.test(p.id)).sort((a, b) => String(a.label).localeCompare(String(b.label), undefined, { sensitivity: 'base', numeric: true }));
// Sidebar, right after General (operator 2026-12-24): the order of each rail group's dashboards, a view of its own.
window.PAGE_VIEWS = [{ id: 'general', label: 'General' }, { id: 'sidebar', label: 'Sidebar' }, { id: 'plugins', label: 'Plugins' },
  ...PLUGINS.map((p, i) => ({ id: `p-${p.id}`, label: p.label, key: '123456789'[i] || '-', under: 'plugins' }))];
{
  const { html, put } = window.markup;
  put(document.getElementById('plugin-views'), html`${PLUGINS.map(p => html`<div id="view-p-${p.id}" hidden>
    <ul class="settings" id="about-${p.id}"></ul>
    <section class="group" aria-labelledby="keys-${p.id}-h"><h2 class="label" id="keys-${p.id}-h">Settings</h2>
      <p class="note" id="keys-${p.id}-note"></p>
      <ul class="settings" id="plugins-${p.id}"></ul><ul class="settings" id="dashboard-${p.id}"></ul></section></div>`)}`);
}
document.addEventListener('DOMContentLoaded', () => {
  const S = window.shell, out = document.getElementById('widths-out');
  // Operator 2026-12-24: the widths are dragged at the panels' edges (shell.js), not picked from presets; this row shows
  // the two kept widths and resets both. A change autosaves and says so quietly (foundation patterns.md § Forms).
  const px = w => (w ? `${w} px` : 'default');
  const show = saved => { out.textContent = `Sections ${px(S.railWidth())}, panel ${px(S.paneWidth())}` + (saved ? ' · Saved' : ''); };
  document.getElementById('widths-reset').addEventListener('click', () => { S.railWidth(null); S.paneWidth(null); show(true); });
  // The shell says so once a dragged width is kept.
  ['shell:rail-width', 'shell:pane-width'].forEach(t => document.addEventListener(t, () => show(true)));
  // theme.js stores the choice on its own click listener; this one only says Saved.
  document.getElementById('theme').addEventListener('click', e => {
    if (e.target.closest('[data-theme-choice]')) document.getElementById('theme-saved').textContent = 'Saved';
  });
  show();
  const SUB = { general: "Fleet and Dashboard settings serve every machine. This machine's and this browser's stay on each.",
    plugins: 'What extends the framework: install, update and remove.' };
  document.addEventListener('shell:view', e => {
    const p = PLUGINS.find(x => `p-${x.id}` === e.detail.id);
    document.querySelector('h1').textContent = p ? `${p.label} settings` : e.detail.id === 'plugins' ? 'Plugins' : e.detail.id === 'sidebar' ? 'Sidebar settings' : 'General settings';
    document.getElementById('subhead').textContent = p ? `The ${p.id} plugin.` : SUB[e.detail.id];
  });
  sections(S);
});

// Fleet (sd:3989) and Dashboard (sd:5109), from one read of /api/settings. A single value autosaves through its
// section's POST and says Saved, or names the value the set replaced when it is not the one shown. A refusal keeps what
// was typed and says why. A set past its bound has an unknown outcome, and a row changed since the read refuses (409):
// either way the row says so, and the page reads the values again. A fleet or row post names the value shown
// (sd:15942); an empty row value unsets. A list (lines) saves on its Save button through /api/settings/list with the digest of what the page showed; a
// text its grammar refuses keeps what was typed and names each problem.
// FIRST is the page's first read of /api/settings: the Sidebar view saves against the row it held (sd:15865).
let FIRST;
function sections(S) {
  const { html, put } = window.markup;
  const SECTIONS = {
    fleet: { post: '/api/settings/fleet', name: k => `sd.${k.key}`, before: true, ok: 'One value serves every machine. A change saves at once.' },
    // sd:16666: the sd.* keys in this machine's config.json that the page sets.
    machine: { post: '/api/settings/fleet', name: k => `sd.${k.key}`, before: true, ok: doc => `For ${doc.host}, the machine this dashboard runs on; each other machine keeps its own. A change saves at once.` },
    // sd:12087: each registered plugin's declared keys, named <prefix>.<key>; sd checks the manifest's pattern.
    plugins: { post: '/api/settings/plugin', name: k => k.key, ok: "Each registered plugin's declared settings. A change saves at once." },
    dashboard: { post: '/api/settings/row', name: k => k.key, before: true,
                 ok: 'What the dashboard pages read. A field saves at once; a list saves on Save. Empty unsets.' },
  };
  const SOURCE = { database: 'workflow database', file: 'config.json on this machine', default: 'unset · default applies', unset: 'unset' };
  const LIST_SOURCE = { database: 'workflow database', unset: 'unset' };
  const KEYS = {};
  // What the select shows: an unset key the value it reads as, where the row names it (sd:16666).
  const effective = k => k.source === 'default' ? k.value ?? k.default : k.value;
  const field = k => k.choices ? html`<select class="fld" id="f-${k.key}" data-key="${k.key}" aria-labelledby="f-${k.key}-h">${k.choices.includes(effective(k)) ? '' : html`<option value="" selected disabled>${k.value || 'unset'}</option>`}${k.choices.map(c => html`<option value="${c}"${c === effective(k) ? html` selected` : ''}>${c}</option>`)}</select>`
    : html`<input class="fld" id="f-${k.key}" data-key="${k.key}" type="text" value="${k.value ?? ''}" placeholder="unset" spellcheck="false" autocapitalize="off" autocomplete="off" aria-labelledby="f-${k.key}-h">`;
  // sd:15913: sd.status_companions as a picker in place of its text line: a repository, then a box per other repository,
  // ticked for each companion, the ticked ones first. The value is `<repo>=<other>[,<other>]` lines with `;` between, and
  // `sd_db.repos.companions` reads a repository's first line. A tick saves the whole value at once with the picked
  // repository's line changed and no other: every other line stays as stored and in its place, a path the registry does
  // not hold too. REGISTERED is the registry as /api/settings read it; while it is not read, the row is the plain field.
  const COMPANIONS = 'status_companions';
  let REGISTERED = null, PICKED = null, FILTER = '';
  const lines = value => (value || '').split(';').filter(Boolean).map(text => {
    const at = text.indexOf('=');
    return { text, name: at < 0 ? text : text.slice(0, at), others: at < 0 ? [] : text.slice(at + 1).split(',').filter(Boolean) };
  });
  const companionsOf = (value, repo) => [...new Set(lines(value).find(l => l.name === repo)?.others.filter(o => o !== repo))];
  // The value with `others` as `repo`'s line: in the place of its first line, else last. No companion is no line, and a
  // later line of the same repository goes too, or it would become the one read.
  function withCompanions(value, repo, others) {
    const all = lines(value), first = all.findIndex(l => l.name === repo), rest = all.filter(l => l.name !== repo).map(l => l.text);
    const at = first < 0 ? rest.length : first;
    return [...rest.slice(0, at), ...(others.length ? [`${repo}=${others.join(',')}`] : []), ...rest.slice(at)].join(';');
  }
  // Every repository the picker offers: the registered ones, then each the value names that the registry does not hold.
  const offered = value => [...new Set([...REGISTERED, ...lines(value).flatMap(l => [l.name, ...l.others])])];
  const withLine = value => [...new Set(lines(value).map(l => l.name))].filter(r => companionsOf(value, r).length);
  // The repository shown stays picked while the picker offers it: its last companion gone, it is still the one edited.
  const picked = k => (PICKED = offered(k.value).includes(PICKED) ? PICKED : withLine(k.value)[0] || REGISTERED[0]);
  function boxes(k) {
    const repo = picked(k), on = companionsOf(k.value, repo), q = FILTER.trim().toLowerCase();
    const shown = [...on, ...offered(k.value).filter(r => r !== repo && !on.includes(r))].filter(r => r.toLowerCase().includes(q));
    return shown.length ? html`${shown.map(r => html`<label class="chk"><input type="checkbox" data-companion="${r}"${on.includes(r) ? html` checked` : ''}> <span>${r}</span>${REGISTERED.includes(r) ? '' : html` <small>not registered</small>`}</label>`)}`
      : html`<p class="src">${q ? 'No repository matches the filter.' : 'No other repository is registered.'}</p>`;
  }
  function picker(k, name) {
    const repo = picked(k), has = withLine(k.value), none = offered(k.value).filter(r => !has.includes(r));
    const group = (label, repos) => repos.length ? html`<optgroup label="${label}">${repos.map(r => html`<option value="${r}"${r === repo ? html` selected` : ''}>${r}${REGISTERED.includes(r) ? '' : ' (not registered)'}</option>`)}</optgroup>` : '';
    return html`<li class="list" data-key="${k.key}">
    <div class="what"><h3 id="f-${k.key}-h">${name}</h3><p>${k.description}</p></div>
    <div class="control">
      <label for="f-${k.key}">Repository</label>
      <select class="fld" id="f-${k.key}" data-companions="repo">${group('With companions', has)}${group('No companions', none)}</select>
      <fieldset class="picks"><legend>Companions</legend>
        <label class="sr" for="f-${k.key}-q">Filter repositories</label>
        <input class="fld" id="f-${k.key}-q" data-companions="filter" type="text" value="${FILTER}" placeholder="Filter repos" spellcheck="false" autocapitalize="off" autocomplete="off">
        <div class="boxes" id="f-${k.key}-list">${boxes(k)}</div>
      </fieldset>
      <span class="src">${SOURCE[k.source] || k.source}</span>
      <span class="saved" id="f-${k.key}-out" role="status"></span>
    </div></li>`;
  }
  const row = (k, name) => k.key === COMPANIONS && REGISTERED?.length ? picker(k, name) : k.lines ? html`<li class="list" data-key="${k.key}">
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
  const mark = (key, text) => { const out = document.getElementById(`f-${key}-out`); if (out) out.textContent = text; return out; };
  // AT is the section of each key drawn. A read that brings a section no rows removes them all, so the answer for a row
  // no longer drawn follows its section's note, which no draw removes: it went nowhere (lane review of sd:15913).
  const AT = {};
  const say = (key, text) => { if (!mark(key, text)) document.getElementById(`${AT[key]}-note`).textContent += ` ${SECTIONS[AT[key]].name({ key })}: ${text.replace(/\.?$/, '.')}`; return text; };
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
    const asked = S.getJSON('/api/settings');
    if (FIRST === undefined) FIRST = asked;
    try { doc = await asked; } catch (err) { doc = { reason: `the page did not read it: ${err.message}` }; }
    // A read that brings no registry (a failed one after a plugin action draws the Plugins part alone) keeps the one
    // held: the Fleet row stays drawn, and its picker still reads it.
    if (Array.isArray(doc.registered)) REGISTERED = doc.registered;
    // sd:15913: the companions box, filter or repository select (sd:15957) that holds the focus as the draw starts gets it
    // back on its new element, the filter with its selection, or the next key is one of the shell's shortcuts. A tick's own
    // memory of the focus is old by now: taken back from a field typed in since, it made that field send what it held.
    const was = document.activeElement, { companion: ticked, companions: part } = was?.dataset || {};
    const caret = [was?.selectionStart, was?.selectionEnd];
    for (const [id, section] of Object.entries(SECTIONS).filter(([id]) => only.includes(id))) {
      // An unsaved row stays as it was drawn, with its value and digest, so its save still finds a change made elsewhere.
      // A key the read skipped keeps such a row; a key a whole read leaves out is gone, with its plugin or its manifest.
      const now = doc[id] || [], part = !doc[id] || doc[`${id}_reason`];
      const held = edits(id, said).filter(h => part || now.some(k => k.key === h.k.key)), keys = held.map(h => h.k);
      KEYS[id] = [...now.map(k => keys.find(o => o.key === k.key) || k), ...keys.filter(o => !now.some(k => k.key === o.key))];
      // A plugin's row is on its own view; one with no view yet (installed since the start) stays in the section's list.
      const home = k => document.getElementById(`${id}-${k.plugin || k.prefix}`) || document.getElementById(id) || document.getElementById('plugin-list');
      const lists = [document.getElementById(id), ...PLUGINS.map(p => document.getElementById(`${id}-${p.id}`))].filter(Boolean);
      const shownKeys = KEYS[id].filter(k => lists.includes(home(k)));
      for (const ul of lists) put(ul, html`${shownKeys.filter(k => home(k) === ul).map(k => row(k, section.name(k)))}`);
      KEYS[id] = shownKeys;
      for (const k of KEYS[id]) { AT[k.key] = id; k.drawn = document.getElementById(`f-${k.key}`).value; }
      held.forEach(putBack);
      // A read section can still name a part it skipped (one plugin's keys): the note says both.
      document.getElementById(`${id}-note`).textContent = doc[id] ? (typeof section.ok === 'function' ? section.ok(doc) : section.ok) + (doc[`${id}_reason`] ? ` Not read: ${doc[`${id}_reason`]}.` : '')
        : `Not read: ${doc[`${id}_reason`] || doc.reason}.`;
    }
    for (const [key, text] of Object.entries(said)) say(key, text);
    if (ticked !== undefined) [...document.querySelectorAll(`#f-${COMPANIONS}-list input`)].find(b => b.dataset.companion === ticked)?.focus();
    if (part) {
      const now = document.getElementById(was.id);
      now?.focus();
      now?.setSelectionRange?.(...caret);
    }
    drawPlugins(doc);
  }
  // sd:15418: each registered plugin, its description and the commit the dashboard loaded; the Install list; and, while
  // what is registered differs from what the dashboard loaded at its start, the note and the Restart control.
  const declares = a => [a.pages ? 'pages' : '', a.kinds.length ? `kinds: ${a.kinds.join(', ')}` : '',
    a.config.length ? `settings: ${a.config.join(', ')}` : ''].filter(Boolean).join(', ') || 'no pages, kinds or settings';
  const served = p => p.skipped ? `Not served: ${p.skipped}` : !p.loaded ? 'Not loaded yet'
    : p.loaded_head ? `Loaded at ${p.loaded_head.slice(0, 12)}` : p.builtin ? 'Loaded' : 'Loaded, from a folder outside git';
  function drawPlugins(doc) {
    const named = p => PLUGINS.find(x => x.id === p.prefix)?.label || p.name || p.prefix || p.root;
    // sd:16113: a plugin that ships in the pack is turned off and on, with no update of its own and nothing to preview.
    const control = p => p.why ? html`<div class="control"><span class="src">${p.why}</span></div>`
      : p.builtin ? html`<div class="control act"><button class="btn quiet" type="button" data-turn="${p.off ? 'on' : 'off'}" data-root="${p.root}" data-label="${named(p)}">Turn ${p.off ? 'on' : 'off'}</button></div>`
      : html`<div class="control act"><button class="btn quiet" type="button" data-update="${p.root}" data-label="${p.prefix || p.root}">Update</button>
      <button class="btn quiet" type="button" data-remove="${p.root}" data-label="${p.prefix || p.root}">Remove</button></div>`;
    const about = (p, own) => html`<li>
      <div class="what">${own ? '' : html`<h3>${PLUGINS.some(x => x.id === p.prefix) ? html`<a href="#view=p-${p.prefix}">${named(p)}</a>` : named(p)}</h3>`}<p>${p.description || 'No description'}</p>
      ${own ? html`<p class="src">${p.root}</p>` : ''}<p class="src">${p.off ? `Off${p.loaded ? ' after the next restart' : ''}` : served(p)}</p>${p.problem ? html`<p class="src">${p.problem}</p>` : ''}</div>
      ${control(p)}</li>`;
    const all = [...doc.installed || [], ...doc.off || []].sort((a, b) => named(a).localeCompare(named(b)));
    put(document.getElementById('plugin-list'), html`${all.filter(p => !p.builtin).map(p => about(p, false))}`);
    put(document.getElementById('plugin-builtin'), html`${all.filter(p => p.builtin).map(p => about(p, false))}`);
    for (const p of PLUGINS) {
      const mine = all.filter(x => x.prefix === p.id && !x.why), none = !document.querySelector(`#plugins-${p.id} li, #dashboard-${p.id} li`);
      put(document.getElementById(`about-${p.id}`), mine.length ? html`${mine.map(x => about(x, true))}` : html`<li><p>Removed. It leaves the sidebar at the next restart.</p></li>`);
      document.getElementById(`keys-${p.id}-note`).textContent = none ? 'This plugin declares no settings.' : 'A field saves at once; a list saves on Save.';
    }
    put(document.getElementById('plugin-repos'), html`${(doc.repos || []).map(r => html`<li>
      <div class="what"><h3>${r.name}</h3><p class="src">${r.url}</p></div>
      <div class="control act"><button class="btn quiet" type="button" data-forget="${r.root}" data-label="${r.name}">Remove</button></div></li>`)}`);
    const offers = doc.available || [], groups = [...new Set(offers.map(a => a.repo || a.root))].sort((a, b) => a.localeCompare(b));
    const tail = path => path.split('/').filter(Boolean).pop();
    put(document.getElementById('plugin-install'), html`${groups.map(g => html`<h3 class="repo">${tail(g)}</h3><ul class="settings">${offers.filter(a => (a.repo || a.root) === g).sort((a, b) => (a.prefix || a.root).localeCompare(b.prefix || b.root)).map(a => html`<li>
      <div class="what"><h3>${a.prefix || a.root}</h3><p>${a.description || 'No description'}</p>
      <p class="src">${a.root}</p><p class="src">Declares ${declares(a)}</p></div>
      <div class="control">${a.why ? html`<span class="src">${a.why}</span>`
        : html`<button class="btn" type="button" data-install="${a.root}">Install</button>`}</div></li>`)}</ul>`)}`);
    const changes = doc.restart || [];
    put(document.getElementById('plugin-restart'), changes.length ? html`<p class="note">Restart pending: ${changes.map(c => `${c.name} ${c.change}`).join(', ')}.
      The dashboard reads its plugins when it starts.</p><button class="btn" type="button" data-restart>Restart dashboard</button>` : html``);
  }
  // As in save: only a 4xx says nothing changed; no answer or a 5xx leaves the outcome unknown.
  const failed = (done, err) => err.status && err.status < 500 ? `Not ${done}: ${err.message}` : `Outcome unknown: ${err.message}`;
  const DONE = { add: 'Installed', update: 'Updated', remove: 'Removed', clone: 'Added', forget: 'Removed' };
  async function turn(way, name, label) {
    const out = document.getElementById('plugins-out');
    out.textContent = `Turning ${way} ${label}…`;
    try {
      await S.post('/api/settings/plugins', { verb: way === 'on' ? 'add' : 'remove', name });
      out.textContent = `Turned ${way} ${label}.`;
    } catch (err) { out.textContent = failed(`turned ${way}`, err); }
    await read({}, ['plugins']);
  }
  // A row names its plugin by folder: two folders can hold one prefix (sd:2540), and sd takes a prefix as the earlier.
  // What the gate's dialog says, as plain lines: the commit, what changes, which files run here, and the manifest's commands.
  const few = (list, n = list.length, more = 0) => [...list.slice(0, n).map(x => `  ${x}`), ...(list.length > n || more ? [`  … ${list.length - n + more} more`] : [])];
  function gate(p, follow) {
    const d = p.declares || {}, runs = (p.files || []).filter(f => f.runs), moved = p.from && p.to !== p.from, n = (p.commits || []).length + (p.more || 0);
    return ['A plugin\'s code runs inside the dashboard, with your rights. Read what comes in.', '',
      moved ? `Commit ${p.from.slice(0, 12)} to ${p.to.slice(0, 12)}: ${n} ${n === 1 ? 'commit' : 'commits'}${p.back ? `, and ${p.back} taken back` : ''}, ${p.files_total} ${p.files_total === 1 ? 'file' : 'files'}, ${p.runs} of them ${p.runs === 1 ? 'runs' : 'run'}.`
        : `Commit ${p.to ? p.to.slice(0, 12) : 'none'}${p.dirty ? ', with changes not committed' : ''}.`,
      ...few(p.commits || [], 8, p.more), ...(runs.length ? ['Files that run:', ...few(runs.map(f => `${f.change} ${f.path}`), 12)] : []),
      ...(p.verb === 'add' ? (d.code?.length ? [`Code the dashboard runs (${d.code_total} files):`, ...few(d.code, 8, d.code_total - d.code.length)] : ['It adds no dashboard code.']) : []),
      // sd:15928: every one of these runs or is followed, so none is cut to a count; the dialog's body scrolls.
      ...(d.commands?.length ? ['Commands it may run:', ...few(d.commands)] : []),
      // sd:15862: what the next sd_install.py --user copies for the agents, or links beside the sd commands.
      ...[['skills', 'Skills it installs for your agents:'], ['agents', 'Agents it installs:'], ['bin', 'Commands it puts on your PATH:']]
        .flatMap(([k, says]) => d[k]?.length ? [says, ...few(d[k])] : []),
      ...(p.moves?.length ? [`Also moves ${p.moves.join(', ')}: they share this checkout.`] : []), ...(p.note ? [p.note] : []),
      follow ? 'It then follows Latest: the hub\'s refresh job moves it to each new commit without asking. Pick a version to pin it.'
        : moved || p.verb === 'update' ? 'Its checkout is then pinned at this commit until you update it here.' : 'The dashboard loads it at the next restart, as the folder stands.'].join('\n');
  }
  const previewOf = (v, name, commit) => S.getJSON(`/api/settings/plugins/preview?verb=${v}&name=${encodeURIComponent(name)}${commit ? `&commit=${commit}` : ''}`);
  async function verb(v, name, label = name) {
    const out = document.getElementById('plugins-out');
    if (v === 'remove' && !await S.confirm({ title: `Remove ${label}?`, ok: 'Remove',
      body: 'Its checkout and its settings stay. The dashboard drops its pages at the next restart.' })) return;
    if (v === 'forget' && !await S.confirm({ title: `Remove the repository ${label}?`, ok: 'Remove', body: 'Moves the clone into .removed beside the added repositories on this machine: nothing is deleted. A repository with an installed plugin, a changed or ignored file, an unpushed commit, an annotated tag its remote does not hold or a stash stays.' })) return;
    // sd:15772, the install gate: Install and Update first show what comes in, and run at that commit only. Version picks
    // what comes in: Latest, the default, or one of the newest tags; each version's preview is read before the dialog opens.
    let commit, follow = false;
    if (v === 'add' || v === 'update') {
      out.textContent = `Reading what ${v === 'add' ? 'installing' : 'updating'} ${label} brings in…`;
      let p;
      try { p = await previewOf(v, name); }
      catch (err) { out.textContent = failed(DONE[v].toLowerCase(), err); return; }
      // Each version is one choice: Latest follows new commits, a tag pins. Two of them may name one commit. A Latest
      // that does not read is left out with its reason, and the others are still offered (sd:15933).
      const all = p.why ? {} : { [p.to]: p }, versions = p.versions || [];
      await Promise.all([...new Set(versions.map(x => x.commit))].filter(c => !all[c]).map(c => previewOf(v, name, c).then(q => { if (!q.why) all[c] = q; }, () => {})));
      const key = x => `${x.follow ? 'follow' : 'pin'}:${x.commit}`, offered = versions.filter(x => all[x.commit]);
      if (p.why && !offered.length) { out.textContent = `Not ${DONE[v].toLowerCase()}: ${p.why}`; return; }
      const now = offered.find(x => x.commit === p.from && x.follow === p.following);
      const options = offered.map(x => ({ value: key(x), label: `${x.label} · ${x.commit.slice(0, 12)} · ${x.follow ? 'follows new commits' : 'pinned'}${x === now ? ' · as now' : ''}` }));
      const pick = vals => offered.find(x => key(x) === vals?.version) || offered[0] || { commit: p.to, follow: p.verb === 'add' && p.following };
      const said = await S.ask({ title: `${v === 'add' ? 'Install' : 'Update'} ${label}?`, ok: v === 'add' ? 'Install' : 'Update', danger: false,
        fields: options.length > 1 || p.why ? [{ name: 'version', label: 'Version', options, value: options[0].value }] : [],
        body: vals => (p.why ? `Latest is not offered: ${p.why}\n\n` : '') + gate(all[pick(vals).commit] || p, pick(vals).follow) });
      if (!said.yes) { out.textContent = ''; return; }
      const chosen = pick(said.values);
      if (v === 'update' && chosen === now) { out.textContent = `${label} is at ${chosen.commit.slice(0, 12)} already${chosen.follow ? ', and follows Latest' : ', pinned'}.`; return; }
      commit = chosen.commit; follow = chosen.follow;
    }
    out.textContent = `${{ add: 'Installing', update: 'Updating', remove: 'Removing', clone: 'Adding', forget: 'Removing' }[v]} ${label}…`;
    try {
      const done = await S.post('/api/settings/plugins', commit === undefined ? { verb: v, name } : { verb: v, name, commit, ...(follow ? { follow: true } : {}) });
      // A removed repository is moved aside, never deleted (sd:15862): the answer says where its clone is.
      out.textContent = v === 'forget' && done?.said?.length ? `${DONE[v]} ${label}: ${done.said.join(' ')}` : `${DONE[v]} ${label}.`;
      if (v === 'clone') document.getElementById('repo-url').value = '';
    } catch (err) { out.textContent = failed(DONE[v].toLowerCase(), err); }
    await read({}, ['plugins']);
  }
  // The page outside its lists: a plugin's rows sit on its own view, so one listener serves them all.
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
    out.textContent = 'The dashboard did not answer within 90 seconds. In a terminal, dashboard.sh health says why.';
  }
  const on = (id, f) => document.getElementById(id).addEventListener('click', f);
  on('main', e => {
    const gone = e.target.closest?.('[data-forget]'); if (gone) return verb('forget', gone.dataset.forget, gone.dataset.label);
    const sw = e.target.closest?.('[data-turn]'); if (sw) return turn(sw.dataset.turn, sw.dataset.root, sw.dataset.label);
    const up = e.target.closest?.('[data-update]'), rm = e.target.closest?.('[data-remove]');
    if (up) verb('update', up.dataset.update, up.dataset.label); else if (rm) verb('remove', rm.dataset.remove, rm.dataset.label);
  });
  on('plugin-install', e => { const b = e.target.closest?.('[data-install]'); if (b) verb('add', b.dataset.install); });
  on('plugin-restart', e => { if (e.target.closest?.('[data-restart]')) restart(); });
  on('plugin-get', () => { document.getElementById('install-h').scrollIntoView(); document.querySelector('#plugin-install button, #plugin-path')?.focus({ preventScroll: true }); });
  on('repo-add', () => { const url = document.getElementById('repo-url').value.trim(); if (url) verb('clone', url); });
  on('plugin-path-add', () => { const path = document.getElementById('plugin-path').value.trim(); if (path) verb('add', path); });
  // One answer for every write: a 409 reads again, another refusal keeps what was typed, a failure past the bound is unknown.
  // A draw can replace the row while the write runs, so its status is found again each time. Answers what the row says.
  async function save(key, shown, post) {
    mark(key, 'Saving…');
    const again = async text => { await read({ [key]: text }); return text; };
    let set;
    try { set = await post(); }
    catch (err) {
      if (err.status === 409) return again(`Not saved: ${err.message}. The value shown is the one read now.`);
      if (err.status && err.status < 500) return say(key, `Not saved: ${err.message}`);
      return again(`Outcome unknown: ${err.message}. The value shown is the one read after.`);
    }
    return again(set.was === shown ? 'Saved' : `Saved · it held ${set.was ?? 'unset'}, not ${shown ?? 'unset'} as shown`);
  }
  for (const [id, section] of Object.entries(SECTIONS)) {
    const list = document.getElementById('main');
    list.addEventListener('change', e => {
      const key = e.target.dataset?.key, shown = KEYS[id]?.find(k => k.key === key);
      if (!shown || shown.lines) return;
      shown.sent = e.target.value;
      save(key, shown.value, () => S.post(section.post, { key, value: e.target.value, ...(section.before ? { before: shown.value } : {}) }));
    });
    list.addEventListener('click', e => {
      const key = e.target.closest?.('[data-save]')?.dataset.save, shown = KEYS[id]?.find(k => k.key === key);
      if (!shown) return;
      const text = document.getElementById(`f-${key}`).value;
      // The list's `was` is its row; an unset list had none, so Saved compares with the row shown.
      save(key, shown.source === 'database' ? shown.value : null,
           () => S.post('/api/settings/list', { key, text, before: shown.digest }));
    });
  }
  // sd:15913, the companions picker: a repository picked or a filter typed draws the boxes again and saves nothing. A tick
  // saves under the repository picked when it was made, one save at a time, each on a read of its own, so a second tick
  // builds on the value the first one left. A save the row did not take (save says why) leaves the box as the row holds it.
  // A queued tick holds its repository, companion and state, and needs no row: a read since may have drawn none. A tick
  // that did not save is named after what each later one of the same queue says, until a tick starts a new queue (sd:15957).
  const companions = () => (KEYS.fleet || []).find(k => k.key === COMPANIONS);
  const drawBoxes = k => put(document.getElementById(`f-${COMPANIONS}-list`), boxes(k));
  let ticks = Promise.resolve(), waiting = 0, unsavedTicks = [];
  document.getElementById('main').addEventListener('input', e => {
    const k = companions();
    if (k && e.target.dataset?.companions === 'filter') { FILTER = e.target.value; drawBoxes(k); }
  });
  document.getElementById('main').addEventListener('change', e => {
    const k = companions(), box = e.target, path = box.dataset?.companion;
    if (!k) return;
    // The select holds the row's id, so the pick is also what the row drew: a read after another row's save keeps it.
    if (box.dataset?.companions === 'repo') { PICKED = k.drawn = box.value; drawBoxes(k); return; }
    if (path === undefined) return;
    const repo = picked(k), on = box.checked;
    if (!waiting++) unsavedTicks = [];
    ticks = ticks.then(async () => {
      // The value a tick changes is the one read now, never the one the page drew: a line another session changed since
      // would go back to what the page first saw. A read that fails saves nothing and says why, as a refused save does.
      const fresh = await S.getJSON('/api/settings').then(
        doc => (doc.fleet || []).find(x => x.key === COMPANIONS) || { why: doc.reason || 'it holds no such row' }, err => ({ why: err.message }));
      let text;
      if (fresh.why) text = say(COMPANIONS, `Not saved: the value was not read again first: ${fresh.why}`);
      else {
        const others = companionsOf(fresh.value, repo).filter(o => o !== path);
        const value = withCompanions(fresh.value, repo, on ? [...others, path] : others);
        text = await save(COMPANIONS, fresh.value, () => S.post(SECTIONS.fleet.post, { key: COMPANIONS, value, before: fresh.value }));
      }
      box.checked = companionsOf(companions()?.value, repo).includes(path);
      return text;
    }).catch(err => say(COMPANIONS, `Outcome unknown: ${err.message}`)).then(text => {
      waiting -= 1;
      if (unsavedTicks.length) say(COMPANIONS, `${text.replace(/\.$/, '')}. Earlier, ${unsavedTicks.join('. ')}`);
      if (!text.startsWith('Saved')) unsavedTicks.push(`${path} under ${repo}: ${text.replace(/\.$/, '')}`);
    });
  });
  // A link to one row, as Machines' and Today's to the status services and usage providers lists (pack sd:9260),
  // names its field: the rows draw after the read, so the browser's own jump to the anchor finds nothing.
  read().then(() => {
    const at = location.hash ? document.getElementById(decodeURIComponent(location.hash.slice(1))) : null, view = at?.closest('[id^="view-"]');
    if (view && at !== view) S.view.show(view.id.slice(5));
    at?.focus();
  });
}

// Sidebar order (sd:15772), the Sidebar view: each rail group's dashboards with Up and Down. A move shows in the rail at once and saves the
// moved list's line to dashboard.rail_order through /api/settings/list, as the Dashboard list's Save does, with the digest of
// the row this page read. An entry the row does not name follows the named ones, so a new plugin's dashboard still shows. An entry
// with two or more sub-entries (the pages under it) lists them indented under its own row, and a plugin dashboard with two
// or more views lists those the same way; both are saved as one line under the entry's name. The group with no name (Settings, Help) is not moved here.
document.addEventListener('DOMContentLoaded', () => {
  const { html, put } = window.markup, S = window.shell, KEY = 'dashboard.rail_order';
  const box = document.getElementById('order'), out = document.getElementById('order-out');
  const groups = () => [...document.querySelectorAll('#sections > div')].filter(d => d.querySelector(':scope > .label'))
    .map(d => ({ name: d.querySelector(':scope > .label').textContent, list: d.querySelector(':scope > ul') }));
  const nameOf = li => li.querySelector(':scope > a[data-section]')?.dataset.section;
  const names = g => [...g.list.children].map(nameOf).filter(Boolean);
  // An entry's sub-entry lists: the pages under it, its leading ones first; the shown page's own views are not among them.
  const pagesOf = li => [...li.querySelectorAll(':scope > ul.subnav')].filter(u => / pages$/.test(u.getAttribute('aria-label') || ''));
  const subs = li => pagesOf(li).flatMap(u => [...u.children].filter(nameOf));
  const parents = () => groups().flatMap(g => [...g.list.children]).filter(li => nameOf(li) && subs(li).length > 1);
  // A plugin dashboard's own views (SHELL_PLUGINS `views`), in the operator's order then as declared: listed under its row
  // when it has two or more. `sub` is 1 for a sub-entry, 'view' for a view; a view's row sits one step deeper than its page's.
  const ORDER = window.SHELL_ORDER || {}, VIEWS = {}, BY_NAME = {};
  // The rail's own default (shell.js subSort): Overview first, then by name (sd:16076).
  const byName = (a, b) => (b === 'Overview') - (a === 'Overview') || a.localeCompare(b, undefined, { sensitivity: 'base', numeric: true });
  for (const p of window.SHELL_PLUGINS || []) if ((p.views || []).length > 1) {
    const mine = Array.isArray(ORDER[p.label]) ? ORDER[p.label] : [], at = n => (mine.indexOf(n) + 1) || mine.length + 1;
    BY_NAME[p.label] = [...p.views].sort(byName);
    VIEWS[p.label] = [...BY_NAME[p.label]].sort((a, b) => at(a) - at(b));
  }
  // sd:15785: a move saves its own list's line among the lines the row holds, and no other: a line for every list pinned
  // them all, so a view or a plugin that came later sat last. A list in its default order (no `list`) is no line. The
  // line takes the place of the one the row had, else it comes last; every other line stays as it was read, a comment too.
  const lineSet = (text, key, list) => {
    const mine = l => { const f = l.split('|').map(x => x.trim()); return f[0] === 'order' && f[1] === key; };
    const lines = text ? text.split('\n') : [], at = lines.findIndex(mine), line = list ? [`order|${key}|${list.join(', ')}`] : [];
    return (at < 0 ? [...lines, ...line] : [...lines.slice(0, at), ...line, ...lines.slice(at + 1).filter(l => !mine(l))]).join('\n');
  };
  const row = (group, sub, deep) => ([n, up, down]) => html`<li${sub ? html` class="${deep ? 'sub deep' : 'sub'}"` : ''}>
      <div class="what"><h3>${n}</h3></div>
      <div class="control act"><button class="btn quiet" type="button" data-move="up" data-group="${group}" data-name="${n}"${sub ? html` data-sub="${sub}"` : ''} aria-label="Move ${n} up"${up ? '' : html` disabled`}>Up</button>
      <button class="btn quiet" type="button" data-move="down" data-group="${group}" data-name="${n}"${sub ? html` data-sub="${sub}"` : ''} aria-label="Move ${n} down"${down ? '' : html` disabled`}>Down</button></div></li>`;
  const edges = list => list.map((n, i) => [n, i > 0, i < list.length - 1]);
  function draw() {
    const views = (n, deep) => edges(VIEWS[n] || []).map(row(n, 'view', deep));
    const under = li => subs(li).length > 1 ? pagesOf(li).flatMap(u => edges([...u.children].map(nameOf).filter(Boolean))).map(e => html`${row(nameOf(li), 1)(e)}${views(e[0], true)}`) : [];
    put(box, html`${groups().map(g => html`<h3 class="repo">${g.name}</h3><ul class="settings">${
      edges(names(g)).map(e => html`${row(g.name)(e)}${views(e[0])}${under([...g.list.children].find(li => nameOf(li) === e[0]))}`)}</ul>`)}`);
  }
  // sd:15865: the row as this page read it, then as each save here left it: its text and that text's digest. A move changes
  // its own line in that text and sends that digest, so a save made elsewhere since is refused and never written over; a
  // fresh digest read for each save let a move erase the other lists' lines. The page's first read of the settings holds
  // the row; when it did not, the row is read at the first move.
  let held = null;
  const rowIn = doc => (doc?.dashboard || []).find(k => k.key === KEY);
  async function readRow() {
    const first = FIRST; FIRST = null;
    const found = rowIn(await Promise.resolve(first).catch(() => null)) || rowIn(await S.getJSON('/api/settings'));
    if (!found) throw new Error('the order setting was not read');
    return { text: found.value || '', digest: found.digest };
  }
  // One save at a time, so a fast second move sends the digest the first one answered. A refusal for a change made
  // elsewhere (409) says so and reloads, as a list's Save reads again; any other failure says so and changes nothing else.
  let queue = Promise.resolve();
  function store(edit) {
    out.textContent = 'Saving…';
    queue = queue.then(async () => {
      held = held || await readRow();
      // The row here changes only once the save answered: a save that failed left its unsaved text for the next move.
      const text = edit(held.text), set = await S.post('/api/settings/list', { key: KEY, text, before: held.digest });
      held = set.digest ? { text, digest: set.digest } : null;
    }).then(() => { out.textContent = 'Saved'; return true; }, err => {
      out.textContent = `Not saved: ${err.message}`;
      if (err.status === 409) location.reload();
      return false;
    });
    return queue;
  }
  box.addEventListener('click', e => {
    const b = e.target.closest('button[data-move]'); if (!b) return;
    const g = groups().find(x => x.name === b.dataset.group);
    if (b.dataset.sub === 'view') {
      const list = VIEWS[b.dataset.group] || [], i = list.indexOf(b.dataset.name), j = i + (b.dataset.move === 'up' ? -1 : 1);
      if (i < 0 || j < 0 || j >= list.length) return;
      [list[i], list[j]] = [list[j], list[i]];
    } else {
      const li = b.dataset.sub ? subs(parents().find(x => nameOf(x) === b.dataset.group) || document.createElement('li')).find(x => nameOf(x) === b.dataset.name)
        : g && [...g.list.children].find(x => nameOf(x) === b.dataset.name);
      if (!li) return;
      if (b.dataset.move === 'up') li.previousElementSibling?.before(li); else li.nextElementSibling?.after(li);
    }
    draw();
    const again = [...box.querySelectorAll('button[data-move]')].filter(x => x.dataset.group === b.dataset.group && x.dataset.name === b.dataset.name && x.dataset.sub === b.dataset.sub);
    (again.find(x => x.dataset.move === b.dataset.move && !x.disabled) || again.find(x => !x.disabled))?.focus();
    // The moved list's line. An entry's holds its sub-entries, then its views: each list reads its own names from the line.
    // The default order is the shell's for a group (railDefault), and Overview first, then by name, for sub-entries and for views.
    const key = b.dataset.group, own = b.dataset.sub ? subs(parents().find(x => nameOf(x) === key) || document.createElement('li')).map(nameOf) : [];
    const list = b.dataset.sub ? [...own, ...(VIEWS[key] || [])] : names(g);
    const usual = b.dataset.sub ? [...[...own].sort(byName), ...(BY_NAME[key] || [])] : (S.railDefault || {})[key] || [];
    store(text => lineSet(text, key, list.join('\n') === usual.join('\n') ? null : list));
  });
  document.getElementById('order-reset').addEventListener('click', () => store(() => '').then(ok => { if (ok) location.reload(); }));
  draw();
});
