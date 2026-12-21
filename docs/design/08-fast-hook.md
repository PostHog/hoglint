# 8. The fast hook: the reuse plan, its stages, and three roads turned down

> Design record by topic, compiled Nov 11, 2026, from the decision log and the research.
> Current as of Dec 7, 2026. D173 (the line scope leaves removal records to `compare`, run before a push) is the latest change.

## As it stands

- The pre-commit hook runs `hoglint check --index --lines` and reads its exit code; there is no hook command and no adapter.
- A new finding blocks only when its place is on a staged added or edited line, or in a new file.
- Also blocking: a stale ledger line the commit causes, ledger growth, and a staged ledger that drops a line for debt the staged code still has.
- Removal records and clean packages are not judged in the line scope: `compare` judges them, and PostHog runs it before a push and in CI (D173).
- `compare --head <rev>` judges that commit's tree, code and policy, as `--index` judges the index's tree; files not in the commit do not change the verdict (D175).
- A staged exception that allows a finding does not block; the hook prints a notice, and the exception's owners review it in CI.
- Everything else is counted in one line for CI, and accepted debt on a changed line is listed but never blocks.
- Exit 0 and 3 let the commit through, 1 and 2 stop it; a config error the commit does not cause or an extractor fault exits 3.
- `--json` prints one versioned object with every row; `--json-out` writes the same object to a file next to the text.
- Reuse is exact and on Hoglint's own store: a hook run reuses HEAD's stored summary and the pack memo.
- On a store miss (the first commit after a pull), the line scope runs HEAD's tree only when what the commit owns needs it (D167).
- Not built: stored rule rows, whose keys cost more than the judging they skip, and the partial link.
- The target is not met: a warm hook on the PostHog monorepo took about 10 s on a loaded laptop on Dec 7.

## Decided

**D224 (Dec 15, 2026).** Project the line report for `check --index --lines --json-out`, including exit 3. Defer immutable plugin listings and ownership providers until first use.

**The bar** (owner, Nov 11): the design targets a pre-commit hook that runs on every commit in 2 to 3 s.
It may check a subset (the staged files and everything related) if the lint quality is on par with a full check.
- The architect's reading (D60): about 2.2 s or less on a quiet machine.
  A hook on every commit adds bars that speed does not cover: the memory of several checks at once, a cold first run, and a wrong block being worse than a miss.
  A subset is allowed only when the replay check (stage S0) shows that it reports what the full check reports for the commit.

**The road: exact reuse on Hoglint's own store, in stages; not salsa** (architect, D61, Nov 11).
- **The model: stored answers with traces.**
  Each file has an interface with a digest.
  Each stored answer records the files it read and their interface digests.
  A file's answer is reused when its content and every digest in its trace are unchanged.
  Whole-graph rules reuse by the digest of the relation they read.
  A cold run (CI, the first run) is today's full run.
- **The stages** (from `docs/research/incremental-plan.md`; times are estimates for a leaf commit):

  | # | Stage | Leaf commit after it (estimate) |
  |---|---|---|
  | S0 | Oracle and replay harness | 3.9 s |
  | S1 | Rule-row and label memo | void after D69 (was 3.3-3.5 s) |
  | S2 | Aggregate relations, partitions, summary delta | 2.9-3.2 s |
  | S3 | Packs per item with a traced reader | 2.2-2.6 s |
  | S4 | N3b facade with per-file traces | 2.1-2.5 s |
  | S5 | Link traces, per-name interfaces (oracle only) | no change |
  | S6 | Answer store read by key | no change |
  | S7 | Partial link ("the flip") | 0.9-1.3 s |

- S0 to S4 alone ("alternative A") were estimated at 2.1-2.6 s per leaf commit, exact, with the fewest new failure modes.
  S5 to S7 are the stretch to about 1 s (architect, Nov 11).
- **D69 (Nov 11): stage 1 is not built.**
  Measured before building: the hit rate is fine (99.87 % of row keys unchanged between a commit and its parent), but computing all row keys costs 2.1-3.0 s on one thread, against 0.66-1.0 s for the judging it would skip.
  Reuse of rule rows pays only when unchanged rows are not read at all: traces and the partial link (stages 5 to 7).
  Stage 2 in its "full graph present" form falls with it.
- Each stage has a stop rule (for example, S1: a hit rate under 80 % of rows, or a leaf saving under 0.3 s).
- Order: S0 and N3b first; then a types-and-lint pass; then S3 and S5 side by side, each build agent in its own git worktree; then S6; then S7.
- Size estimate: 13,200-20,700 lines for all eight stages, against 25,263 lines for the native port so far.
  Size was not set as a limit (owner, Nov 11); that is a statement about effort, not a choice of road.

**The line scope: `check --index --lines`** (owner, Dec 4; D155).
The owner picked the line scope. The hook-shape review (Codex and a blind reviewer) advised against a dedicated hook command and a JSON adapter, after the owner had asked for a hook mode to be scrutinized. So Hoglint gets a line scope on `check`, and PostHog's hook becomes an exit-code check that calls Hoglint directly.
- The diff: `git diff-tree -r -M -z --raw -p -U0 --inter-hunk-context=0` of HEAD's tree against the tree the scan read (the index written once), so the scan and the diff read one snapshot. Paths come from the NUL-separated records, hunks from the patch in the same order. Plumbing reads no porcelain diff config.
- What blocks: a new finding of a blocking rule, a removal hit (until D173) or a blocking unknown with a place (any witness, or the shown site) on an added or edited line or in a new file; a finding with no place when its module's file is new; a stale ledger line the commit caused; a ledger line the staged ledger removes or lowers while the staged code still has the finding (D158); ledger growth; the removal records the commit owes (until D173); header problems when the ledger is staged; exception problems when the exceptions file is staged; a config error in the config or its `extends` chain when the commit stages one of them; a config error the staged code causes that HEAD's tree does not have under the same policy (D166).
- A stale line is caused by the commit when HEAD's scan, under the run's policy, counts more of it than the run does, and no HEAD witness of it sits in a file the commit renames (a move asks for `--write-ledger`, and CI judges it). HEAD's scan is read only when the run has a stale line, mostly from the summary store.
- What does not block: everything else (findings off the staged lines, moved findings, lost and new level lines, failed claims, stale lines the commit did not cause). One line counts them: "N findings outside your staged lines will fail CI; run `hoglint check --index` to see them". When all of them moved, the line names `hoglint check --write-ledger`; when one is new against HEAD, it says the commit may have caused it (D160).
- Exit codes stay the hook's: 0 continue, 1 and 2 stop, 3 continue. A config error the commit does not cause (no staged config file, and HEAD's tree has it too) exits 3, and so does a commit whose only owned problem is code a part of Hoglint failed on (the extractor cause): Hoglint could not judge it, CI does. A staged file Hoglint cannot read (a link that leads nowhere) carries the extractor cause too, but the fault is in the file, so it exits 2 (D160).
- Never blocking: one line per advisory row on a staged line, one line for the exceptions the commit adds or widens that allow a finding (D159), and the accepted debt on changed lines (one row per finding at its first changed place, at most 10, then "and N more" with the command that lists every row), with the words: fix it if the repair fits the change, no cleanup sweep, `hoglint ledger shrink` after a fix, never a ledger line or an exception to silence it. A finding with no line is left out of that list. Debt whose ledger line the commit adds itself is listed apart, as debt the commit records (D160).
- Every row that blocks is printed; nothing that blocks is cut. Only the debt list stops at 10 rows. The hints name the command that ran when `hoglint` is not on PATH.
- A stored summary serves the line scope as it serves the hook: witnesses, lines and equality are in its findings section, so the output equals a live run's.

**The line scope's gaps and words** (the driver's brief for 0.3.5, Dec 7; D158 to D160; from a blind test of 36 hook cases).
- A staged ledger that removes or lowers a line while the staged code still has the finding blocks, as one `ledger-dropped` problem that names the cause (`hoglint ledger shrink` reads the working tree, so `git add -p` gets here) and the two fixes: stage the code fix too, or unstage the ledger change. HEAD's ledger is read only when the commit stages the ledger (D158).
- An exception the commit adds or widens in the exceptions file that allows a finding gets one line that does not block. Its owners review it in CI (CODEOWNERS), as decided for D155. The JSON carries the same fact for telemetry (D159).
- Words: "1 problem", not "1 other problem", when no finding blocks; "Do not hand-edit" the ledger, since a fix can be a Hoglint command; a staged config error in the frame of every other block; a file Hoglint cannot read says the fault is in the file; the line that counts what CI judges names the safe fix for moves and warns when a row is new against HEAD; debt the commit records itself is not called existing debt; the debt cap names the command that lists every row (D160).
- HEAD's scan is read only for a stale ledger line (as before) or a finding off the staged lines, and then only its findings section. Measured on the model repository (same-minute pairs, a warm store, a commit with one finding off its staged lines): reading the whole summary as the stale-line check did cost about 0.02 s wall and 0.016 s CPU; the findings section alone is inside the spread. Not measured at real size.

**HEAD's summary on a store miss** (the driver's brief, Dec 7; D167).
- Decided: `check --index --lines` defers HEAD's summary when the store misses it. It is computed only when what the commit owns needs it: an unknown or a new finding on a staged line or in a new file, a stale ledger line, or a staged ledger file (`StagedLines.needs_head`). A rule with `removals = true`, and `--write-ledger`, compute it before the run as before. Plain `check --index` is unchanged.
- Without it the run judges the same and says less off the staged lines: the unknowns there stay `unattributed` and are not counted, a finding there that only moved counts as a finding, and the line never says the commit may have caused something. `lines.head_skipped` and `lines.outside.unattributed_unknowns` say so in the JSON.
- Why: only what the commit owns blocks, and HEAD decides only those questions. After a pull, HEAD's run doubled the hook (study of Dec 7).
- Measured on PostHog (Dec 7, same-minute pairs): no change, warm or after a pull (334 G both). Its preset's crossings rule keeps removal records, and the removal check reads HEAD's removal rows: a record the commit owes blocks, so skipping HEAD there would be a wrong pass. The after-pull doubling stays until the removal check gets HEAD's rows another way, such as a summary of HEAD published by CI (D14).
- Considered and rejected: skipping HEAD also for the removal check (a wrong pass on an owed record); freeing the staged graph before a late HEAD run (the run is still read after it, by moves and outputs).
- Replaced in part by D173: the line scope no longer runs the removal check, so a rule with `removals = true` no longer computes HEAD before the run.

**Removal records move to the pre-push step** (owner, Dec 7; D173).
- Decided (owner): PostHog gets a blocking pre-push step with 0.3.5 and its pin, `hoglint compare --base <merge base> --head <pushed commit>`. The removal-record check moves out of the pre-commit hook into that step.
- In the line scope, the removal check does not run: no owed record, no comeback and no clean-package hit blocks or counts there, and a rule with `removals = true` no longer computes HEAD's summary. `check` without `--lines`, `check --write-ledger` and `compare` keep the check.
- Mine (D174): the comebacks and clean-package hits leave with the owed records, over keeping them in the line scope, because both read HEAD's removal rows too, so keeping them keeps HEAD's run after a pull. `public-surface`, PostHog's one rule with `removals`, has no ledger, so its rows never blocked a commit on their own.
- Why: the removal check was the only reader of HEAD on a store miss that the commit's own lines do not decide (D167). After a pull it doubled the hook on PostHog: 43.9 s CPU with it and 24.0 s with a scratch switch that skipped it, with the same text and exit in every pair (timing job, Dec 7). A record is owed by the change as a whole, so the push, which judges the change, is its natural place.
- Measured on PostHog (master and a tree one day older, `--base-engine current`, a one-line staged change, 3 pairs per state, base 7197b52 against this change in the same minutes, load 4 to 5): after a pull 42.6 s CPU and 45.2 s wall before, 24.0 s and 26.6 s after; warm 20.2 s and 20.0 s CPU, inside the spread. Text and exit equal in all six pairs; max RSS about 1.6 GB either way.
- What it costs: a commit that removes a coupling of `public-surface` and leaves the ledger alone now passes the hook; the pre-push step and CI block it with the fix (`hoglint check --write-ledger --base <ref>`).

**`compare --head <rev>`: the pre-push step judges the pushed commit** (the driver's brief, Dec 7; D175).
- The pre-push step runs `compare --base <merge base> --head <pushed commit>` (D173). Without `--head`, `compare` judged the working tree: an unstaged import blocked a clean commit in the timing job (case d), and an unstaged fix could pass a commit that still has the violation.
- Decided: with `--head`, the head is the commit's tree. Its code is read by blob id and its policy (config, `extends` chain, ledger, exceptions, data files) is written alone into a scratch directory, as `check --index` does for the index. The merge base is taken against that commit, and the touched paths and renames are the commit's against the base. Without `--head`, `compare` is unchanged: CI checks out the head.
- Mine: the policy comes from the commit too, over the working tree's, because a pushed ledger or exception is what CI will judge; a policy read from the working tree would make the verdict depend on uncommitted files again.
- The rerun hints name `--head`. `check --write-ledger`, the fix for owed removal records, still writes the working tree's ledger: run it with the pushed commit checked out.

**Known limits of the line scope** (named, not fixed):
- `git commit --amend`: the hook compares with HEAD, which is the commit being replaced. A finding a `--no-verify` commit added survives an amend with only the count of what CI judges. CI catches it.
- Debt in a renamed file is never nudged when the commit edits its line: its rows are moved, not accepted.
- A config error the commit does not cause exits 3, so a real new finding on a staged line goes through with no mention. CI judges it.

**JSON output for CI: `check --json` and `compare --json`** (owner, Dec 4; D156).
The hook reads the exit code (D155); CI still needs every row of `compare` and of the head's check to write annotations and a summary, and PostHog's CI step parsed the text by its headings and wording.
- One JSON object on stdout instead of the text, with the same exit code; `check --index` and `check --index --lines` take it too.
- Every row, none cut: the text view's limits do not apply. `--rule`, `--write-ledger` and `--changed` are refused with it.
- A versioned contract, `"format": 1`, apart from `watched`'s format 2, described in `hoglint help json`. Keys are sorted and rows are in a fixed order, so the same run prints the same bytes.
- Built from the report objects the text renders from: a problem holds its rows, ways and data once, and compare's sections are one list that the short view, the full view and the JSON read. A test holds every top-level line of each text view to its JSON counterpart, or to a stated reason it has none.
- A config error prints an object with one problem per error. A run that could not start (exit 3 with one line on stderr) prints none.

**`--json-out <path>`: the hook's JSON for telemetry from the same run** (the driver's brief for 0.3.5, Dec 7; D162).
PostHog's hook prints Hoglint's text, and its telemetry needs the run's data without a second scan.
- `check` and `compare` take `--json-out <path>`: the text goes to stdout as before, and the object `--json` prints goes to the file. The exit code is the same, and the file is written whatever the verdict.
- The file is UTF-8 whatever the locale. A file that cannot be written or encoded costs one line on stderr; the exit code stays the check's. A telemetry problem never changes a verdict.
- `--json` with `--json-out` is a usage error; `--json-out` refuses what `--json` refuses.
- When Hoglint could not run at all, where `--json` prints nothing, the file gets an object with one `could-not-run` problem, so a file an earlier run wrote is never read as this run's.
- The line scope's `lines` object gains what telemetry counts, additive in format 1: `blocking`, `by_rule`, `staged` (ledger and exception lines added and removed), `allowing_exceptions`, `exception_notice`, and the debt the commit records itself.

## Why

**D224 (Dec 15, 2026).** The hook reader needs counts, scope, blocking rows and staged advisories. Resolving every owner and building rows outside that scope costs time even on a stored hit.

- **N7 spike** (33 consecutive main-branch commits plus 3 hub commits, 48 trees): in 32 of 33 commits every changed edge, finding and label sat in a changed file.
  A change to a file with over 2,500 importers moved no importer's edge.
  Reach, cycle and coverage results never moved.
- **N7 parts 2 and 3:** per-file reuse was exact on the 33 commits and 11 targeted mutations, after three widenings of the trace.
  At name grain the median recompute set is 6 files, against 4 really changed (worst: 361 files, against 3,686 at file grain).
- **ty, measured Nov 11 (version 0.0.80):** one leaf file 0.08 s, a hub model file 0.21 s, with no disk cache.
  It is fast in a hook because it computes only what the staged files need.
  A Hoglint finding also depends on who imports the changed file and on pack facts, so Hoglint needs importers and per-name interfaces on disk, read by key.
- **A second opinion** from another model, given facts and numbers only, chose the same model: persistent, dependency-validated reuse of per-file producer outputs.

- **The line scope** (Dec 4): Hoglint's "new" means "not in the ledger", not "new in this commit". A row on a line the commit did not touch can come from an earlier commit on the branch, or be reached through files the commit does not stage, and blocking it is a wrong block, which costs more than a miss. PostHog's hook filtered Hoglint's text by staged lines for this; that coupled two repos through Hoglint's wording. With the scope in Hoglint, the hook reads the exit code only. Sources: the blind hook-shape review and a second opinion (not published).

## The three roads turned down

**D224 (Dec 15, 2026).** Keep `--json` complete because other readers need every row. Working tree listings stay eager because files can change during the command.

| Road | Why turned down | Evidence | Who, when |
|---|---|---|---|
| **Salsa** for reuse between processes | A fresh process loads the whole database: 0.41 s for a reduced model that computes from nothing in 0.27 s; no partial or lazy load; a panic on load out of the box; no schema check across versions | N9 spike on the real 28,794 files, salsa 0.28.5 with `persistence` (`docs/research/spike-n9.md`) | Architect, D59 and D61 |
| **Prewarm by a git hook** | Helps one flow of five (stage, wait 6 s, commit: 4.6-6.8 s down to 0.8-1.2 s); nothing for `commit -a` or for staging and committing at once; unguarded it storms (up to 20 checks at once, 17-20 GB), because Hoglint's own `write-tree` fires the hook | N8 spike, measured under heavy load (`docs/research/spike-n8.md`) | Architect, D59: not pursued; at most an opt-in extra |
| **A declared fast subset mode** (link and judge only the changed files, with rules that read nothing a pack produces) | Sees 11 of the 88 findings that 33 real commits introduced (12.5 %); 76 of the 88 come from `export-shape`, `public-surface` and `facade-signature` | N7 part 4 (`docs/research/spike-n7.md`) | Architect, Nov 10: a hook that stays silent on seven of eight new findings teaches people that it passes when CI will fail |

Also turned down (the line scope, Dec 4):
- **A dedicated hook command** (a "full hook mode") that also owns PostHog's rules about committing ledger lines or exceptions alone: it puts one repo's review process into a general tool. The owner dropped those rules.
- **JSON output read by a PostHog adapter for the hook:** a second contract between two repos, and PostHog keeps the diff edge cases. CI's JSON (D156) is a different reader: it renders Hoglint's verdict and never overrides it.
- **Trust `check --index` alone:** it blocks findings on lines the commit does not touch and stale lines an earlier commit left, which are wrong blocks for the commit at hand.

Also turned down (the gaps and words, Dec 7):
- **Block a staged exception that allows a finding:** exceptions are their owners' review in CI (CODEOWNERS), as for D155; the hook says so in one line instead (D159).
- **Read HEAD's ledger on every commit** to find a dropped ledger line: only a commit that stages the ledger can drop one (D158).
- **A HEAD scan for every outside count:** the warning that the commit may have caused a row reads HEAD's findings only when a finding sits off the staged lines; an unknown needs no read, its attribution against HEAD says it (D160).
- **Exit 3 for a staged file Hoglint cannot read:** the fault is in the file the commit stages, not in Hoglint, so it blocks with exit 2 as `hoglint help hook` says (D160).

Also turned down:
- **A long-lived process or daemon** for pre-commit.
  Reason (owner, Nov 9): checks and hooks run across dozens of worktrees.
  A daemon also needs the same invalidation logic as stored answers, holds about 1 GB while idle, and does nothing for CI.
  So it is a step after stored answers, not a way around them.
- **Stay at whole-program recomputation:** 2.7-3.3 s estimated; the 0.55 s floor applies only to an unchanged input set.
- **A background job on a baseline miss:** the target is Ruff-like speed (owner, Nov 10). The push takes it up: `hook warm` stores the merge base's summary (D216) and HEAD's (D252, owner, Dec 21), so a push after a quick pre-commit reads both from the store.

## What would change the answer

- Salsa stays right for a long-lived process (an editor server or a watch mode), on the per-name queries of S5.
- A fast mode becomes measurable again after N3b, because the facade rules that fire on real commits now live in the engine.
- The second opinion's stop conditions: broad dependencies force most packs to run; validation costs approach recomputation; Python producers cannot be confined to tracked reads; the hook is not used enough.
- `drives` reruns whole in 20 of 33 commits unless its origins are read at (module, name) grain.

## Open (the owner's calls)

- What the hook does when Hoglint itself fails (an engine error, a missing wheel): block the commit, or let it through to CI.
- Memory with several checks at once, and a cold first check after a pull.
- Package-grain relation digests for whole-graph rules were not measured (the spike's package mapping was wrong).
- A surprise to look at: the engine did not read `__all__` for star imports (N7).
  The N3b review later made a star import hand out its source's public names on contract surfaces.

## Sources

`docs/history/decision-log-3.md` ("After the N7 spike", "The second opinion on the architecture", "N8 spike", "N9 spike", D59 in three parts, "The owner's calls of Nov 11", D60, D61, D69); `docs/research/incremental-plan.md`; `docs/research/spike-n7.md`, `spike-n8.md`, `spike-n9.md`; `docs/research/second-opinion-reuse.md`.
