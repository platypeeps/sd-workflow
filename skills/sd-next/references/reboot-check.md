# Reboot check

Run when the operator says "reboot check" or asks whether it is safe to reboot this machine.
Check every session and job on the machine, not only this one. Do not stop another session's work: list it and say what it waits on.
Budget: about 20 minutes. Record in the workflow database only: no handoff file.

1. Collect:
   - running builders, reviews, lane prepares and merges, and gates (`sd builds list`, `sd-ship -C <checkout> lane list` per lane on this machine, `sd gate status --json`: `holders` and `waiters`);
   - other live sessions (`ListAgents` where the harness has it) and agent processes (`ps` for each agent CLI the machine runs, and any `sd-review` or `sd-ship` with no build or lane entry): which are busy, and on what;
     a session no list shows is unknown, not idle: ask the operator before you report safe;
   - this session's background watches and long commands;
   - worktrees with uncommitted or unpushed work, git operations in progress, and session scratchpads under the temp folder, which the reboot clears;
   - scheduled jobs due during the reboot window (the machine's job scheduler, and any wake slot it sets);
   - services and containers that write data (the machine's service health check, `docker ps`);
   - the gate RAM disk (`sd.tmp_disk`): its contents do not outlive the reboot;
   - on the hub (`sd-db fence` reads `holder`): satellites lose the workflow database while it is down, so check that no satellite ship is mid-write, and when the database backup job last ran.
2. Make each thing safe:
   - Let it finish if it ends within 15 minutes.
   - A gate this session holds that will not end in time: stop it by its process group (`kill -- -<pgid>`), and note on the item which lane step it stopped.
     Another session's gate, work or scratchpad: list it with what it waits on and when it ends; the reboot waits until that session saves it or the operator says go.
   - Leave auto-pickup as it is: it is one setting for the whole fleet. A builder that starts in the window is reaped after the reboot, and Retry builds it again.
   - A builder that will not end in time: note its item, run and worktree; the dispatcher reaps it after the reboot and Retry builds it again.
   - Commit finished work in this session's worktrees; note unfinished work on its item, and copy what matters from this session's scratchpad into an sd note. Never delete unpushed work.
   - On the hub, run the database backup job when its last run is older than an hour.
   - Stop each data-writing container with its tool's `stop`, so it does not stop mid-write.
3. Reply "safe to reboot" with one table: thread, state, and what restarts it after the reboot (launchd, lane, auto-pickup, the next session, the operator).
   If something cannot be made safe now, say "not safe yet", what it waits on and when it ends, in the local zone.

## After the reboot

1. Run the machine's service health check and setup status; restart any service still down or on an old build.
2. Run `sd gate status --json` and `sd-ship lane list` per lane. A prepare the reboot stopped returns to pending on its own. For a merge it stopped, read the pull request's state first: GitHub may have merged it. Retry only an entry `lane list` shows failed.
3. Retry each build the reboot stopped (`sd builds build N`), except in a repository with an open question, which triage holds until the answer.
4. Restart a lane watch for each entry `sd-ship lane list` shows pending or running, and a build watch for each running build in `sd builds list`: the database holds them, not the reply.
