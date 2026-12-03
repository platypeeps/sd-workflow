// The item formatted to read (sd:11215): its description, what it waits on, its pull request, its notes and history.
// One renderer, so an item reads the same everywhere: the item page (item.js), Decide's Ideas card (decide-queue.js,
// sd:11216) and a brief (sd:11229), on its item page and in Briefs' Details. `doc` is what /api/tasks/<id> answers (tasks_screen.details); `text` the description
// when the caller holds a newer one than doc.item.body, as the item page does after a write.
// Markup is html`…` from markup.js: every value put in it is escaped, and put() is the only way into the page.
(() => {
  const { html, plural } = window.markup;
  const LABEL = { comment: 'Comment', decision: 'Decision', question: 'Question', followup: 'Followup', status_change: 'Status' };
  // The stored body is JSON with a `text`; null when it does not parse, '' when it has no text.
  const bodyText = stored => { try { const b = JSON.parse(stored || '{}'); return b && typeof b === 'object' && !Array.isArray(b) ? String(b.text ?? '') : ''; } catch { return null; } };
  const note = n => html`<li><span class="meta"><b>${LABEL[n.kind] || n.kind}</b>${n.kind === 'followup' ? (n.resolved ? ' · resolved' : ' · open') : ''}
    · <time class="rel" datetime="${n.at}"></time>${n.session ? ` · ${n.session}` : ''}</span><p class="prose">${n.body}</p></li>`;
  // A brief is Markdown under frontmatter (sd:11229): drop the frontmatter, then draw each blank-line block as a heading,
  // a list or a paragraph. Every piece is text through html`…`; no Markdown inline syntax becomes markup.
  // A link is markup.py's rule (_link), so a brief's links open here as they did on the server's page: http, https, a
  // path on this host (never //host or /\\host), and obsidian://open naming only vault, file or path; any other stays
  // its source text, never a link the browser resolves (class pass of sd:11229).
  const LINK = /\[([^\]\n]*)\]\(([^)\s]*)\)/g;
  const OBSIDIAN = new Set(['vault', 'file', 'path']);
  const opens = href => {
    const low = href.toLowerCase();
    if (low.startsWith('obsidian://open?')) {
      const keys = href.slice('obsidian://open?'.length).split('&').filter(Boolean).map(p => p.split('=')[0]);
      return !!keys.length && keys.every(k => OBSIDIAN.has(k)) && !href.includes('#');
    }
    return /^(https?:\/\/|\/)/.test(low) && !/^\/[\/\\]/.test(href);
  };
  const inline = text => {
    const out = []; let at = 0;
    for (const m of text.matchAll(LINK)) {
      out.push(text.slice(at, m.index));
      out.push(opens(m[2]) ? html`<a href="${m[2]}" rel="noopener noreferrer nofollow">${m[1]}</a>` : m[0]);
      at = m.index + m[0].length;
    }
    out.push(text.slice(at));
    return out;
  };
  const blocks = text => text.replace(/^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/, '').split(/\r?\n\s*\r?\n/).map(b => b.trim()).filter(Boolean).map(b => {
    const lines = b.split(/\r?\n/), h = /^(#{1,6})\s+(.*)$/.exec(b);
    if (h && lines.length === 1) return html`<h3>${inline(h[2])}</h3>`;
    if (lines.every(l => /^\s*[-*+]\s+/.test(l))) return html`<ul>${lines.map(l => html`<li>${inline(l.replace(/^\s*[-*+]\s+/, ''))}</li>`)}</ul>`;
    return html`<p class="prose">${inline(b)}</p>`;
  });
  function article(doc, text = bodyText(doc.item.body), { notes = true } = {}) {
    const itemHref = window.shell.itemHref;
    return html`<section aria-labelledby="body-h"><h2 id="body-h">${doc.brief ? 'Brief' : 'Description'}</h2>${text == null ? html`<p class="why">The description does not parse, so it is not shown.</p>`
        : !text ? html`<p class="why">No description.</p>` : doc.brief ? html`<div class="brief-body">${blocks(text)}</div>` : html`<p class="prose">${text}</p>`}</section>
      ${doc.blocked_by?.length ? html`<section aria-labelledby="wait-h"><h2 id="wait-h">Waits on</h2><ol>${doc.blocked_by.map(b => html`<li><a href="${itemHref(b.id)}">#${b.id} ${b.title ?? 'not in this database'}</a><span class="meta">${b.status || 'status not read'}</span></li>`)}</ol></section>` : ''}
      ${/^https:\/\//.test(doc.pull?.url || "") ? html`<section aria-labelledby="pull-h"><h2 id="pull-h">Pull request</h2><p><a href="${doc.pull.url}" rel="noopener noreferrer">${doc.pull.url}</a></p></section>` : ''}
      ${notes ? html`<section aria-labelledby="notes-h"><h2 id="notes-h">Notes <span class="n">${plural((doc.notes || []).length, 'note')}</span></h2>
        ${(doc.notes || []).length ? html`<ol>${doc.notes.map(note)}</ol>` : html`<p class="why">No notes on this item.</p>`}</section>
      <section aria-labelledby="hist-h"><h2 id="hist-h">History</h2>
        ${(doc.history || []).length ? html`<ol>${doc.history.map(note)}</ol>` : html`<p class="why">No status change recorded.</p>`}</section>` : ''}`;
  }
  window.itemView = { article, bodyText };
})();
