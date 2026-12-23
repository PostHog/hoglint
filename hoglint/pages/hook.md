# The hoglint hook

The pre-commit hook runs `hoglint check --index` before each commit.
It checks the staged tree: the code, `hoglint.toml`, the preset, `hoglint.ledger` and `hoglint.exceptions.toml`, as you will commit them.
It compares the result with HEAD.
An old problem does not block.
A new problem blocks.

## What the hook checks

- New findings of a blocking rule.
- The ledger: it must equal the scan.
- Ledger lines that this commit adds when the policy does not change. A line of a finding that only moved is no new debt. CI judges a move the same way.
- The exceptions: each exception must be complete and must match a finding.
- For a rule that keeps removal records (`removals`): a coupling the ledger records as removed may not come back, a package with no row of the rule may not take its first, and the ledger must hold the records of the couplings this commit removes.
- A product that claims the Isolated level must pass it. A product claims the level where the config's `claimed_by` says, such as narrowed contract-check inputs or a key in its manifest.
- New code that hoglint cannot judge (a new unknown).
- Source files that hoglint cannot read.

## The line scope: `hoglint check --index --lines`

A hook can run `hoglint check --index --lines`, so that a commit stops only on what it owns.
hoglint reads the staged diff against HEAD (no context lines, with renames found) from the same staged tree that it checks.

- A new finding blocks when one of its places sits on a line that the commit adds or edits, or in a file that the commit adds. A finding with no line blocks when its module's file is new.
- New code that hoglint cannot judge blocks on the same terms (exit 2).
- A file that only moved owns none of its rows: debt in a renamed file does not block.
- A stale ledger line blocks when the commit caused it: the commit fixed accepted debt and did not shrink the ledger. Run `hoglint ledger shrink`, then stage `hoglint.ledger`.
- A staged `hoglint.ledger` that removes or lowers a line while the staged code still has the finding blocks. `hoglint ledger shrink` reads the working tree, not the index, so this happens when the code fix stays unstaged (with `git add -p`, say). Stage the code fix too, or unstage the ledger change.
- Ledger lines that the commit adds block. So does a problem in `hoglint.exceptions.toml` when the commit stages that file.
- Removal records and clean packages are not checked here. `hoglint compare` checks them. A repo can run it before a push and in CI. When it says that the ledger must keep removal records, run the command it names, then commit `hoglint.ledger`.
- A config error blocks (exit 2) when the commit stages the config or a file that it extends. It also blocks when the staged code causes it and HEAD does not have it, such as a class that matches two kinds. Any other config error exits 3: hoglint did not judge the commit, the commit continues, and CI runs the full check.
- Everything else does not block. One line counts it, because CI will fail on it. `hoglint check --index` shows it. After a quick check the line counts nothing (see "The quick check").
  When all of it is findings that moved with a renamed file, the line says so and names the fix: run `hoglint check --write-ledger`, then stage `hoglint.ledger`.
  When some of it is new against HEAD, the line says that the commit may have caused it: a change on a staged line can break code on a line that the commit does not change, such as a caller of a name that an export stops handing out.
- An advisory row on a staged line gets one line. It never blocks.
- An exception that the commit adds or widens in `hoglint.exceptions.toml` and that allows a finding gets one line. It does not block: the owners of the exceptions file review it in CI. An agent must not add exceptions to silence a finding.
- Ledger debt on a line that you changed is listed, at most 10 rows, then a line that names `hoglint check --index --lines --json`, which lists every row. It never blocks. Fix it if the repair fits the change, then run `hoglint ledger shrink` and stage `hoglint.ledger`. Do not turn the commit into a cleanup sweep. Never add ledger lines or exceptions to silence it.
- Debt on a changed line whose ledger line the commit adds itself is listed apart. It is new debt, and the ledger growth blocks.
- Every row that blocks is printed. Nothing that blocks is cut; only the debt list stops at 10 rows.
- When `hoglint` is not on PATH, the hints name the command that ran, so that you can run them.

The exit codes are the same as below. CI runs the full check without the line scope.

## The quick check

`hoglint check --index --lines` checks only the files that your commit stages, against an index of the repository that hoglint keeps under its cache. Every worktree of the repository shares the index, and each check adds the files it checked.

- A rule that needs more of the repository than the staged files to decide is not checked at the commit. The push (`hoglint compare`) and CI check it. `lines.focus.deferred` in the JSON names these rules.
- The output does not count the findings off your staged lines. It prints one line instead:

      hoglint checked only your staged files, against a stored index (N rules deferred). Pre-push and CI run the full check.

- The index can be older than your checkout. hoglint checks again the files that your staged files read and that changed since the index saw them, up to 50. A row that still reads an older index entry does not block, and the line above says how many did. The push and CI judge them.
- Some commits need the full check, and hoglint runs it itself: a commit that stages `hoglint.toml`, `hoglint.exceptions.toml` or another policy file, a commit that renames a file and has a row that blocks, and a few cases that the index cannot decide, such as a stale ledger line when the index does not know HEAD's count of it. The output is then the full check's.
- A blocked commit that you try again with no change blocks again, by the same check or by the full check. One exception: a problem of a deferred rule, which a full check found. The quick check does not look for it, so the retry can pass. The push and CI block it.
- When HEAD's ledger already has a stale line that your commit did not cause, the line does not block you. But hoglint cannot tell that from the index alone, so more commits need the full check. Run `hoglint ledger shrink` and commit `hoglint.ledger` to end this.
- When there is no index for your policy yet, or when it is older than 7 days, the check runs the full check and builds the index from it. That check is the slowest. Each policy keeps its own index, so worktrees on different policies do not rebuild each other's, and a change to a rule's `doc`, `why`, `ways` or `example` alone keeps it. A change to a data file that the policy names, such as a rule's `classify` file, is a new policy. In one clone, one worktree builds an index at a time, whatever its policy; the others run the full check meanwhile.
- When a rule reads what a pack knows about your classes, such as which ones are models, a commit that may change it also runs the full check and builds the index again: for example a new model, a model with another base, or a setting whose value names what the code loads or which model it uses. A commit that adds or edits code that loads what a setting names does this too. `lines.focus.reason` says why. When hoglint cannot tell which files such a fact rests on, every commit that changes a file does this, and the reason names the pack.
- When the quick check fails, hoglint runs the full check for that commit instead. The next commit tries the quick check again.
- When a store under hoglint's cache has no room for the index, the checks of that policy run the full check for an hour. Any other failure to build the index costs only that commit: the next commit builds it again.
- `HOGLINT_NO_ANSWER_CACHE=1` turns the index off: every check is the full check. CI sets it.
- The JSON says what ran: `lines.focus.mode` is `quick`, `first-run` or `full`, and `lines.focus.reason` says why (`hoglint help json`).

## Exit codes

| Exit | Meaning | The commit |
|---|---|---|
| 0 | No new problem. | Continues. |
| 1 | A new problem. The output names each problem and what to do. | Stops. |
| 2 | hoglint cannot decide: new code that it cannot judge, a config error, or a file that it cannot read. | Stops. |
| 3 | hoglint could not run. It prints one line. With `--lines`, also: a config error that the commit does not cause (it stages no config file, and HEAD has the same error), or code on a staged line that a part of hoglint failed on. A file that hoglint cannot read, such as a link that leads nowhere, is no such failure: it exits 2. With `compare`, also: a base engine that cannot install, start or answer; the full output follows. A run stopped by SIGTERM, such as a hook's watchdog sends at its deadline, exits 3 too, after it removes its base checkout and work directory. | Continues. CI runs the full check. |

## What to do

| Problem | Do this | Safety |
|---|---|---|
| A new finding | Do the fix that the output gives. `hoglint explain <rule>` gives more. | As the output says. |
| No fix fits | Stop and tell the person. | Needs a person. |
| Stale ledger lines | Run `hoglint ledger shrink`, then stage `hoglint.ledger`. The command only removes lines. It keeps a level line. | Safe. |
| The staged ledger drops a line of a finding that the staged code still has | Stage the code fix too, or unstage the ledger change: `git restore --staged hoglint.ledger`. `hoglint ledger shrink` reads the working tree, not the index. | Safe. |
| A group no longer passes a level that the ledger records | The group loses the level. Stop and tell the person. The person fixes the code so that the group passes again, or runs `hoglint ledger shrink --drop-levels` (or `hoglint check --write-ledger --drop-levels`). | Needs a person. |
| `hoglint.ledger` holds git conflict markers | Take master's `hoglint.ledger`, then run `hoglint check --write-ledger`, then stage `hoglint.ledger`. On a conflicted file the command starts from HEAD's ledger and writes the scan; it keeps no line of either side. | Safe. |
| Findings that moved | Run `hoglint check --write-ledger`, then stage `hoglint.ledger`. The command records the new places, refuses new debt, and keeps the level line of a group that no longer passes the level. | Safe. |
| The commit adds ledger lines | Remove them. Fix the findings, or stop and tell the person. | Needs a person. |
| Removal records the ledger must keep | Run `hoglint check --write-ledger`, then stage `hoglint.ledger`. It adds the records and never drops one. | Safe. |
| A removed coupling comes back, or a clean package takes its first row | Use the export of the target. If the coupling must come back, stop and tell the person: a person writes an exception that names the whole coupling. | Needs care, or a person. |
| A problem in `hoglint.exceptions.toml` | Stop and tell the person. A person writes and reviews exceptions. | Needs a person. |
| The commit adds an exception that allows a finding (it does not block) | If you added it to make the check pass, remove it, and fix the finding or tell the person. | Needs a person. |
| A product fails the level that it claims | Do the fixes that the output gives. If the claim is narrowed inputs, such as a turbo.json, and a reason names a file that they do not watch, add the file to the watched inputs. If the claim is a key, such as `isolated: true`, hoglint derives the watched files, so fix each reason in the code. To remove the claim, stop and tell the person: the product is then no longer isolated. | Safe, needs care, or needs a person. |
| New code that hoglint cannot judge | Use a literal name. Else stop and tell the person. | Safe, or needs a person. |
| A file that hoglint cannot read | If it does not parse, fix it where the message says. If it is a link, point it at a file in the repository, or remove the link. If it is broken on purpose, or you did not add or change it, stop and tell the person: the config's `[discovery] exclude` keeps a file out. | Safe, needs care, or a person. |
| A config error | The output names the file and the line. Correct the error, then stage the file. If you did not change the file, stop and tell the person. | Needs care, or a person. |
| A config error that the staged code causes | The output names the code. Change the staged code, then stage the file. If the code must stay as it is, stop and tell the person: the config must change. | Needs care, or a person. |

## Do not do these things to make the check pass

- Do not edit `hoglint.ledger` by hand. Do not record new lines with `--write-ledger --record-growth`. Do not remove level lines with `--drop-levels` (on `hoglint ledger shrink` or `hoglint check --write-ledger`).
- Do not add an exception.
- Do not change `hoglint.toml`, the preset or the hoglint version.
- Do not use `git commit --no-verify`. CI runs the same check, and more.

## When the hook lets a commit through

If hoglint cannot run at all, it exits 3 and prints one line, and the hook lets the commit continue.
This happens when the native module is missing or was built from other sources, when the engine stops with an error or a panic, or when the hook cannot find hoglint.
A wrong block costs more than a miss, and CI holds the full check.
The line is:

    hoglint did not check this commit, because hoglint could not run: <reason>. The commit continues. CI runs the full check. To repair hoglint, see `hoglint help hook`.

To repair hoglint, run the pinned version: `uvx --from hoglint==<the version uv.lock pins> hoglint ...`, or install it again in the project's venv with `uv sync`. In a hoglint checkout, run `bin/build`.
hoglint run through `uvx` reads the project's third-party packages from the project's venv (`$VIRTUAL_ENV` or `.venv`), or from the interpreter that `[discovery] python` names.
Set `HOGLINT_TRACEBACK=1` to see the traceback of a crash.

A problem with the cache does not stop a run.
hoglint runs without the cache and prints one line.

Any real answer blocks: a finding, a config error, an unknown in new code, and a file that hoglint cannot read.

## The first check on a machine

The first check with a new hoglint version fills the cache.
It is slower than the next checks, and it says so in one line:

    hoglint: the pack memo is empty, so this check fills it. This check is slower than the next ones.

The first `hoglint check --index --lines` of a repository builds the index of the quick check.
It runs the full check and records what the index needs in `changes/` and `focused/` under the cache root, so it is slower than the full check.
Later checks in every worktree of the repository use the index.
`changes/` holds up to eight snapshots per worktree and one per index of the quick check, at most 2 GB in all.
Set `HOGLINT_NO_ANSWER_CACHE=1` to turn off these stores and the other answer caches.

## The hook commands

The pre-commit hook stays `hoglint check --index --lines` (or `hoglint check --index`). Two more commands serve a repository's other git hooks. Each writes one outcome object with `--json-out` (`hoglint help json`). The hook decides when to run them, with which engine, and against which upstream.

### `hoglint hook warm --upstream <rev>`

It stores the summary of the merge base of HEAD and the upstream, then the summary of HEAD, so a later `hoglint compare --base <merge base> --head <commit>` reads both from the store and scans neither. A hook runs it after a checkout, a merge, a rebase or a commit.

- One warm per merge base and engine runs on a machine at a time. It holds a lock under hoglint's cache. The lock goes when the warm ends, however it ends, so a warm that was killed never blocks the next.
- It runs `hoglint warm-base --base <merge base>` at the lowest CPU priority, with no input. That looks up the summary that `compare` reads for the merge base: the merge base's code under the engine that the merge base pins, which may be another hoglint version than the branch's, and under its policy. When the store holds it, nothing is scanned: outcome `stored`. Else it scans the merge base as `compare` does, through the pinned engine: outcome `warmed`.
- Then it runs `hoglint warm-head --head <HEAD>`, also at the lowest CPU priority. That looks up the summary that `compare --head` reads for the commit: the commit's code under its own policy and this engine. When the store holds it, nothing is scanned: outcome `stored`. Else it runs the head as `compare` does: outcome `warmed`. A branch that renames Python modules still runs its head at the push.
- The head is warmed whatever became of the merge base. One warm per head and engine runs on a machine at a time (`running-elsewhere`), and at most two head scans run on a machine at once. A warm that finds no free scan slot waits for one until its deadline. Each warm removes the lock files of heads that nothing used for a day.
- Before the head's scan starts, and again once it has a slot, the warm checks that HEAD still names its head. When a newer commit moved HEAD, the head's outcome is `superseded` and nothing is scanned: the warm of that commit stores it.
- At the deadline (`--deadline`, 300 seconds by default, for the merge base and for the head each) it sends TERM to the child and every process it started, such as an install of the pinned engine, and KILL to what is left 5 seconds later. The deadline covers the lookup too, and the head's covers the wait for a slot. `warm-base` then removes its base checkout.
- `--background` starts the warm in its own session, with no output, and returns at once. git waits for its hooks; this does not make it wait. It is not supported on Windows (exit 3).

| Exit | Outcome, of the merge base and of the head |
|---|---|
| 0 | `stored`, `warmed` (the summary is stored now, whatever the findings of the commit), `running-elsewhere` (another warm of this merge base, or this head, runs), `no-merge-base`, `superseded` (the head only). |
| 3 | `timeout`, `could-not-run`, of either. One line says why. |

A warm never exits 1 or 2: it judges nothing.

### `hoglint hook pre-push --head <sha> --upstream <rev>`

It judges one pushed commit: `hoglint compare --base <merge base> --head <sha>`, with the output of compare. A hook runs it once per pushed commit.

- When a warm of the same merge base runs, it waits for it to end (`--wait`, at most 60 seconds by default), and says so in one line. The wait does not shorten the deadline.
- When a warm of the pushed commit runs, it waits for it only while that warm should end before a scan of its own would, and says so in one line. The estimate comes from this machine's records: the last head scan of a warm, less the time the running warm's scan has taken (none while it waits for a slot), against the last push that ran the head itself. Without both records, or when the warm would take longer, it runs compare at once. Both waits together take at most `--wait`.
- At the deadline (`--deadline`, 120 seconds by default) it sends TERM to the compare and every process the compare started, such as the base's pinned engine, and KILL to what is left 5 seconds later. A TERM to `hook pre-push` itself does the same.
- Ctrl-C stops the compare and everything it started, and exits 130.

| Exit | Meaning | The push |
|---|---|---|
| 0 | compare exits 0: no new problem. | Continues. |
| 1 | compare exits 1: a new problem. compare's output names each problem and what to do. | Stops. |
| 2 | compare exits 2: hoglint cannot decide. | Stops. |
| 3 | hoglint did not judge the commit: no merge base (fetch the upstream), the deadline, compare exit 3, or a crash. One line says why. | Continues. CI runs the full check. |

## Where the full check runs

CI runs `hoglint compare --base <merge base>` as a required check.
A repo can also run `hoglint compare --base <merge base> --head <pushed commit>` before a push; `hoglint hook pre-push` runs that compare for a hook.
With `--head`, hoglint judges the code and the policy of that commit, not your working tree: files that you did not commit do not change the result.
It does what the hook does, and also:

- It blocks new debt that the code adds against the merge base.
- It lets new debt through when a complete exception in the change allows it. A complete exception has a reason, owners, a scope, a review date and a match. It lists that debt under "needs a person's review". The owners of the exceptions file review it.
- It lets new debt through when the change's own change to `hoglint.toml` or the preset drops it, with the same engine on both sides. It lists that debt under "needs a person's review". The owners of the policy files review it.
- It labels each change to `hoglint.toml`, the preset or the exceptions as tighten or relax. A relaxation needs the review of the owners.
- It blocks when the engine of the base commit cannot run.
- It checks removal records and clean packages, which the line scope leaves out.
- It checks the rules that the quick check defers, and the findings off your staged lines.

## More output

- `hoglint check --index --all` prints every row: each finding, each advisory row and each old unknown.
- `hoglint check --index --lines` prints what the commit's staged lines own, in full (see "The line scope").
- `hoglint check --index --rule <rule>` prints the rows of one rule.
- `hoglint explain <rule>` prints the purpose of a rule, its fixes and an example.
- `hoglint compare --base <ref> --all` prints every section of the comparison.
