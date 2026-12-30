// Topics (system sd:5778), the page /briefs/topics (sd:15977): one row per research topic, from /api/briefs (briefs_screen.topics), with
// the briefs that named it. The commands add, retire, restore and delete a topic. Every value is escaped through markup.js's html`…`.
const { html, put, plural } = window.markup;
// The rail's Briefs entry counts the new briefs, as on Briefs itself.
window.PAGE_ATTENTION = { state: 'unknown', n: 0, what: 'briefs not read' };
addEventListener('DOMContentLoaded', () => {
  const shell = window.shell, C = shell.commands;
  // TOPICS: briefs_screen.topics, { state, reason, rows: [{ item, title, slug, stage, memory, memory_lines, sources }] }.
  let BRIEFS = [], READ = null, READER = null, TOPICS = null;
  const RANGES = { '24h': 1, '7d': 7, '30d': 30 }, asked = new URLSearchParams(location.search).get('range');
  let range = Object.hasOwn(RANGES, asked) ? asked : '7d';
  // The days of the range end on the day of the read, as on Briefs.
  const day = back => new Date(Date.parse((READ || new Date().toISOString()).slice(0, 10) + 'T00:00:00Z') - back * 864e5).toISOString().slice(0, 10);
  const inRange = b => b.day >= day(RANGES[range] - 1) && b.day <= day(0), ranged = () => BRIEFS.filter(inRange);
  const RANGE = document.getElementById('range');
  const draw = () => { put(RANGE, shell.list.range('range', Object.keys(RANGES), range)); renderTopics(); };
  RANGE.addEventListener('change', e => { const P = { range }; shell.list.pickChange(e, P, () => { range = P.range; draw(); shell.url(range === '7d' ? [] : [['range', range]]); }); });

  // A brief names its signal topics only once pack sd:5798 copies them into its record (`topics`, else null). A brief with
  // null is not recorded, never quiet: with none recorded, every topic's signal says so instead of a count.
  function renderTopics() {
    // A failed brief read says nothing about the briefs' records: signal is not read. A range whose briefs record no topics
    // is not recorded, though an older brief does; a count of none needs every brief in the range to record its topics.
    const rows = TOPICS?.state === 'read' ? TOPICS.rows : [], recorded = BRIEFS.filter(b => Array.isArray(b.topics));
    const unread = !READER || READER.state === 'error';
    const unrecorded = ranged().filter(b => !Array.isArray(b.topics)).length;
    // A capped read holds the newest briefs only: when it starts inside the range, a count is a floor (as on Briefs).
    const floor = !unread && READER.capped && BRIEFS.length > 0 && BRIEFS.every(inRange);
    const lines = (n, none, one, many) => n === null || n === undefined ? html`<span class="u">no ${none} section</span>` : n ? plural(n, one) : many;
    put(document.getElementById('topic-rows'), html`${rows.map(t => {
      const mine = recorded.filter(b => t.slug && b.topics.includes(t.slug));
      const last = mine.reduce((m, b) => b.day > m ? b.day : m, ''), on = new Set(mine.filter(inRange).map(b => b.day)).size;
      const days = on ? `${floor ? 'at least ' : ''}${plural(on, 'day')}` : floor ? html`<span class="u">not all read</span>` : unrecorded ? html`<span class="u">not recorded</span>` : `none in ${range === '24h' ? '24 hours' : `${RANGES[range]} days`}`;
      const signal = unread ? html`<td class="u">not read</td><td class="u">not read</td>`
        : recorded.length ? html`<td>${last ? html`<time datetime="${last}">${last.slice(5)}</time>` : 'none read'}</td><td>${days}</td>`
        : html`<td class="u">not recorded</td><td class="u">not recorded</td>`;
      return html`<tr data-topic="${t.title}"><td class="what"><a href="${shell.itemHref(t.item)}">${t.title}</a></td><td>${t.slug || '–'}</td><td>${t.stage || '–'}</td>${signal}<td>${t.memory || (t.memory_lines === 0 ? 'empty' : lines(t.memory_lines, 'Memory'))}${t.memory_lines > 1 ? html`<small>${plural(t.memory_lines, 'line')}</small>` : ''}</td><td class="r">${lines(t.sources, 'Sources', 'source', 'empty')}</td><td class="act">${C.rowActions(`topic:${t.item}`)}</td></tr>`;
    })}`);
    const note = TOPICS?.state === 'error' ? `The topics were not read: ${TOPICS.reason}. Reload retries it.`
      : !TOPICS ? '' : !rows.length ? 'The workflow database holds no topic row.'
      : unread ? 'Signal was not read: the briefs were not read. Reload retries it.'
      : !recorded.length ? 'No brief records its signal topics yet (pack sd:5798), so signal is not recorded, never quiet.'
      : unrecorded ? `${plural(unrecorded, 'brief')} in range ${unrecorded === 1 ? 'records' : 'record'} no signal topics; ${unrecorded === 1 ? 'it counts' : 'they count'} as not recorded, never as quiet.` : '';
    put(document.getElementById('topic-note'), html`${[floor ? `Only the newest ${READER.shown} briefs are read, and the range starts before them, so an older signal is missing.` : '', note].filter(Boolean).join(' ')}`);
    put(document.getElementById('topic-tally'), html`${TOPICS?.state === 'read' ? `${rows.filter(t => t.stage !== 'retired').length} open` : ''}`);  // sd:8018: open topics only
  }

  // sd:6703: Add topic files a candidate; Remove retires a topic (the brief routines read active ones only), Restore
  // brings a retired one back as a candidate, and Delete removes its row for good. Each runs through /api/actions/run and reads the page again.
  const shq = v => `'${String(v ?? '').replace(/'/g, "'\\''")}'`;
  const ranAgain = (o, action, ids) => window.commands.runAction(o, action, ids).then(said => topics.reread().then(() => said));
  // sd:16366: the writing plugin declares the actions, and the read names each one loaded. A command without its action is
  // not registered, so with no such plugin the rows offer none and Add topic stays hidden.
  let offered = false;
  const offer = names => {
    if (offered || !Object.values(names).some(Boolean)) return;
    offered = true;
    document.getElementById('topic-tools').hidden = !names.add;
    const kind = `${(names.add || names.delete || '').split('.')[0]}.topic`;
    C.register(...[
      { id: 'topic.add', on: 'topic list', label: 'Add topic', does: 'Files a candidate topic; you activate it in Tasks.', key: 'a', icon: 'plus', risk: 'safe', executes: true,
        fields: () => [{ name: 'title', label: 'Title', required: true, help: 'Its slug is the title in lower case, words joined by hyphens.' }],
        consequence: () => 'This adds a candidate topic. The brief routines read it once you make it active.',
        cli: (o, v) => `sd store add ${kind} ${shq(v?.title || 'TITLE')}`, sends: () => `POST /api/actions/run {action: ${names.add}, title}`,
        run: (o, v) => ranAgain(o, names.add, { title: v?.title || '' }) },
      { id: 'topic.remove', on: 'topic', label: 'Remove', does: 'Retires the topic: no brief routine reads it; its Memory and Sources stay.', key: 'm', risk: 'confirm', executes: true,
        when: o => o.stage !== 'retired' || 'retired already', consequence: o => `This moves ${o.label} to retired. The brief routines read it no more; its Memory and Sources stay, and Delete removes it for good.`,
        cli: o => `no sd verb: the dashboard moves #${o.item} to retired, as Tasks moves it`, sends: o => `POST /api/actions/run {action: ${names.remove}, item: ${o.item}}`,
        run: o => ranAgain(o, names.remove, { item: o.item }) },
      { id: 'topic.delete', on: 'topic', label: 'Delete', does: 'Deletes the topic\'s row for good, with its Memory and Sources.', key: 'x', risk: 'confirm', executes: true,
        consequence: o => `This deletes ${o.label} (#${o.item}) for good: its body, its Memory and its Sources are lost. A backup and a removal record are made first. Remove keeps them.`,
        cli: o => `sd db item remove ${o.item} --who dashboard --reason ${shq(`Deleted on the dashboard: ${kind} ${o.label}`)}`, sends: o => `POST /api/actions/run {action: ${names.delete}, item: ${o.item}}`,
        run: o => ranAgain(o, names.delete, { item: o.item }) },
      { id: 'topic.restore', on: 'topic', label: 'Restore', does: 'Brings a retired topic back as a candidate; you activate it in Tasks.', key: 'e', risk: 'confirm', executes: true,
        when: o => o.stage === 'retired' || `${o.stage || 'no stage'}: Restore brings back a retired topic`, consequence: o => `This moves ${o.label} from retired to candidate. The brief routines read it once you make it active.`,
        cli: o => `no sd verb: the dashboard moves #${o.item} to candidate, as Tasks moves it`, sends: o => `POST /api/actions/run {action: ${names.restore}, item: ${o.item}}`,
        run: o => ranAgain(o, names.restore, { item: o.item }) }].filter(c => names[c.id.split('.')[1]]));
  };
  const topics = shell.read({
    source: '/api/briefs', what: 'the topics',
    adopt: doc => {
      window.PAGE_ATTENTION = doc.attention || { state: 'unknown', n: 0, what: 'briefs not read' }; shell.attention?.(window.PAGE_ATTENTION);
      READ = doc.read; READER = doc.reader || { state: 'error', reason: 'no reader in the answer' };
      TOPICS = doc.topics || { state: 'error', reason: 'no topics in the answer', rows: [] };
      BRIEFS = READER.state === 'error' ? [] : (doc.briefs || []);
      offer(TOPICS.actions || {});
      const rows = TOPICS.rows.map(t => ({ id: `topic:${t.item}`, type: 'topic', label: t.title, item: t.item, stage: t.stage }));
      // The note under the table says which of the two reads failed.
      return { objects: [...rows, { id: 'topics', type: 'topic list', label: 'Topics' }], state: null };
    },
    clear: err => { READ = null; READER = { state: 'error', reason: err.message }; BRIEFS = []; TOPICS = { state: 'error', reason: err.message, rows: [] }; },
    draw, current: () => null, first: () => null, select() {}, unselect() {},
  });
  topics.load();
  window.PAGE_AGAIN = { title: 'Read the topics again', run: () => topics.load() };
});
