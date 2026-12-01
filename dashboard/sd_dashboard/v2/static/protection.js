// GitHub > Protection (sd:11202, Health > GitHub until then): each registered repo's branch protection and each public
// managed repo's secret scanning, as the nightly sd shadow sync stored them (/api/github/protection,
// health_screen.github_part); the read calls no GitHub API. It reads when the view first shows, and on Read again and
// after Refresh from GitHub ends (github.js calls githubProtection.again()) from any view: its `attention`, the GitHub
// badge, counts the open Dependabot alerts too. Protection is one table, a repo a row and a check a column, as
// Health's matrix table was; unknown is not protected, so an unread repo shows no cell. Security is a row per finding.
// The Dependabot alerts are the Dependabot view's alone. A failed read, or an area not read, says so in place of its table.
// A row the server moved to an area's `snoozed` (Snooze or Ignore on Health, sd:1896, sd:5470; the page stays health) is
// listed under the view by snooze.js with its Unsnooze or Unignore; a repo column says it is snoozed. The count leaves it out.
(() => {
  const { html, put, plural } = window.markup;
  const $ = id => document.getElementById(id);
  const GLYPH = { warning: '■', caution: '▲', queued: '◌', ok: '●', unknown: '▨' };
  const RANK = { warning: 0, caution: 1, unknown: 2, queued: 3, ok: 4 };
  let started = false, reads = 0;

  const unread = a => html`<p class="why"><b>Not read:</b> ${a.error || a.stale}</p>`;
  const link = (slug, page, text) => html`<a href="https://github.com/${slug}/${page}" target="_blank" rel="noopener noreferrer">${text}</a>`;
  const cell = (r, i) => { const c = r.cells?.[i];
    return html`<td>${r.status === 'unknown' ? 'not read' : c?.[1] === 'gap' ? html`<b>GAP</b> ${c[2]}` : c?.[1] === 'ok' ? 'ok' : '—'}</td>`; };

  function protection(a) {
    if (a.error) return unread(a);
    const x = a.extra || {}, cols = (x.columns || []).map(id => a.rows.find(r => r.id === id) || a.snoozed?.find(r => r.id === id)).filter(Boolean);
    const n = s => cols.filter(r => r.status === s).length;
    const rest = a.rows.filter(r => r.type !== 'branch protection');
    return html`${a.stale ? unread(a) : ''}<p class="why">${n('protected')} protected · ${n('unprotected')} unprotected · ${n('unknown')} unknown${(x.reasons || []).map(r => ` · unknown: ${r}`)}</p>
      ${cols.length ? html`<div class="tile-scroll"><table class="ledger issues protection" aria-labelledby="protection-h">
        <thead><tr><th scope="col">Repository</th><th scope="col">Status</th><th scope="col">Branch</th>${(x.checks || []).map(l => html`<th scope="col">${l}</th>`)}<th scope="col">Reason</th></tr></thead>
        <tbody>${cols.map(r => html`<tr data-id="${r.id}"><th scope="row">${r.slug ? link(r.slug, 'settings/branches', r.slug) : r.facts.Repository}</th><td class="g-${r.state}">${r.status}${r.until ? (r.until === window.snooze.FOREVER ? ' · ignored' : ' · snoozed') : ''}</td><td>${r.branch}</td>
          ${(x.checks || []).map((_, i) => cell(r, i))}<td>${r.reason}</td></tr>`)}</tbody></table></div>` : ''}
      ${rest.length ? findings(rest, 'protection-h', 'settings/branches') : ''}`;
  }
  // Security, and any Protection row that is not a repo's column (no repo registered): the state, the finding, a link.
  const findings = (rows, label, page) => html`<table class="ledger issues" aria-labelledby="${label}">
    <thead><tr><th scope="col"><span class="sr">State</span></th><th scope="col">Finding</th><th scope="col"><span class="sr">Open</span></th></tr></thead>
    <tbody>${[...rows].sort((p, q) => RANK[p.state] - RANK[q.state]).map(r => html`<tr data-id="${r.id}">
      <td class="g-${r.state}"><span aria-hidden="true">${GLYPH[r.state] || GLYPH.unknown}</span><span class="sr">${r.state}</span></td>
      <td class="what">${r.what}<span class="detail"> · ${r.detail}</span></td>
      <td>${r.slug ? link(r.slug, page, 'Open on GitHub') : ''}</td></tr>`)}</tbody></table>`;
  const security = a => a.error ? unread(a) : html`${a.stale ? unread(a) : ''}${a.rows.length ? findings(a.rows, 'security-h', 'security/secret-scanning') : html`<p class="why">No row.</p>`}`;

  function draw(d) {
    const of = id => (d.areas || []).find(a => a.id === id);
    const prot = of('prot'), sec = of('sec');
    if (d.error || !prot || !sec) {
      window.shell.view?.count?.('protection', null);
      put($('protection-tally'), html``);
      put($('protection'), html`<p class="why">Protection was not read: ${d.error || 'the answer had no Protection or Security area'}</p>`);
      put($('security'), html``);
      put($('protection-snoozed'), html``);
      return;
    }
    const loud = [...prot.rows, ...sec.rows].filter(r => r.state === 'warning' || r.state === 'caution').length;
    const hidden = [...(prot.snoozed || []), ...(sec.snoozed || [])];
    hidden.forEach(r => window.shell.commands.put(window.snooze.object(r)));
    // sd:11372: an area whose collector failed has no rows, so its findings are unknown: no count, and the tally names
    // it rather than "nothing wants you".
    const unreadNames = d.areas.filter(a => a.error).map(a => a.name || a.id);
    const missed = unreadNames.length ? `${unreadNames.join(' and ')} not read` : '';
    window.shell.view?.count?.('protection', missed ? null : loud);
    put($('protection-tally'), html`${[loud ? plural(loud, 'finding') : missed ? '' : 'nothing wants you', missed].filter(Boolean).join(' · ')}${hidden.length ? ` · ${hidden.length} snoozed` : ''}${d.read ? html` · read <time class="rel" datetime="${d.read}"></time>` : ''}`);
    window.snooze.draw($('protection-snoozed'), hidden);
    put($('protection'), protection(prot));
    put($('security'), security(sec));
  }
  async function load() {
    const n = ++reads; started = true;
    let doc;
    try { doc = await window.shell.getJSON('/api/github/protection'); } catch (e) { doc = { error: e.message }; }
    if (n !== reads) return; // of overlapping reads only the newest draws
    draw(doc);
    // The read's attention is the GitHub badge (github.py): a reread moves it, as Health's did.
    if (doc && doc.attention) window.shell.attention?.(doc.attention);
  }
  // Unsnooze and Unignore only: these rows carry no Snooze or Ignore here (Health had them until sd:11202).
  document.addEventListener('DOMContentLoaded', () => window.snooze.register(window.shell.commands, { page: 'health', types: [], ignore: true, reread: () => load() }));
  document.addEventListener('shell:view', e => { if (e.detail && e.detail.id === 'protection' && !started) load(); });
  window.githubProtection = { again: () => load() };
})();
