// The v2 shell's reader (sd:2418): the one way a page reads its document. It loads before shell.js, which builds
// shell.read from it (the read:start block there). The page draws everything; the reader decides only when a document
// is current and which command objects are live, so each page gets the same guards without writing them:
//   generation  each read is numbered; an answer or a failure from a read that is not the newest changes nothing.
//   retirement  after each read, an object the page put before and did not put again is retired: its pick is dropped and
//               it becomes a 'not listed' object no command is declared on, so no row menu, Details bar or bulk bar runs on it.
//   selection   after each read, a selection whose row is gone moves to the page's first row, or clears.
//   failure     a failed load clears the page; a failed reread after a write keeps the rows, retires their objects and
//               says the write landed.
//   barrier     a reread never settles on a read that started before its write landed (PR 73, r4167523338).
//
// const rows = shell.read({
//   source: '/api/rows',            the document route, or a function that names it at each read (Metrics' range, pack sd:7208)
//   what: 'the rows',               the loading, error and partial texts name it
//   adopt: doc => ({ objects, state }),  keep the document; the objects to put, and the state (null, partial, empty, error);
//                                   with no `state` key, the reader draws the read state the document says itself
//                                   (docs/plugins.md, Read state: `state` unset, down or partial, and its `reason`)
//                                   `again: true` for a kept document the server is refreshing: the reader reads once
//                                   more, quietly, and never a second time on that answer (sd:15865)
//   clear: err => {},               drop the page's data after a failed read
//   draw: () => {},                 redraw from the page's data
//   current: () => id,              the page's selection; the first read asks ?row= instead
//   first: () => id,                the row to select when the current one is gone
//   select: (id, opened) => {},     select a row; opened: it is the first read's ?row=
//   unselect: () => {},             nothing selected: Details shows the page's nothing-selected text
//   slot: 'state-jobs',             optional: the element id the loading, partial and error states draw in (shell.state's at);
//                                   a page with one reader per view panel gives each panel its own, the page's #state otherwise
//   active: () => bool,             optional: false while the reader's view is not open; its reads still load, retire and draw,
//                                   but leave the selection alone, so a late read cannot clear the open view's (the view switch)
// });
// rows.load();     the first read and each refresh
// rows.load(true); a timed read: no loading state, so the rows on screen keep their place until it answers
// rows.reread();   after a write landed. A refused write calls load(): only reread() says the change landed.
(() => {
  const capital = s => s.charAt(0).toUpperCase() + s.slice(1);
  // sd:15863: the one read state a document says (docs/plugins.md, Read state), drawn for a page that gives none.
  const SAID = { unset: ['empty', 'Not set up'], down: ['error', 'Not reachable'], partial: ['partial', 'Partly read'] };
  const said = (doc, source) => { const k = doc && typeof doc.reason === 'string' && Object.hasOwn(SAID, doc.state) && SAID[doc.state];
    return k ? { kind: k[0], title: k[1], text: doc.reason, source } : null; };
  window.SHELL_READ = ({ fetch, commands: C, state: shellState, row, listen, afterBulk = (key, fn) => fn() }) => { const readers = []; return spec => {
    const { what } = spec, state = s => shellState(s, spec.slot), open = () => !spec.active || spec.active();
    const at = () => typeof spec.source === 'function' ? spec.source() : spec.source;
    let generation = 0, applied = 0, putIds = new Set(), picks = [], flight = null, queued = null;
    const own = id => putIds.has(id), others = id => readers.some(has => has !== own && has(id));
    readers.push(own);
    listen('shell:picked', e => { picks = (e && e.detail) || []; });

    async function get(source) {
      const r = await fetch(source, { headers: { Accept: 'application/json' } });
      const out = await r.json().catch(() => null);
      if (!r.ok) throw new Error((out && out.error) || `HTTP ${r.status}`);
      if (!out) throw new Error(`the answer (HTTP ${r.status}) could not be read`);
      return out;
    }
    // The pick goes first: the shell refuses to toggle a pick on a type no bulk command is on. A page's other readers keep theirs.
    function retire(keep) {
      picks.filter(id => !keep.has(id) && (own(id) || !others(id))).forEach(id => C.pick(id));
      putIds.forEach(id => { if (!keep.has(id)) C.put({ id, type: 'not listed', label: `${C.get(id)?.label || id} (no longer listed)` }); });
      putIds = keep;
    }
    function unselect() { if (open()) { C.select(null); spec.unselect(); } }
    function settle(first) {
      if (!open()) return;
      const asked = first ? row() : spec.current();
      const id = putIds.has(asked) ? asked : spec.first();
      if (id != null && putIds.has(id)) spec.select(id, first && id === asked);
      else unselect();
    }
    // `chained` marks the one read more that an aged answer starts; a read the page or a write starts is not one.
    async function run(after, quiet, chained) {
      const mine = ++generation, source = at();
      if (!after && !quiet) state({ kind: 'loading', text: `Reading ${what}. Rows appear when the read finishes.`, source });
      let doc;
      try { doc = await get(source); } catch (err) {
        if (mine !== generation) return false;
        retire(new Set());
        if (after) {
          spec.draw(); unselect();
          state({ kind: 'partial', text: `The change landed; ${what} were not read again: ${err.message}. Reload reads them.`, source });
        } else {
          spec.clear(err); spec.draw(); unselect();
          state({ kind: 'error', text: `${capital(what)} were not read: ${err.message}. Reload retries it.`, source });
        }
        return false;
      }
      if (mine !== generation) return false;
      const adopted = spec.adopt(doc) || {}, { objects = [], again = false } = adopted;
      const now = 'state' in adopted ? adopted.state ?? null : said(doc, source);
      retire(new Set(objects.map(o => o.id)));
      objects.forEach(o => C.put(o));
      state(now);
      spec.draw();
      settle(!applied++);
      // The server answered a kept document and refreshes it: one more read, which waits for that refresh. An answer
      // to that read that is refreshing again starts no third: the page shows its time (sd:15865). The mark is the
      // read's own: one kept for the reader stayed set when a manual read overtook the chained one, whose own aged
      // answer then started no read.
      if (again && !chained) start(false, true, true);
      return true;
    }
    function start(after, quiet, chained) {
      const f = { p: null };
      f.p = run(after, quiet, chained).finally(() => { if (flight === f) flight = null; });
      flight = f;
      return f.p;
    }
    // A read in flight may have started before this write landed, so a reread never joins it: it queues one read behind
    // it, and every reread called before that read starts shares it. N writes in one bulk run end in at most two reads:
    // the bulk runner sends a group's writes a few at a time (pack sd:7852), so their rereads wait for the group to settle
    // (afterBulk) and read once.
    const token = {};
    const reread = () => afterBulk(token, readAgain);
    function readAgain() {
      if (queued) return queued;
      if (!flight) return start(true);
      const q = queued = flight.p.catch(() => {}).then(() => { queued = null; return start(true); });
      return q;
    }
    return { load: quiet => start(false, quiet), reread };
  }; };
})();
