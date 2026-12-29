// v2 markup (sd:2110): the one way a v2 script turns text into nodes, and the v2 tree's only HTML sink.
// html`…` keeps its literal parts as markup and escapes every value put in it, unless that value is itself
// html`…`, or an array of values each treated the same way; null, undefined and false put nothing.
// Only html`…` makes a value that put() takes, and html takes only a template literal's own frozen strings, so no
// string that a row, a person or the server sent is ever parsed as HTML. There is no raw() and no mark_safe:
// markup that is not a literal in a script cannot be made. put(el, m, where) parses m in a <template> and puts
// the nodes in el (replace, append, prepend) or before it.
// Escaping is enough in text and in a quoted attribute value, not inside a tag: `<div ${v}>` or `href=${v}` would make
// v an attribute. There html takes only html`…` (or nothing), and refuses a fragment whose own values sit bare in text,
// since such a fragment is only safe in text. No script can name a template's strings: tests/test_v2_today.py fails
// if a v2 script other than this one calls html other than as a tag, or reads markup.js any way but by destructuring.
// This file loads before every other v2 script. tests/test_markup.py greps the rest of the dashboard for sinks.
(() => {
  const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
  const made = new WeakSet();
  const value = v => made.has(v) ? v.text
    : Array.isArray(v) ? v.map(value).join('')
    : v === null || v === undefined || v === false ? ''
    : String(v).replace(/[&<>"']/g, c => ESC[c]);
  // A tag call passes a template object: frozen strings, and a frozen raw array held in a property that is neither
  // enumerable, writable nor configurable. In-page code could build that shape on purpose; the test above is what
  // stops a v2 script from trying, and this check stops an array or JSON value that merely arrives.
  const literal = s => {
    const raw = Array.isArray(s) && Object.getOwnPropertyDescriptor(s, 'raw');
    return !!raw && Object.isFrozen(s) && Array.isArray(raw.value) && Object.isFrozen(raw.value)
      && !raw.enumerable && !raw.writable && !raw.configurable && raw.value.length === s.length;
  };
  // Where the text so far leaves the next value: text, lt (just after <), tag (inside a tag), dq or sq (quoted value).
  const after = (state, text) => {
    for (const c of text) state = state === 'text' ? (c === '<' ? 'lt' : 'text')
      : state === 'lt' ? (/[A-Za-z\/!?]/.test(c) ? 'tag' : c === '<' ? 'lt' : 'text')
      : state === 'tag' ? (c === '"' ? 'dq' : c === "'" ? 'sq' : c === '>' ? 'text' : 'tag')
      : state === 'dq' ? (c === '"' ? 'tag' : 'dq')
      : (c === "'" ? 'tag' : 'sq');
    return state;
  };
  const bare = new WeakSet(); // html`…` with a value put straight into text: safe in text, not inside a tag
  const empty = v => v === null || v === undefined || v === false || v === '';
  const fits = v => empty(v) || (made.has(v) && !bare.has(v)) || (Array.isArray(v) && v.every(fits));
  const loose = v => made.has(v) ? bare.has(v) : Array.isArray(v) ? v.some(loose) : !empty(v);
  function html(strings, ...values) {
    if (!literal(strings)) throw new TypeError('html is a template tag: write html`…`');
    let text = strings[0], state = after('text', strings[0]), open = false;
    values.forEach((v, i) => {
      const before = strings[i], next = strings[i + 1];
      // A value right after =" or =' and closed by the same quote is a quoted attribute value, wherever the fragment goes.
      const q = /=\s*(["'])[^"'<>]*$/.exec(before), quoted = state === 'dq' || state === 'sq' || (q && next.startsWith(q[1]));
      if ((state === 'tag' || state === 'lt' || /=\s*$/.test(before)) && !quoted && !fits(v))
        throw new TypeError(`html: only html\`…\` goes inside a tag, not ${JSON.stringify(String(v)).slice(0, 60)}`);
      if (!quoted && state === 'text' && loose(v)) open = true;
      const out = value(v);
      text += out + next; state = after(after(state, out), next);
    });
    const m = Object.freeze({ text, toString() { return this.text; } });
    made.add(m);
    if (open) bare.add(m);
    return m;
  }
  const WHERE = { replace: 'replaceChildren', append: 'append', prepend: 'prepend', before: 'before' };
  function put(el, m, where = 'replace') {
    if (!made.has(m)) throw new TypeError('put() takes html`…` only');
    if (!Object.hasOwn(WHERE, where)) throw new TypeError(`put() where is one of ${Object.keys(WHERE).join(', ')}`);
    const t = document.createElement('template');
    t.innerHTML = m.text;
    el[WHERE[where]](t.content);
  }
  // A count and its noun: plural(2, 'session') is "2 sessions"; word() gives the noun alone, for a count set in <b>. A noun
  // that is already plural ("worktrees") is its own many. A hand-written plural ternary is how "2 sessionss" happened
  // (design review 2026-09-29, item 18). shell.js and tasks.js read it (sd:2124, from the design source at d82daa1).
  const word = (n, one, many = /s$/.test(one) ? one : `${one}s`) => (n === 1 ? one : many);
  const plural = Object.assign((n, one, many) => `${n} ${word(n, one, many)}`, { word });
  // An annunciator's lamps (sd:2680): one <li> per spec, the same markup on every page, so shell.css styles a lamp once.
  // A spec is { label, mark, val, small, sr, state, pressed, button, href, cls, attrs, tip }. label, val, small and sr are text or
  // html`…`; mark is html`…` set at the label's end (an icon, a state glyph or a key). A lamp with href is a link, one with
  // button: true a button, any other a div that reads out and does nothing. attrs is html`…` holding the page's own
  // attributes (id, data-*, title); pressed sets aria-pressed; tip (sd:5287) is the shell's hover and focus text: what the
  // lamp measures, its source and the CLI line that reads it. A falsy spec draws nothing. tests/test_v2_shell_shared.py
  // holds the grammar each page's suite checks its lamps against.
  const cells = specs => html`${specs.filter(Boolean).map(c => {
    const cls = c.cls ? ` ${c.cls}` : '';
    const at = html`${c.attrs}${c.state ? html` data-state="${c.state}"` : ''}${c.pressed === undefined ? '' : html` aria-pressed="${String(!!c.pressed)}"`}${c.tip ? html` data-tip="${c.tip}"` : ''}`;
    const inner = html`<span class="lbl">${c.label}${c.mark}</span><span class="val">${c.val}${c.small ? html`<small>${c.small}</small>` : ''}</span>${c.sr ? html`<span class="sr">${c.sr}</span>` : ''}`;
    return c.href ? html`<li><a class="cell${cls}" href="${c.href}"${at}>${inner}</a></li>`
      : c.button ? html`<li><button class="cell${cls}" type="button"${at}>${inner}</button></li>`
      : html`<li><div class="cell${cls}"${at}>${inner}</div></li>`;
  })}`;
  // A machine or vault view (pack sd:7527): sd_tile.py's {sections, rows}, as reports_screen.collect checked it. Its rows
  // that want attention lead; each section is figures, a heading, a table or a listing, and a cell is text with an
  // optional title, http(s) link or numeric flag. Every value is escaped: a tile sends data, never markup.
  const td = c => html`<td${c.num ? html` class="n"` : ''}${c.title ? html` title="${c.title}"` : ''}>${/^https?:\/\//.test(c.href || '')
    ? html`<a href="${c.href}" rel="noopener noreferrer">${c.text}</a>` : c.text}</td>`;
  const part = s => s.heading !== undefined ? html`<h3>${s.heading}</h3>`
    : s.figures ? html`<dl class="figures">${s.figures.map(([k, v]) => html`<div><dt>${k}</dt><dd>${v}</dd></div>`)}</dl>`
    : s.listing ? html`<ul class="listing">${s.listing.map(l => html`<li>${l}</li>`)}</ul>`
    : s.table ? html`<div class="tile-scroll"><table class="ledger tile-table"><thead><tr>${s.table.columns.map(([label, how]) =>
      html`<th scope="col"${how === 'num' ? html` class="n"` : ''}>${label}</th>`)}</tr></thead><tbody>${s.table.rows.map(r => html`<tr>${r.map(td)}</tr>`)}</tbody></table></div>`
    : '';
  const tile = doc => html`${doc.rows.length ? html`<section class="notice tile-attention"><h3>Needs attention</h3><dl>${doc.rows.map(r =>
    html`<div><dt>${r.what}</dt><dd>${r.detail}</dd></div>`)}</dl></section>` : ''}${doc.sections.map(part)}`;
  // A brief is Markdown under frontmatter (sd:11229). markdown() is markup.py's `markdown`, ported whole, so a brief
  // draws here as the server's page drew it, on the item page, in Briefs' Details and in the chat pane (sd:14379): fences, headings (never above h3), quotes, bullet and numbered lists,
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
  // `breaks` keeps a paragraph's line breaks (a chat answer, sd:14379 review: two commands on two lines read as one);
  // a brief leaves it off and joins them, as the server's renderer does.
  function markdown(source, { breaks = false } = {}) {
    const lines = String(source ?? '').replace(/^---\r?\n(?:[\s\S]*?\r?\n)??---(?:\r?\n|$)/, '').replace(/\r\n/g, '\n').split('\n');
    const out = []; let para = [], kind = null, items = [], start = 1; // start: the number of a list's first step
    const flushPara = () => {
      if (para.length) out.push(html`<p>${breaks ? para.map((l, i) => i ? html`<br>${inline(l)}` : inline(l)) : inline(para.join(' '))}</p>`);
      para = [];
    };
    const flushList = () => { if (items.length) out.push(kind === 'ol' ? html`<ol${start === 1 ? '' : html` start="${start}"`}>${items}</ol>` : html`<ul>${items}</ul>`); items = []; kind = null; };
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
      const bullet = /^\s*[-*+]\s+(.*)$/.exec(line), ordered = /^\s*(\d{1,9})[.)]\s+(.*)$/.exec(line);
      if (bullet || ordered) {
        flushPara();
        const now = bullet ? 'ul' : 'ol';
        if (kind && kind !== now) flushList();
        if (ordered && !items.length) start = Number(ordered[1]);
        kind = now; items.push(html`<li>${inline(bullet ? bullet[1] : ordered[2])}</li>`); i++; continue;
      }
      flushList(); para.push(s); i++;
    }
    flush();
    return html`${out}`;
  }
  window.markup = Object.freeze({ html, put, plural, cells, tile, markdown });
})();
