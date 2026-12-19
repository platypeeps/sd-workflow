// The item formatted to read (sd:11215): its description, what it waits on, its pull request, its notes and history.
// One renderer, so an item reads the same everywhere: the item page (item.js), Decide's Ideas card (decide-queue.js,
// sd:11216) and a brief (sd:11229), on its item page and in Briefs' Details. `doc` is what /api/tasks/<id> answers (tasks_screen.details); `text` the description
// when the caller holds a newer one than doc.item.body, as the item page does after a write.
// Markup is html`…` from markup.js: every value put in it is escaped, and put() is the only way into the page.
(() => {
  const { html, plural } = window.markup;
  const LABEL = { comment: 'Comment', decision: 'Decision', question: 'Question', action: 'Action', status_change: 'Status' };
  // The stored body is JSON with a `text`; null when it does not parse, '' when it has no text.
  const bodyText = stored => { try { const b = JSON.parse(stored || '{}'); return b && typeof b === 'object' && !Array.isArray(b) ? String(b.text ?? '') : ''; } catch { return null; } };
  const note = n => html`<li><span class="meta"><b>${LABEL[n.kind] || n.kind}</b>${n.kind === 'action' ? (n.resolved ? ' · resolved' : ' · open') : ''}
    · <time class="rel" datetime="${n.at}"></time>${n.session ? ` · ${n.session}` : ''}</span><p class="prose">${n.body}</p></li>`;
  // A brief is Markdown under frontmatter (sd:11229). markdown() is markup.py's `markdown`, ported whole, so a brief
  // draws here as the server's page drew it: fences, headings (never above h3), quotes, bullet and numbered lists,
  // paragraphs with their lines joined, and inline code, strong, emphasis and links in that order. It is one rule in
  // two languages: tests/test_v2_brief_markdown.py draws one corpus through both and fails on any difference, so
  // neither moves alone (class pass of sd:11229: a partial copy drew links as text). Every piece is text through
  // html`…`; a link opens only what markup.py's `_link` opens, and any other stays its source text.
  const OBSIDIAN = new Set(['vault', 'file', 'path']);
  const unquote = k => { try { return decodeURIComponent(k.replace(/\+/g, ' ')); } catch { return null; } };
  const opens = href => {
    const low = href.toLowerCase();
    if (low.startsWith('obsidian://open?')) {
      const rest = href.slice('obsidian://open?'.length), cut = rest.indexOf('#');
      if (cut >= 0 && cut < rest.length - 1) return false;
      const keys = (cut >= 0 ? rest.slice(0, cut) : rest).split('&').filter(Boolean).map(p => unquote(p.split('=')[0]));
      return !!keys.length && keys.every(k => OBSIDIAN.has(k));
    }
    return /^(https?:\/\/|\/)/.test(low) && !/^\/[\/\\]/.test(href);
  };
  function inline(text) {
    const holes = [], stash = (m, src) => `\u0000${holes.push({ m, src }) - 1}\u0000`;
    // A stashed piece inside a later one (code in a link's label, a link in strong) is drawn in place.
    const parts = t => t.split(/\u0000(\d+)\u0000/).map((p, i) => i % 2 ? holes[+p].m : p);
    // Code, strong, emphasis, then links, the server's order: a `]` inside a label's strong or emphasis is stashed
    // before the link rule reads the label, so it cannot end it. A destination takes back the source text of any
    // piece stashed in it: an address is the brief's own text, whatever it looks like. A refused link stays text.
    const source = t => t.replace(/\u0000(\d+)\u0000/g, (_, n) => source(holes[+n].src));
    const links = t => t.replace(/\[([^\]\n]*)\]\(([^)\s]*)\)/g, (all, label, href) => {
      const to = source(href);
      return opens(to) ? stash(html`<a href="${to}" rel="noopener noreferrer nofollow">${parts(label)}</a>`, all) : all;
    });
    let t = String(text).replace(/\u0000/g, '');
    t = t.replace(/`([^`\n]+)`/g, (all, c) => stash(html`<code>${c}</code>`, all));
    // A link inside strong or emphasis links.
    t = t.replace(/\*\*([^*\n]+)\*\*/g, (all, c) => stash(html`<strong>${parts(links(c))}</strong>`, all))
      .replace(/(?<![*\p{L}\p{N}_])\*([^*\n]+)\*(?![*\p{L}\p{N}_])/gu, (all, c) => stash(html`<em>${parts(links(c))}</em>`, all));
    return parts(links(t));
  }
  const HEAD = { 3: c => html`<h3>${c}</h3>`, 4: c => html`<h4>${c}</h4>`, 5: c => html`<h5>${c}</h5>`, 6: c => html`<h6>${c}</h6>` };
  function markdown(source) {
    const lines = String(source ?? '').replace(/^---\r?\n(?:[\s\S]*?\r?\n)??---(?:\r?\n|$)/, '').replace(/\r\n/g, '\n').split('\n');
    const out = []; let para = [], kind = null, items = [];
    const flushPara = () => { if (para.length) out.push(html`<p>${inline(para.join(' '))}</p>`); para = []; };
    const flushList = () => { if (items.length) out.push(kind === 'ol' ? html`<ol>${items}</ol>` : html`<ul>${items}</ul>`); items = []; kind = null; };
    const flush = () => { flushPara(); flushList(); };
    for (let i = 0; i < lines.length;) {
      const line = lines[i], s = line.trim();
      if (s.startsWith('```')) {
        flush(); i++;
        const block = [];
        while (i < lines.length && !lines[i].trim().startsWith('```')) block.push(lines[i++]);
        i++; out.push(html`<pre><code>${block.join('\n')}</code></pre>`); continue;
      }
      if (!s) { flush(); i++; continue; }
      const h = /^(#{1,6})\s+(.*)$/.exec(line);
      if (h) { flush(); out.push(HEAD[Math.min(6, h[1].length + 2)](inline(h[2]))); i++; continue; }
      if (s.startsWith('>')) {
        flush();
        const quoted = [];
        while (i < lines.length && lines[i].trim().startsWith('>')) quoted.push(lines[i++].trim().replace(/^>+/, '').trim());
        out.push(html`<blockquote><p>${inline(quoted.join(' '))}</p></blockquote>`); continue;
      }
      const bullet = /^\s*[-*+]\s+(.*)$/.exec(line), ordered = /^\s*\d+[.)]\s+(.*)$/.exec(line);
      if (bullet || ordered) {
        flushPara();
        const now = bullet ? 'ul' : 'ol';
        if (kind && kind !== now) flushList();
        kind = now; items.push(html`<li>${inline((bullet || ordered)[1])}</li>`); i++; continue;
      }
      flushList(); para.push(s); i++;
    }
    flush();
    return html`${out}`;
  }
  // sd:13654 blocker 2: a `docs/work` row's text is its file at the recorded commit (tasks_screen._artifact), as v1 read it.
  const artifact = a => a.text == null
    ? html`<p class="why">The artifact at <code>${a.path}</code> could not be read from <code>${a.commit}</code>.</p>`
    : html`<p class="why">Read from git: <code>${a.path}</code> at <code>${a.commit}</code>.</p><div class="brief-body">${markdown(a.text)}</div>`;
  // sd:14818: a writing piece shows its review checks, then its current draft, from one read (tasks_screen._writing).
  const checks = w => html`<section aria-labelledby="checks-h"><h2 id="checks-h">${w.ok ? 'Review checks pass' : 'Review needs attention'}</h2>
    <p class="meta">Stage ${w.stage}</p>${w.problems.length ? html`<ul>${w.problems.map(p => html`<li>${p}</li>`)}</ul>` : html`<p class="why">Checks match the current draft.</p>`}</section>`;
  const draft = w => w.draft == null ? html`<p class="why">The current draft could not be read. See the review checks above.</p>`
    : html`<div class="brief-body">${markdown(w.draft)}</div>`;
  function article(doc, text = bodyText(doc.item.body), { notes = true } = {}) {
    const itemHref = window.shell.itemHref;
    return html`${doc.writing ? checks(doc.writing) : ''}<section aria-labelledby="body-h"><h2 id="body-h">${doc.writing ? 'Draft' : doc.brief ? 'Brief' : doc.artifact ? 'Artifact' : 'Description'}</h2>${doc.writing ? draft(doc.writing) : doc.artifact ? artifact(doc.artifact)
        : text == null ? html`<p class="why">The description does not parse, so it is not shown.</p>`
        : !text ? html`<p class="why">No description.</p>` : doc.brief ? html`<div class="brief-body">${markdown(text)}</div>` : html`<p class="prose">${text}</p>`}${doc.report_truncated === true ? html`<p class="why">Output was truncated. The complete source remains in the log.</p>` : ''}</section>
      ${doc.blocked_by?.length ? html`<section aria-labelledby="wait-h"><h2 id="wait-h">Waits on</h2><ol>${doc.blocked_by.map(b => html`<li><a href="${itemHref(b.id)}">#${b.id} ${b.title ?? 'not in this database'}</a><span class="meta">${b.status || 'status not read'}</span></li>`)}</ol></section>` : ''}
      ${/^https:\/\//.test(doc.pull?.url || "") ? html`<section aria-labelledby="pull-h"><h2 id="pull-h">Pull request</h2><p><a href="${doc.pull.url}" rel="noopener noreferrer">${doc.pull.url}</a></p></section>` : ''}
      ${notes ? html`<section aria-labelledby="notes-h"><h2 id="notes-h">Notes <span class="n">${plural((doc.notes || []).length, 'note')}</span></h2>
        ${(doc.notes || []).length ? html`<ol>${doc.notes.map(note)}</ol>` : html`<p class="why">No notes on this item.</p>`}</section>
      <section aria-labelledby="hist-h"><h2 id="hist-h">History</h2>
        ${(doc.history || []).length ? html`<ol>${doc.history.map(note)}</ol>` : html`<p class="why">No status change recorded.</p>`}</section>` : ''}`;
  }
  window.itemView = { article, bodyText, markdown };
})();
