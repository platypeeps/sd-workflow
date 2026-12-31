---
title: Try it without setup, by a sample dashboard and an install that needs no typed clone
created: 2026-12-27
item: sd:15849
---

# Design: try-it-without-setup

## Problem

A newcomer cannot see what sd does before they set it up.

- The quick start needs a hand-typed clone, an install and a server start before one page shows (`docs/quickstart.md`).
- After `--solo`, Tasks holds three setup tasks (`source:bin/sd_install_machine.py::FIRST_TASKS`). Today shows the Get started panel and little else.
- There is no way to look first. Every path writes skills, command links and a database into the home folder.

## Requirements

From the item:

1. Sample data makes Today and Tasks show something at once, with no setup.
2. The install needs no clone typed by the user.
3. Both pair with the measured 15-minute first run. Pack sd:15790 owns that measure.

From the repository's rules:

4. A new flag or file kind needs the operator's yes. The operator gave it for the two additions on 2026-12-27.
5. The dashboard keeps to the standard library and binds loopback only.

## Assumptions

- The newcomer has macOS, `python3` 3.14 or newer, and Git. The pack is built and tested on macOS only.
- "No clone" means that the user types none. The operator ruled this on 2026-12-27.
- "Without setup" means that the sample leaves the home folder unchanged. The operator ruled this on 2026-12-27.
- The GitHub repository stays public, so `raw.githubusercontent.com` serves a file from `main`.

## Approach

Two parts, each useful alone.

### Part 1: `dashboard.sh serve --sample`

The flag serves a throwaway home that holds sample rows. It ends with Ctrl-C, and the folder goes with it.

1. `cmd_serve` in `dashboard/dashboard.sh` sends `--sample` to a new module, `dashboard/sd_dashboard/sample.py`. The module joins the allowed names in `bootstrap.py`.
2. The parent process makes a temporary folder and starts a child with a clean environment.
   - It passes `HOME` as that folder, plus `PATH`, `LANG`, `TERM` and `TMPDIR`. It passes no `XDG_*`, `SD_*` or `REPO_ROOT`.
   - It sets `SYSTEM_TOOLS_LABEL_PREFIX` to a sample-only prefix, so the job inventory looks for no real job.
   - A child is needed because some modules may read the environment at import.
   - `--sample` takes no argument, so nobody reaches the child's own entry by it. The child writes only to an empty folder with the sample's name, and refuses a variable that can name another store.
3. The child runs `sd_db.migrate.initialise`, writes the sample rows, then calls `server.build` with `sample=True`.
4. It takes a free port, as `shots.free_port` does, so a dashboard on 8767 keeps running.
5. It prints the address, and one line that says Ctrl-C removes everything.

The child does not use `server.main`. So it loads no plugin, asks no model and resumes no command.

**The rows.** They go in through the library calls the dashboard uses: `repos.add`, `workflow.capture_task`, `workflow.change_status` and `workflow.add_item_note`. A schema change then breaks a test, not a newcomer's first look. Dates count from the start time, so the sample never ages.

| Sample | Shows on |
| --- | --- |
| Two repositories, made with `git init` in the temporary home | The repository filter on Tasks. Get started stays hidden, as `first_run` is false. |
| One priority 1 task past due | Today, Needs you, as its own row |
| Two more tasks past due | Today, Needs you, as one group |
| Two tasks in progress, with notes | Today, Needs you, and Tasks |
| One task due today | Today, Needs you |
| Two planned tasks and one done task | Tasks |

Titles are neutral and name no person, company or real repository.

**What a press may do.** The visitor can try the work controls. Nothing may leave the temporary folder.

`Dashboard._post` is the one POST door. With `sample` set, it accepts this list and answers 403 to every other address:

- `/api/items`, to file a task;
- `/api/items/<n>`, to edit one;
- `/api/items/<n>/status`, except a move to `ready`, which can start a build;
- `/api/items/<n>/notes` and `/api/notes/<n>/resolve`;
- `/api/snooze`;
- `/api/sample/walk`, which runs the next step of the walk below.

The 403 reads "Sample data: this control is off. Install sd to use it." An allowlist is right here, because a new route is then refused until someone adds it.

**The walk (sd:16458).** A strip on each page takes one sample task to its merge, a press for each of five steps: a commit, `sd-check`, `sd-review`, `sd-ship prepare` and `sd-ship merge`.

- The commands are the pack's own. A stand-in answers for the reviewer, and the strip says so (operator 2026-12-30).
- GitHub is a bare repository in the temporary home, with a double of the GitHub calls `sd-ship` makes. `dashboard/sd_dashboard/sample_remote.py` holds both stand-ins, and the tests of `sd-ship` use the same copy (operator 2026-12-30).
- A command gets a `PATH` with the stand-ins and the system's folders only.
- The step number moves only after its step succeeded, and each step may run again.
- A command gets its own `TMPDIR` in the temporary home, named as a live run's. A gate start then cleans up there and not in `/tmp` or the caller's temp folder.
- A step redraws the strip and does not reload the page, so text typed while it runs stays.

**The reads.** Some pages describe the machine and not the database: Machines, or the load on Queue. A sample that shows them puts real data under its own label. So the GET door has a list too, `sample.READS`. Any other read answers 403: "Sample data: this page is off. It would show your machine or its files. Install sd to use it." Today, Queue and Help stay on the list and take fixed values in place of the load, the gate slots, the open sessions and Help's live values.

**The label.** `/ui/sections.js` gains `SHELL_SAMPLE`. The shell draws one strip on every page: "Sample data. Nothing here is saved."

### Part 2: `install.sh`

One file at the repository root:

```bash
curl -fsSL https://raw.githubusercontent.com/platypeeps/sd-workflow/main/install.sh | sh
```

To look without an install:

```bash
curl -fsSL https://raw.githubusercontent.com/platypeeps/sd-workflow/main/install.sh | sh -s -- --sample
```

The script makes the clone itself, then hands over to code that exists.

1. The whole script is one function, called on its last line. A download cut short runs nothing.
2. It checks `git --version` and that `python3` is 3.14 or newer. A failure names the fix and writes nothing.
3. With `--sample`, it makes a shallow clone in a temporary folder, runs `serve --sample`, and removes the folder at the end.
4. Without it, the script refuses when `sd` is already installed from another folder. Otherwise the install would point that machine's commands at the new clone. It checks `sd` on `PATH` and `~/.local/bin/sd`.
5. It clones into a spare folder beside `~/sd-workflow` and renames it into place, as `_clone_serving_tree` does.
6. It runs `python3 bin/sd_install.py --solo` there. A second run finds the clone, skips step 5 and runs `--solo` again.

The clone is a full one on `main`. So `--pull`, the undo and `--uninstall` work as documented.
`--sample` is the only argument. A repository is set up afterwards with `--repo`, because that step asks questions and a piped script has no keyboard input.

### Where the user finds it

- `docs/quickstart.md` opens with the sample line, then the install line. The three-line clone block moves below, for people who read a script before they run it.
- `README.md` names both lines above its quick start. Its review walk-through keeps its own clone.
- `docs/index.md` links the sample.
- Today's Get started panel and the last lines of `--solo` name `serve --sample`.
- `dashboard.sh --help` and `v2/help.md` describe the flag.

### Rejected

| Alternative | Reason |
| --- | --- |
| Sample rows in the real database | They mix with real work and need a removal step. One missed row shows in every count. |
| A ready-made sample database file | It goes stale at each migration, and its dates age. |
| `uvx`, `pipx` or a PyPI package | `pyproject.toml` declares no distributable package, and the install links commands from a checkout. It also adds a tool to install first. |
| Homebrew | It needs a second repository and a release step. |
| A hosted demo | It needs a server and spend, and the dashboard binds loopback only. |

## Non-goals

- No sample for builds, the merge lane, reports or plugin pages. Those pages show their empty state.
- No install without Git. The update, the undo and shipping all use it.
- No Python install. The script names the version it needs and stops.
- No Linux or Windows support.
- No kept sample. Each start is new.
- No change to `FIRST_TASKS` or to the first-run test.
- No measure of the 15 minutes. That stays with pack sd:15790.

## Failure table

Every test below is new.

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| Start the sample | A temporary folder | Seeding fails partway | The child exits with the reason. The parent removes the folder and exits 1. | `test_a_failed_seed_leaves_no_folder` |
| Serve the sample | None | Ctrl-C | The child stops, then the parent removes the folder. | `test_an_interrupt_removes_the_folder` |
| Serve the sample | A temporary folder | The parent is killed outright | The folder stays in the system's temporary space. The next start uses a new one. | `test_a_leftover_folder_does_not_stop_the_next_start` |
| Read in the sample | None | The caller's variables name the real database or a hub | The child never receives them. | `test_the_child_gets_no_variable_of_the_caller` |
| Start the sample | None | The child's entry is run by hand, in a home that may hold a real database | It refuses before it writes and exits 2. | `test_the_seeding_entry_refuses_every_home_but_the_one_it_was_given` |
| Read in the sample | None | The page would show this machine's jobs, sessions or files | The GET door answers 403. | `test_a_read_of_this_machine_is_refused` |
| Read in the sample | None | A page that is on starts to read this machine | A test watches each read and fails. | `test_a_page_that_is_on_touches_only_the_sample` |
| Press in the sample | Sample rows | The press would reach a job, a model or GitHub | The POST door answers 403 before the action is built. | `test_every_post_route_off_the_list_is_refused` |
| Press in the sample | Sample rows | A move to `ready` starts the dispatcher | The door refuses that target. | `test_a_move_to_ready_is_refused` |
| Download `install.sh` | None | The download stops halfway | The function is never called. | `test_a_cut_script_runs_nothing` |
| Check the tools | None | Python is too old, or Git is missing | It names the fix and exits 2. A new run starts again. | `test_a_missing_tool_writes_nothing` |
| Check for an install | None | `sd` is served from another folder | It names that folder and the update line, and exits 1. | `test_an_existing_install_is_left_alone` |
| Clone | A spare folder | The network drops | The script removes the spare. `~/sd-workflow` does not exist yet. | `test_a_failed_clone_leaves_no_target` |
| Clone | `~/sd-workflow` | The name holds something else | It refuses and does not touch it. | `test_a_foreign_folder_is_refused` |
| Run `--solo` | Skills, links, database, config | It stops partway | Run the same line again. `--solo` finishes a half-made database today. | `test_a_first_run_clones_and_a_second_run_finishes_the_install` |

## Slices

1. **The sample.** `sample.py`, `bootstrap.py`, `dashboard.sh`, the POST door, `SHELL_SAMPLE`, the strip, Get started, the `--solo` lines, Help and the quick start. A normal server passes no `sample` and serves as before.
2. **The install line.** `install.sh`, its tests, the README, the quick start and the index. No existing install changes.

Both slices can meet other open designs:

- Pack sd:15925 plans a strip and a POST refusal for its preview. The item that lands second reuses the first one's strip and door.
- Built-in plugins, slice 2, also edits `docs/quickstart.md` and `v2/help.md`. The second to land rebases. Neither needs the other.

## Acceptance criteria

- [ ] `dashboard/dashboard.sh serve --sample` in an empty home prints an address, and `/today` and `/tasks` there answer 200.
- [ ] A DOM test on the sample finds at least four rows in Today's Needs you, nine rows in Tasks with done shown, and no Get started panel.
- [ ] A DOM test finds the sample strip on Today and Tasks. On a normal server it finds none.
- [ ] A file listing of the caller's home is the same before the sample starts and after it ends.
- [ ] The sample starts while another dashboard holds port 8767, and that dashboard's `/health` still answers 200.
- [ ] A test walks every POST address in `ROUTES` and the page registry. Each one off the list answers 403.
- [ ] In the sample, filing a task, editing it, adding a note and moving it to done each answer 200.
- [ ] `install.sh` in a fresh home, with Git's `insteadOf` pointing at this checkout, exits 0. `~/.local/bin/sd today` then lists the three first tasks.
- [ ] A second run of `install.sh` exits 0, and the database holds the same rows.
- [ ] After that install, `bin/sd_install.py --pull --dry-run` exits 0.
- [ ] `install.sh --sample` leaves no new file in the home or the temporary folder after Ctrl-C.
- [ ] `sh -n install.sh` exits 0, and `make check` exits 0 on each slice's head.
- [ ] The first-run measurement of pack sd:15790 records two times: from the pasted sample line to Today with rows, and from the pasted install line to the real dashboard.

## Risks

- Accepted: `curl | sh` runs code the user has not read. It carries the same trust as the clone, and the quick start keeps the clone block.
- Accepted: the install line follows `main`, as the clone does today. A broken `main` breaks a first install.
- Accepted: pages other than Today and Tasks look mostly empty in the sample, and Machines is off.
- Accepted: cookies ignore the port. A real dashboard open in the same browser may ask for one reload after a sample visit.
- Not verified: that no GET page reads outside the temporary home. Some pages run `launchctl`, which reads the login session and not `HOME`. Slice 1 checks each core page.
- Not verified: that the label prefix hides the two jobs that `--jobs on` loads. Slice 1 checks it on a machine that has them.
- Not verified: that each address on the list writes only to the database. Slice 1 reads each handler before it joins the list.
- The 403 test is tied to the route tables of the tested commit, so a new route is refused by default.
