---
paths:
  - "dashboard/**"
---

# Dashboard UI work goes through hallmark

- Invoke the `hallmark` skill before you design or change a dashboard page or its CSS, and apply `ui-design/foundation/` and `products/system/design.md`: the design source binds every page.
- Put an action in a filter bar (`.filters`, `.toolbar-2`) as a `.btn` straight in the bar or its `.fbar`, after the filters: `shell.css` sends it to the right end (operator 2026-12-26, sd:15969).
- Read and append hallmark's design log at `~/repos/system/.hallmark/log.json`, the system checkout's untracked copy, not a worktree's: every PR appending to a tracked log conflicted (sd:3720).
