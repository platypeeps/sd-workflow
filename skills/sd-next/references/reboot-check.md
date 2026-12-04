# Reboot check

Run when the operator says "reboot check" or asks whether it is safe to reboot this machine.
Check every session and job on the machine, not only this one. Do not stop another session's work: list it and say what it waits on.
Budget: about 20 minutes. Record in the workflow database only: no handoff file.

1. Collect:
   - running builders, reviews, lane prepares and merges, and gates (`sd builds list`, `sd-ship -C <checkout> lane list` per lane on this machine, `sd gate status --json`: `holders` and `waiters`);
   - other live sessions (`ListAgents` where the harness has it) and agent processes (`ps` for claude, codex and opencode, and any `sd-review` or `sd-ship` with no build or lane entry): which are busy, and on what;
     a session no list shows is unknown, not idle: ask the operator before you report safe;
   - this session's background watches and long commands;
   - worktrees with uncommitted or unpushed work, and git operations in progress;
   - scheduled jobs due during the reboot window (the machine's job scheduler, and any wake slot it sets);
   - services and containers that write data (the machine's service health check, `docker ps`);
   - the gate RAM disk (`sd.tmp_disk`): its contents do not outlive the reboot;
   - on the hub (`sd-db fence` reads `holder`): satellites lose the workflow database while it is down, so check that no satellite ship is mid-write, and when the database backup job last ran.
2. Make each thing safe:
   - Let it finish if it ends within 15 minutes.
   - A gate that will not end in time: stop it by its process group (`kill -- -<pgid>`), and note on the item that its lane entry needs `sd-ship lane retry N` after the reboot.
   - Read auto-pickup's state first (`sd builds pickup`), then turn it off (`sd builds pickup off`) and note the state you read.
     A queued build still starts when a builder slot opens: cancel each queued build that has not started (`sd builds cancel <build>`), noting it on its item so the press queues it again after the reboot.
   - A builder that will not end in time: note its item, run and worktree; the dispatcher reaps it after the reboot and Retry builds it again.
   - Commit finished work in this session's worktrees; note unfinished work on its item. Never delete unpushed work.
   - On the hub, run the database backup job when its last run is older than an hour.
   - Stop each data-writing container with its tool's `stop`, so it does not stop mid-write.
3. Reply "safe to reboot" with one table: thread, state, and what restarts it after the reboot (launchd, lane, auto-pickup, the next session, the operator).
   If something cannot be made safe now, say "not safe yet", what it waits on and when it ends, in the local zone.

## After the reboot

1. Run the machine's service health check and setup status; restart any service still down or on an old build.
2. Run `sd gate status --json` and `sd-ship lane list` per lane; retry each lane entry the reboot stopped.
3. Turn auto-pickup back on only if the state read before the reboot was on (`sd builds pickup on`), and press again each build cancelled for the reboot (`sd builds build N`).
4. Restart each lane watch and build watch the table listed.
