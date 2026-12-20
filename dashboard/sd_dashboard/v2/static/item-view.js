// The item formatted to read (sd:11215): its description, what it waits on, its pull request, its notes and history.
// One renderer, so an item reads the same everywhere: the item page (item.js), Decide's Ideas card (decide-queue.js,
// sd:11216) and a brief (sd:11229), on its item page and in Briefs' Details. `doc` is what /api/tasks/<id> answers (tasks_screen.details); `text` the description
// when the caller holds a newer one than doc.item.body, as the item page does after a write.
// Markup is html`…` from markup.js: every value put in it is escaped, and put() is the only way into the page.
(() => {
  const { html, plural, markdown } = window.markup;
  const LABEL = { comment: 'Comment', decision: 'Decision', question: 'Question', action: 'Action', status_change: 'Status' };
  // The stored body is JSON with a `text`; null when it does not parse, '' when it has no text.
  const bodyText = stored => { try { const b = JSON.parse(stored || '{}'); return b && typeof b === 'object' && !Array.isArray(b) ? String(b.text ?? '') : ''; } catch { return null; } };
  const note = n => html`<li><span class="meta"><b>${LABEL[n.kind] || n.kind}</b>${n.kind === 'action' ? (n.resolved ? ' · resolved' : ' · open') : ''}
    · <time class="rel" datetime="${n.at}"></time>${n.session ? ` · ${n.session}` : ''}</span><p class="prose">${n.body}</p></li>`;
  // A brief's Markdown draws with markup.js's markdown (sd:11229), so the chat pane draws an answer with it too (sd:14379).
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
