// Help (sd:10917): draws /api/help, the phrase table and the help.md sections, each live value as the server read it.
// A value that did not read shows "unknown" and why; the head names every such problem. The page writes nothing.
(() => {
  const { html, put } = window.markup;
  let reads = 0;
  const part = p => p.code != null ? html`<code>${p.code}</code>`
    : p.href ? html`<a href="${p.href}">${p.text}</a>`
    : p.live ? (p.unknown != null ? html`<b>unknown</b> (${p.unknown})` : html`<b>${p.value}</b>`)
    : p.text;
  const parts = list => (list || []).map(part);
  function blocks(list) {
    const out = [];
    let items = [];
    const close = () => { if (items.length) out.push(html`<ul>${items}</ul>`); items = []; };
    (list || []).forEach(b => {
      if (b.kind === 'li') { items.push(html`<li>${parts(b.parts)}</li>`); return; }
      close();
      // sd:11226: a figure is an SVG the dashboard serves; its caption is also its alt text.
      out.push(b.kind === 'img' ? html`<figure class="help-figure"><img src="${b.src}" alt="${b.alt}"><figcaption>${b.alt}</figcaption></figure>`
        : html`<p>${parts(b.parts)}</p>`);
    });
    close();
    return out;
  }
  function draw(doc) {
    const $ = id => document.getElementById(id);
    const rows = doc.phrases || [];
    put($('runs'), rows.length ? html`${rows.map(r => html`<tr><td><b>"${r.phrase}"</b></td><td>${r.does}</td><td>${r.budget}</td><td>${r.mode}</td></tr>`)}`
      : html`<tr><td colspan="4">No phrase read.</td></tr>`);
    // help-sections, not sections: that id is the shell's nav, so drawing into it replaced the nav.
    // sd:12649: a section under a group draws as an h3 after the group's h2; one with no group stays an h2.
    const drawn = [];
    let group;
    (doc.sections || []).forEach((s, i) => {
      if (s.group && s.group !== group) drawn.push(html`<h2 class="help-group" id="${`help-group-${i}`}">${s.group}</h2>`);
      group = s.group;
      const title = s.group ? html`<h3 id="${`help-${i}`}">${s.title}</h3>` : html`<h2 id="${`help-${i}`}">${s.title}</h2>`;
      drawn.push(html`<section aria-labelledby="${`help-${i}`}"><div class="sec-head">${title}</div>${blocks(s.blocks)}</section>`);
    });
    put($('help-sections'), html`${drawn}`);
    const problems = doc.error ? [`The help did not read: ${doc.error}`] : (doc.problems || []);
    $('problems').hidden = !problems.length;
    put($('problems'), html`${problems.map(p => html`${p} `)}`);
    put($('sub'), doc.error ? html`Not read` : html`Read <time class="rel" datetime="${doc.read}"></time>`);
  }
  async function load() {
    const n = ++reads;
    let doc;
    try { doc = await window.shell.getJSON('/api/help'); } catch (e) { doc = { error: e.message }; }
    if (n === reads) draw(doc);
  }
  document.addEventListener('DOMContentLoaded', load);
  // Read again (sd:5638): every live value is read again.
  window.PAGE_AGAIN = { title: 'Read the help again', run: () => load() };
})();
