---
title: Cost and usage limits
---

# Cost and usage limits

Agents stop for two reasons that have nothing to do with the code: a subscription reaches its usage limit, or an API bill reaches your own.
This page covers who pays, how to cap it and how to use less.
Prices and limits change often, so this page names none; the vendor links are in [Reference](#reference).

## Know who pays for each call

Write down one line for each account you use:

| Account | Paid by | When it runs out |
| --- | --- | --- |
| Personal subscription | You, a fixed price | Waits for the limit to reset, or bills extra usage if you allowed that |
| Employer's account | Your employer | Their rules, and only their work |
| API key | Whoever owns the key, per token | Keeps billing until a limit stops it |
| Local model | Your hardware | Slows the machine down |

- **Keep work and personal accounts apart.** Whose data may go where is a contract question before it is a cost question.
- **Check which one is active.** An API key in your environment can take the place of your subscription, and each call is then billed. In Claude Code, `/status` shows the login in use.
- **Read the vendor's terms before you use several accounts of one kind.** This page does not advise working around a limit.

## Set a limit that stops

A warning does not help while you sleep. Put a hard limit in three places:

1. **At the vendor.** Set a monthly spend limit in the API console. Check that it stops requests: some limits only send a mail until you turn enforcement on. Then decide whether a subscription may bill extra usage.
2. **On each unattended run.** Limit the turns, the estimated spend and the time:

   ```bash
   timeout -k 10 900 claude -p "List statements in docs/ that the code contradicts." \
     --restricted --tools "Read,Grep,Glob" --strict-mcp-config \
     --max-turns 30 --max-budget-usd 2 </dev/null
   ```

   The dollar figure is Claude Code's own estimate. A run can pass it by the answer in progress and by subagents that still work, so leave room.
3. **In `sd`, on a bill.** `cap_usd_month` in the [provider registry](providers.md) holds a bill to a monthly amount. `sd-review` reserves an estimate of each call before it sends it, and skips an entry whose bill is full. The real cost can come out higher than the estimate. The cap covers entries that `sd` calls itself, by `url`; it does not see what a CLI such as `claude` or `codex` spends.

**Check:** start one run with a limit so low that it must stop, such as `--max-turns 1` on a task that needs several steps. Confirm that your job reports a failure.

## Plan for the limit

- **Look before a long run.** `/usage` in Claude Code shows how much of the plan's limit is left. Do not start twenty builds at 90%.
- **Have a second reader ready.** `sd-review` goes to the next reviewer in the order when one hits a rate limit, and says which one answered.
- **Do not retry in a tight loop.** A job that restarts at once spends the next window as well. Let it fail, and run it at its next scheduled time.
- **Commit in small steps.** When a limit ends a session, the commits stay, and a [handoff note](advice-decisions.md#hand-over-work-in-five-lines) lets the next one go on.

## Use less

The session so far, or its summary, goes along with each message, cached or not. A long session costs more per message than a short one.

1. **Start a new session for a new task.** In Claude Code, `/clear` does it.
2. **Keep long output out.** Write it to a file and show the agent the end: `make check >check.log 2>&1 || { tail -n 40 check.log; false; }`. The `false` keeps the failure visible.
3. **Match the model to the work.** A smaller model or a lower effort does for a rename or a summary. Use the large one for design, concurrency and hard bugs.
4. **Run checks before reviews.** A failing test is cheaper than a model that finds the same thing.
5. **Do not hand out what one search answers.** Most subagents start with an empty context and read the files again, and their tokens count against your limit too.

Cheap work that has to be redone is not cheap. If a smaller model needs three attempts, go back to the larger one for that kind of task.

## Look at it once a week

`sd` shows spend, retries and cancelled builds under **Metrics** in the dashboard, a built-in plugin that Settings, under Plugins, turns on. A run that recorded no cost reads as unknown there, not as zero.
Ask what the most expensive finished task was, and whether it was worth it. Then ask what the cancelled work cost.
A subscription's dollar figures are estimates at API prices. Use them to compare tasks; they are not your bill.

## What remains

A cap limits money. It does not stop an agent from doing the wrong thing cheaply.
For that, see [Reviews that find real bugs](advice-reviews.md) and [Unattended Mac](unattended-mac.md).

## Reference

- Claude Code: [costs](https://code.claude.com/docs/en/costs), [command line options](https://code.claude.com/docs/en/cli-reference), [model and effort](https://code.claude.com/docs/en/model-config)
- Codex: [pricing and limits](https://learn.chatgpt.com/docs/pricing)
- In `sd`: [providers](providers.md), [settings](configuration.md)
