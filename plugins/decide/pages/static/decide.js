// Decide (sd:5781): what waits on a ruling. It loads before review.js, decisions.js, decide-queue.js and shell.js, which read
// what it declares. Four views: Decisions (decisions.js, Today's view until sd:5781), Scoring (review.js, the Review page
// until sd:5781), and Ideas and Followups (decide-queue.js, sd:11216: the queues Tasks no longer lists).
// Each script reports what waits in its view through window.decideCount(view, n), and n null means not read, which hides
// the tab's count. The rail badge is the sum of the known Decisions and Scoring counts, the rule pages/decide.py serves for
// the other pages: an idea or a followup waits on no ruling, so its tab counts it and the badge does not.
// Read again reads every view.
window.PAGE_AREAS = ['decisions', 'ideas', 'followups'];
window.PAGE_VIEWS = [{ id: 'decisions', label: 'Decisions' }, { id: 'scoring', label: 'Scoring' },
  { id: 'ideas', label: 'Ideas' }, { id: 'followups', label: 'Followups' }];
(() => {
  const COUNTS = {}, WHAT = { decisions: 'decisions waiting', scoring: 'questions open' };
  window.decideCount = (view, n) => {
    COUNTS[view] = n;
    window.shell?.view?.count(view, n);
    const known = Object.keys(WHAT).filter(k => COUNTS[k]), sum = known.reduce((a, k) => a + COUNTS[k], 0);
    window.shell?.attention?.({ state: sum ? 'caution' : 'ok', n: sum, what: known.map(k => WHAT[k]).join(' and ') || 'decisions or questions' });
  };
  // review.js sets its own Read again for the queue, in a listener that runs after any this file adds; this one keeps
  // what it sets and runs it with Decisions, Ideas and Followups (lead review of sd:11216).
  let queue = null;
  const again = { title: 'Read decisions, the review queue, ideas and followups again',
    run: () => Promise.all([queue && queue.run(), window.decisions && window.decisions.load(), window.decideQueue && window.decideQueue.load()]) };
  Object.defineProperty(window, 'PAGE_AGAIN', { configurable: true, get: () => again, set: v => { if (v !== again) queue = v; } });
})();
