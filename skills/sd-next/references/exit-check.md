# Exit check

Run when the operator says "exit check" or asks whether it is safe to end this session.
Check every thread this session owns; leave threads another session owns alone, and list them only.
Budget: about 15 minutes. Record in the workflow database only: no handoff file.

1. Collect, from this session's own record (its tool calls, `sd today`'s session trail, and `ListAgents` where the harness has it):
   - builds it started (`sd builds list`), its lead reviews, and the lane entries it enqueued (`sd-ship -C <checkout> lane list`);
   - gate runs it holds (`sd gate status --json`: `holders` and `waiters`);
   - background watches and long commands it runs: they die with the session;
   - agents and teammates it spawned, busy or idle;
   - worktrees it made with uncommitted or unpushed work, and git operations in progress (`git status`: merge, rebase, cherry-pick);
   - uncommitted edits in the config folder;
   - items it touched whose status, parked flag, waits or followups no longer match what is true;
   - rulings, questions and promises ("I'll report back", a scheduled message) that no sd note holds yet, and scratchpad files whose content matters: the scratchpad does not outlive a reboot.
2. Make each thing safe:
   - Let it finish if it ends within 15 minutes, then act on its result as the run that started it would.
   - A lane entry runs on without this session: note on its item that its watch ended and who restarts it.
   - A build runs on under the dispatcher: note its state on the item.
   - A gate this session holds that will not end in time: stop it by its process group (`kill -- -<pgid>`), then note the item and the lane step to rerun.
   - Stop idle agents this session spawned; stop a busy one only after its work is committed or noted.
   - Commit finished work in a worktree; note unfinished work on its item with the worktree path and branch. Never delete unpushed work.
   - Copy what matters from the scratchpad into an sd note on its item before you report safe.
   - Fix an item's state to match the evidence, with `--reason`; file each unrecorded ruling, question or promise as an sd note on its item (`--kind decision` or `--kind question`).
3. Reply "safe to exit" with one table: thread, state, and who picks it up (lane, auto-pickup, the next session from `sd today`, the operator).
   Below it, list threads other sessions own, one line each.
   If something cannot be made safe now, say "not safe yet", what it waits on and when it ends, in the local zone.
