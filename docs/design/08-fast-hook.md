# 8. The fast hook: the reuse plan, its stages, and three roads turned down

> Design record by topic, compiled Nov 11, 2026, from the decision log and the research.
> Current as of Dec 23, 2026, through D325. The quick check (D267 to D274), its six fix rounds after the replays (D275 to D281, D282 to D291, D292 to D296, D297 to D301, D302 to D312, D313 to D320) and the reviews of the pull request (D321 to D325) are the latest change.

## As it stands

- The pre-commit hook runs `hoglint check --index --lines` and reads its exit code; there is no hook command and no adapter.
- That command is the quick check (D267). It links and judges the commit's Python files against one index per repository, which every worktree shares and which is kept across days (D268), then patches the index with the files it judged.
- It serves the rules it can judge from the commit's files. The others, 20 of PostHog's 45 rules on Dec 21, wait for the push and CI; `lines.focus.deferred` names them.
- An index entry whose file changed since the index saw it is stale. The check refreshes up to 50 stale files that the commit's files read; a row that reads one past that warns and never blocks. So the quick check may miss a block, which the push catches; a block the full check would not give is a bug (D60). This is the one exception to principle 6.
- It picks one mode (D270): with the answer stores off (CI's switch), the full check; for an hour after a first run that found no room in a store, the full check (D285); with no usable index for the policy, a first run, the full check that also builds the index (about 30 s on PostHog, 56 s when it extracts every file too); else the quick check, which hands a commit it cannot decide to the full check. A quick check that raises hands its commit to the full check and backs off nothing (D275); a first run that fails for another reason, such as a busy store, backs off nothing either (D285). One first run per clone runs at a time; another worktree runs the full check meanwhile, also when both start on a machine with no index store yet (D286, D294). `lines.focus` names the mode and the reason, and after a quick check `lines.focus.patch` says whether the index took the commit's files (D284).
- Each policy keeps its own index: the key holds a digest of the expanded config without the rules' words, and the bytes of the data files it names, so worktrees on different presets do not rebuild each other's (D276, D290). Each index keeps its root in the change store while it lives (D282).
- The full checks the quick check sends link from the nearest stored root within 400 changed and 400 selected sources, record nothing, and store no summary when they linked from a root (D277, D280). Only one that linked from a root keeps pack subscriptions; one that went cold reuses pack outputs as a plain full check does (D292). `compare`'s head links cold, so the push never reads a partial result, and a `compare` with nothing stored frees each graph before it links the next (D298), keeping each freed graph's core names for retarget admission (D310). Only a first run records a root (D273), and it judges with main's code: rule images run only under the change core's test seam (D278).
- A new finding blocks only when its place is on a staged added or edited line, or in a new file.
- Also blocking: a stale ledger line the commit causes, ledger growth, and a staged ledger that drops a line for debt the staged code still has.
- Removal records and clean packages are not judged in the line scope: `compare` judges them, and PostHog runs it before a push and in CI (D173). Findings off the staged lines wait for them too after a quick check, which counts none (`lines.outside` is `null`).
- `compare --head <rev>` judges that commit's tree, code and policy, as `--index` judges the index's tree; files not in the commit do not change the verdict (D175).
- A staged exception that allows a finding does not block; the hook prints a notice, and the exception's owners review it in CI.
- A full check counts everything else in one line for CI; a quick check says instead that it checked only the staged files and that pre-push and CI run the full check. Accepted debt on a changed line is listed but never blocks.
- Exit 0 and 3 let the commit through, 1 and 2 stop it; a config error the commit does not cause or an extractor fault exits 3.
- `--json` prints one versioned object with every row; `--json-out` writes the same object to a file next to the text.
- A full check reuses HEAD's stored summary and the pack memo. On a store miss (the first commit after a pull), it runs HEAD's tree only when what the commit owns needs it (D167). A quick check reads HEAD's counts from the index, and only while the index has them: a line or an unknown whose HEAD side the index does not know goes to the full check (D274, D317, D319).
- `hook warm` stores the merge base's summary and then HEAD's in the background, so a push after a quick commit scans neither (D216, D252).
- On replays of four days of PostHog commits with the index kept, the hook took 3.67 s on the mean and 4.19 s at p90, first runs included, against 11.6 s and 14.5 s for the full hook (a Linux box, Dec 20). After the fix rounds, a replay of Dec 14 and 15 took 4.31 s on the mean and 4.09 s at p90 on Dec 14, a day with five first runs, and 2.81 s and 3.39 s on Dec 15, with every verdict equal to the full hook (a Linux box, Dec 23). Four of Dec 14's first runs had no index, and one repaired an older one (D317). The pack symbol test sent none of those commits to a first run; before D297 it sent five, 17.9 to 36.7 s each, which are quick checks of 1.70 to 3.70 s now (D297). The replays before Dec 22 also compiled Hoglint on every check, about 0.3 s that an installed hook does not pay, because its environment keeps Hoglint's bytecode (D279). Not measured on a developer's machine.

## Decided

**D224 (Dec 15, 2026).** Project the line report for `check --index --lines --json-out`, including exit 3. Defer immutable plugin listings and ownership providers until first use.

**The quick check** (owner, Dec 19 to 21; D267 to D274).
- The owner, Dec 19: "'the agent learns about those findings only at push' this is totally fine, if we speed up things in turn", and of the stored result: "a general result usable per repo, not just from previous commit. even with the danger it's outdated or imprecise" (D267).
- The index (`hoglint/focused/index.py`, `focused/v2.sqlite`): the source blob map of the last snapshot it saw (the rolled tree), each file's judged rows, ledger counts and obligations, the pack symbol facts with the reads and digests of what the pack read for them (D297) and the fact keys each pack wrote (D304), and the stored relations, paired by digest with its root in the change store. Its key is the repository, the engine, the framework, the analysis settings, the Python and the policy, never the commit. The policy is a digest of the expanded config without each rule's message-only keys (`TEXT_KEYS`: `doc`, `why`, `ways`, `example`), with the bytes of the data files it names but the ledger and the exceptions file, so each policy keeps its own index, rewording a rule keeps it, and a changed `classify` file starts a new one (D276, D290). The index's root in the change store has no count bound: it goes with its index, at the sidecar's 30-day prune, or under byte pressure (D282). The prune deletes only roots written before its cutoff, so a fresh root that another clone's first run just wrote for the key stays (D293). A first run that replaces the root queues the old root's pages for reclaim (D283).
- A quick check (`hoglint/focused/check.py`): link the commit's files against the index's root; refresh the stale files they read, at most 50 in up to 3 rounds; relist a module the commit imports that the index lacks; judge only the edges whose source is a commit file, through `Engine` with a scope (D272); count each ledger line from the fresh rows plus the index's per-file counts; patch the index and its root with the files it judged; print the line report, whose `lines.focus.patch` says what became of the index (D284). The engine builds its own graph index, not the runner's cached one, and a hand-off or a payer refresh's second pass collects the judged link before it links again, because a native run keeps the cyclic collector off (D287) and the judged rule context sits in reference cycles with its graph. Memos hold their methods weakly, so they form no cycle of their own (D296).
- Hand-offs to the full check:
  - a staged policy file whose index exists (a commit that stages a new policy gets a first run under it, D276). The exceptions file is one (D322): its problems block, and only the whole tree tells whether an exception is stale;
  - a renamed file beside a row that blocks;
  - an over-recorded ledger line or a stale payer the check cannot settle, and a block that a line of a rule that reads pack-only edges could pay for (D319);
  - a call that loads what a setting names, when the index holds the file's staged blob, as on a retry (D313);
  - a stale ledger line whose HEAD count the index does not know (D274). A line of a commit file that the index counts less often than the ledger records is one of them (D319);
  - a stale ledger line in a file outside the commit, while the index does not hold each commit file as HEAD has it and no file is stale (D317);
  - a stale, dropped or lowered ledger line of a rule that reads edges only a pack makes (D318, D319), or one that a pack's edge of a core kind counted when a first run judged its file. Packs make some edges of kinds that core makes too, such as `import a.b` followed by `a.b.Model`; the index marks the lines they count, per file, so the other stale lines of those rules stay with the quick check (D322);
  - a finding or an unknown that blocks, and a stale, dropped or lowered ledger line, of a rule that reads an attribute a pack sets on core's edges, such as `app_setup` (`lines.focus.pack_attr_gaps` names these rules). The quick link reads the attribute as absent, so the full check may not have the row. A pass stays quick (D325);
  - an unknown on a staged line of a file whose HEAD blob the index never judged (D319);
  - a config error that the code gives, such as a class that matches two kinds. Only a run of HEAD's tree tells whether the commit caused it (D166, D322);
  - an index that another check patched while this one read it. All reads of the index share one snapshot, and the link takes only the root that this snapshot names: another tree's rows would else stand for files this check holds unchanged (D321).
- First runs:
  - no usable index (none for the policy, no root, a torn patch), or one older than 7 days. A patch of another check that is half done is no torn one: the check waits for it (D321);
  - a change store that SQLite calls malformed, or a section of it whose digest does not hold. This first run writes the store anew: a section it holds already would keep its damaged bytes, and each later check would meet them again. A malformed index store is deleted instead, at the read or the write that meets it (D322). So is one whose stored value does not decode, or whose plain row does not match its checksum: every read of the index decodes and checks in one place (D325);
  - the refresh cap;
  - a call that loads what a setting names, in a staged or refreshed file whose staged blob the index lacks (D313);
  - a commit whose changed files change what a pack reads for its symbol facts, or a setting that names what other files load or relate to (D271, D297, D302, D314);
  - a stale ledger line outside the commit as above, while a file is stale (D317);
  - while a check reads a fact that no pack's digest covers, every commit after a changed file (D304, D316).
- A patch writes the results of each file the check judged. For a refreshed file outside the commit it keeps the higher of the old and the new count of each line of a rule that reads pack-only edges or attributes, because the quick link holds neither. A line with no source module, such as a package pair, is not kept (D319).
- The pack symbol test (D297, D302 to D308, D314 to D316). A pack that writes symbol facts declares three hooks: the data its digests read, taken once per first run; per file, what resolving the file's class bases reads in other modules, from the resolver's own trace with failed lookups, star lists, lazy maps, stubs and modules the link cannot find (D305, D308); and per file, a digest of each part of what the facts read in it. It also declares the fact keys its digests cover. The first run stores what the hooks give and which fact keys each pack wrote. The quick check computes the digests of the changed files on its own link, and the first part that differs sends the commit to a first run and names the part; a patch takes its files' reads again, so the stored reads stay true. Core names no framework (D309). The Django pack's parts: the classes that are models or app configs or sit in their MROs, with `name`, `label` and `default` only along app config MROs (D307); the bindings that other files' class bases and the `INSTALLED_APPS` entries look up, with only the lazy rows they name (D306); the settings events that build `INSTALLED_APPS`, the bindings and literal of each setting a loader call reads, with what its value resolves to (D302), and the string of each setting that names a model for a relation or a migration (D314); and whether the module exists. The test runs when the config declares two or more kinds, because a fact that gives one symbol two of them is a config error, or when a served rule reads a fact: an entity's `kind`, its `decl` or a field declared on symbols, in a selector, an identity column or the growth key, at any end but `edge` (D303, D315). When a pack that wrote facts declares no hooks, or the check reads a key that its pack's digest does not cover (the Django pack's `databases`), every commit after a changed file goes to a first run, with a reason that names the pack, before any link (D304, D316). Deferring the rules that read a pack fact kind to the push stays the owner's option (D271).
- Deferred: a rule whose kinds are all pack kinds, a rule that selects by a pack attribute, and a rule that needs a whole-graph walk the index does not store. The pack vocabulary comes from the config and the packs (D271).
- One first run per clone at a time, whatever its policy: another worktree of the clone runs the full check meanwhile and builds its own index at a later commit (D286). The sidecar, the change store and the pack memo store set themselves up through one helper that tries again while SQLite reports the store locked, so two checks on a machine with no store yet both reach that lock, and both keep the pack memo (D294, D299). A first run that found no room in a store (`CAPACITY_ERRORS`) backs its key off to the full check for an hour; any other failed first run costs only its commit the index, and the next commit tries again (D285). A quick check that raises costs its own commit a full check and nothing more (D275); an index that cannot be read costs a full check, never the check (D270).
- The full checks the quick check sends link from a root within 400 changed and 400 selected sources (D280) and take no rule images, so they judge every rule the one way a full check does (D273). One that linked from a root stores no summary, so later full checks and the push read only cold results (D277). A root past the reach is dropped before any stored blob is read (D289), and a selection that propagation lifts past the bound links cold after the failed round is freed (D288). One that linked from a root keeps pack subscriptions, which skip the pack steps no changed input reaches (D291); one that went cold reuses pack outputs through item frames, as a plain full check does (D292).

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
- A versioned contract, `"format": 1` (4 for the line report since the quick check, D323, whose counts off the staged lines are `null`), apart from `watched`'s format 2, described in `hoglint help json`. Keys are sorted and rows are in a fixed order, so the same run prints the same bytes.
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

- **The quick check** (D267): on replays of three days of PostHog commits, every check that blocked did so on a staged line of a changed file, from a rule that judges one edge, and the full hook spent 11.6 s on the mean to find them. The prototype took 3.17 s on the mean on the same kind of replay, with 0 slips and 0 wrong blocks of the rules it serves. A first run costs the full check plus the recording and the index build, about 30 s on PostHog: once per repository, settings and policy, then after 7 days.
- **Recording only in a first run** (D273): when every full staged check recorded a root, full checks were 61% to 70% slower and peaked 0.9 to 1.3 GB higher.
- **No backoff after a crash** (D275): on the replay of Dec 15, one commit whose quick check raised sent the 48 checks after it to the full check, 11.4 s on the mean against 2.38 s for the quick checks before it.
- **The policy in the index key** (D276): one shared index flip-flopped between worktrees on different presets, five first runs in two days of replays at 17 to 36 s each.
- **Frames from subscription builds** (D279): pack subscriptions on every staged build cost a plain `check --index` about 1.4 s when it runs two analyses.
- **A bound on the selection** (D280): a hand-off from the root was 30% slower than cold at 2,280 selected files and 9% faster at 97; real edits cross near 465 selected files (estimate). Each link round links the whole selection, so the bound counts it, not only the changed sources. At real size the hand-offs under the bound saved 1.9 to 4.4 s over cold, and each one over it went cold at the first check that saw it.
- **Index roots without a count bound, and the replaced root's pages queued** (D282, D283): a first run that replaced an index's root left its pages as orphans. A later root that held one failed its insert, so patches failed and checks paid the bootstrap again, and a first run rebuilt the store, which dropped four other indexes' roots. With the fix, a replay of Dec 15 took 37 s less over 62 checks. Nine policies committing in turn in one clone paid four "no root" first runs in a second round under the count bound, and none without it.
- **The patch outcome in the JSON** (D284): the failed patches behind D283 showed only as slow checks.
- **A backoff for capacity only, one first run per clone** (D285, D286): a busy store is free at the next commit, and two first runs at once peak at about 9 GB (estimate). Two worktrees started together: one built, the other ran the full check, and no failure was recorded.
- **Subscriptions for a capture that publishes or that linked from a root** (D291, D292): with the gate at a capture that publishes, hand-offs from the root were 3.16 s slower on the mean of 9 pairs and held 0.9 to 1.1 GB more, because the Django pack's models step then asks the link for every subclass. A hand-off the bound sent cold was 1.3 to 2.8 s slower than cold with subscriptions, and 0.03 to 0.23 s without them.
- **A store setup that tries again while locked** (D294, D299): two processes that set up a new sidecar at once lost one to "database is locked" in 40 of 40 pairs, and 0 of 40 with the retry. On PostHog, two first runs started together on a machine with no stores then gave one build and one full check, with no error. A new pack memo store had the same race, 20 of 20 pairs on a probe.
- **A digest of what the pack reads for its symbol facts** (D297): the test before it sent every settings edit and many model-file edits to a first run, and on the replays all five such first runs (17.9 to 36.7 s) came from edits that moved no fact, while seven kinds of edit that do move one went unseen. With the digest those five are quick checks of 1.70 to 3.70 s with the full hook's verdict. The edits that move a fact still go to a first run: two planted mutations whose classes move one, a model added through an aliased import in a file with no class, and a new `INSTALLED_APPS` entry. The hooks add 0.54 s to a first run (measured, 3 same-minute pairs).
- **The settings that loader calls read, in the digest** (D302): the settings rule that D297 removed also covered a loader call's edge to the value of its setting, so a settings-only commit that moved one off a ledgered target passed the quick check. Now it is a first run with the full check's verdict; a planted one on PostHog took 18.6 s. D302 to D308 together cost a first run 0.01 s (3 same-minute pairs), under a stop rule of 0.3 s fixed before the runs.
- **Digests only where the facts read** (D306, D307): a whole lazy map and the app config attributes of every model sent edits that moved no fact to a first run, up to 8 commits in two months of PostHog's master (an upper bound). A row and a `name` field added on PostHog are quick checks of 4.6 and 4.5 s now.
- **Every setting the pack reads by name, in the digest** (D313, D314): a settings-only commit that moved `AUTH_USER_MODEL`, a proxied setting or a migration's setting off a ledgered target passed the quick check, and so did one that moved the setting of a loader call added after the first run. Both are first runs with the full check's verdict now. On PostHog, D314 adds no first run in two months of master (by reading), and D313 adds about 0.07 s to the mean commit (estimate).
- **A retry gives the first verdict** (D317, D319): a pass after a block tells the developer that the block was wrong. The retry of a commit that a first run blocked is a full check of about 3.5 s that reads the first run's stored summary. A deferred rule's line is the exception: only a first run or a full check judges it, so the retry can pass, and the push blocks it.
- **The full check for a line only a pack edge may count** (D318): a comment in a file with such a ledger line blocked, which the full check does not do. On PostHog 12 lines and about 0.6% of the commits have that shape. A wrong block is worse than the 11.7 s of the full check.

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
| **A declared fast subset mode** (link and judge only the changed files, with rules that read nothing a pack produces) | Sees 11 of the 88 findings that 33 real commits introduced (12.5 %); 76 of the 88 come from `export-shape`, `public-surface` and `facade-signature` | N7 part 4 (`docs/research/spike-n7.md`) | Architect, Nov 10: a hook that stays silent on seven of eight new findings teaches people that it passes when CI will fail. The quick check (D267) differs: it judges the changed files against the index, which serves the export and offer rules |

Also turned down (the line scope, Dec 4):
- **A dedicated hook command** (a "full hook mode") that also owns PostHog's rules about committing ledger lines or exceptions alone: it puts one repo's review process into a general tool. The owner dropped those rules.
- **JSON output read by a PostHog adapter for the hook:** a second contract between two repos, and PostHog keeps the diff edge cases. CI's JSON (D156) is a different reader: it renders Hoglint's verdict and never overrides it.
- **Trust `check --index` alone:** it blocks findings on lines the commit does not touch and stale lines an earlier commit left, which are wrong blocks for the commit at hand.

Also turned down (the gaps and words, Dec 7):
- **Block a staged exception that allows a finding:** exceptions are their owners' review in CI (CODEOWNERS), as for D155; the hook says so in one line instead (D159).
- **Read HEAD's ledger on every commit** to find a dropped ledger line: only a commit that stages the ledger can drop one (D158).
- **A HEAD scan for every outside count:** the warning that the commit may have caused a row reads HEAD's findings only when a finding sits off the staged lines; an unknown needs no read, its attribution against HEAD says it (D160).
- **Exit 3 for a staged file Hoglint cannot read:** the fault is in the file the commit stages, not in Hoglint, so it blocks with exit 2 as `hoglint help hook` says (D160).

Also turned down (the quick check, Dec 19 to 21):
- **No `compare` at the push** for a branch whose commits the hook judged: the push judges removal records, clean packages, findings off the staged lines and the rules the quick check defers (D173, D267).
- **A plain hand-off for stale stored rows** (a changed rule, a moved pack symbol fact): it gives the right verdict, but the rows stay old and later commits keep paying full checks; a first run builds the index again instead (D270, D271).
- **Patch the pack symbol facts in place:** mixins, inherited `Meta`, proxies and settings make a patch without the pack's outputs a guess (D271). A patch takes only the reads and digests behind them again (D297).
- **Replay only the settings that build `INSTALLED_APPS`:** it keeps 3 of the 5 symbol-test first runs quick, at the old test's exactness, which was not exact (D297).
- **Recompute the pack symbol facts on the quick link:** it needs the same stored reads to know which files to read, and it puts a pack run on every quick check's path (D297).
- **A second core rule for settings modules, to cover loader calls:** core would name settings again (principle 4), and the pack's digest already compares settings modules per file (D302).
- **Refuse a config, or name the limit in a docstring, when a served rule reads a fact that no digest covers:** a refusal breaks a config the full check serves, and a docstring leaves a slip; every commit that changes a file goes to a first run instead (D304).
- **A cache of a stored reader's answers, or the cycle rule's rows handed to the relations step:** the cache changes the read counters the output reports, and the rows would stay alive through a first run's peak, or core rules would call quick-check code (D312).
- **Add the settings that name a model to the closure of `INSTALLED_APPS`:** the pack reads only their own string there, and the closure sends an edit that reads such a setting from the environment, which moves nothing, to a first run (D314).
- **Store which ledger lines a first run found stale, to block its retry:** the list misses a commit that passed because it dropped the ledger line and then took that part back; the check compares the index with HEAD instead (D317).
- **Defer the rules that read pack-only edges to the push, to end their wrong block:** their findings on core edges would then wait for the push too; only a stale or dropped line goes to the full check (D318).
- **Keep every pack-made line of a refreshed file, a package pair's too:** other files count a pair, so a count that is too high hides that a commit removed the pair's last finding (D319).
- **Take the symbol reads from the class chains the link resolved, or at module grain:** the chains leave out failed lookups, star lists and lazy maps, so a name that an earlier star import comes to bind moves a fact unseen; at module grain a helper added above a test base class sends its commit to a first run (D297).
- **Collect on a hand-off only after the engine ran:** the collection measured +0.02 s on a hand-off before the judgment, the only case such a flag skips, and the flag adds a state to the hand-off (D296).
- **A margin that sends a selection near the bound cold before its first round:** it would spare the late `NoRoot`'s wasted round (+1.09 to +1.20 s, measured), which happens only when round 1 lands within about 2% under the bound, and any margin moves the bound's measured crossover (D288).
- **Policy digests per rule and per section beside one shared index** (D268, D270): worktrees on different presets rebuilt it at every switch; the key holds the policy now (D276).
- **An hour's backoff after a quick check that raised:** about 9 s on every check of that hour (estimate), where the crashing commit alone pays about 2 s more (D275).
- **A head linked from a root at the push:** a partial result stored for a head is read by every later push of it, and partial equals cold is proven on small selections only (D277).
- **Rule images on every first run:** cache state chose between two codes that compute the same rows (D278).
- **Pack subscriptions on every staged build, or the narrowing alone:** the first cost plain checks about 1.4 s, the second emptied the frames memo after a first run (D279).
- **A bound on the changed sources only:** the link's cost follows the selection, which a fan-out or a second round grows (D280).
- **A larger count bound for index roots:** an LRU of any size fails the same way at its size, and the sidecar's 30-day prune already bounds the live indexes (D282).
- **A rebuild that keeps the roots it did not find damaged, or a page writer that adopts an orphan page:** both rebuilds on the replays came from orphan pages that one path left, and that path now queues them; the rebuild stays the store's answer to real damage (D283).
- **The patch outcome in replay tooling only:** a silent patch is invisible to telemetry too, and the key costs one string (D284).
- **An hour's backoff after any failed first run:** a busy store is free again at the next commit; only a store with no room fails the same way on every try (D285).
- **A build lock per index key:** two first runs at once peak at about 9 GB (estimate) and race for the change store's write lock (D286).
- **Drop the runner's index cache alone to free the quick link:** the judged graph sits in reference cycles while the collector is off, so only a collection frees it (D287).
- **Drop the quick check's collections once memos hold their methods weakly:** the judged link stays alive through the rule context's own cycles, and the tests that find the first link gone at the next link failed without either collection (D296).
- **Create a new store under the clone's build lock:** the race sits in SQLite's switch to WAL, and a lock would add an order between two locks; the setup tries again until the store's busy timeout instead (D294).
- **An idle prune that deletes an idle key's roots by identity alone:** another clone's first run may have written a fresh root under that identity a moment before (D293).
- **A name-only count of the changed sources before the blob reads:** it over-counts a change of mode alone and files outside the inventory, which could send a root inside the reach cold (D289).
- **Pack subscriptions only for a capture that publishes:** hand-offs from the root were 3.16 s slower on the mean without them (D291).
- **Pack subscriptions for every build with a capture:** a hand-off the bound sent cold paid 1.3 to 2.8 s over cold for them (D292).
- **Delete the change core's parts the quick check does not call:** the owner kept them, and the quick check moves onto them where they do the same job (D269).
- **Record a root on every full staged check:** full checks 61% to 70% slower (D273).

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

## Open

The owner's calls:

- What the hook does when Hoglint itself fails (an engine error, a missing wheel): block the commit, or let it through to CI.
- Memory with several checks at once, and a cold first check after a pull.
- Package-grain relation digests for whole-graph rules were not measured (the spike's package mapping was wrong).
- A surprise to look at: the engine did not read `__all__` for star imports (N7).
  The N3b review later made a star import hand out its source's public names on contract surfaces.
- The quick check and the change store have run on Linux only: a macOS CI job, or one run by hand on a Mac before the release.

Verdict gaps left after the seventh fix round and the reviews (D313 to D325), each with its cost. Reviews (not published) or the builders found them. Every wrong pass here is one that the push's `compare` blocks:

- **An export that another worktree wrote into the index** (D321). A new import past that export is `facade-bypass` in the quick check, where the full check says `core-internals`: the export's file is stale here, but the row does not name it, so nothing refreshes it (seen on the model repository). Cost: the message names another rule; both checks exit 1. Way out: refresh the facade a bypass row judges against.
- **A HEAD with a config error that the commit does not touch** (D322). The full check exits 3 and does not judge the commit. The quick check judges it, and can block it (by reading). Cost: a block that is right for the commit, on a branch CI refuses anyway.
- **A damaged key cell of a plain index row** (D325). Each row carries a checksum, but a row whose key cell changed is not found, so nothing checks it: its count or offer reads as none (by reading). Cost: not seen. Way out: a checksum over all rows of a query's answer, which each patch would have to write again.
- **A ledger line that a pack's edge of a core kind counts, after a refresh** (D318, D322). The patch of a refreshed file keeps such a line's mark and not its count, so a later commit that drops the line from the ledger alone passes (by reading, no probe). Cost: a wrong pass; how often is not counted. A commit to the file itself goes to the full check, because the index then counts the line below the ledger.
- **A `facade-signature` line that another file makes stale** (D317). A facade hands out a function that another module defines, and the ledger line sits at the facade. A commit that types the function in its own module and does not shrink the ledger passes the first quick check: the facade is not in the commit and no hand-out changed (by reading, not run; older than the round). Cost: a wrong pass when the developer forgets the ledger. The shape occurs about once in five days on PostHog's master: 4 commits from Dec 3 to Dec 22 dropped such lines, each with its ledger shrunk. After such a pass the branch's ledger is stale at HEAD (below). Way out: a third stored relation, from a function to the facades whose rows read it, which is new state in the index.
- **A package cycle that another file breaks** (D271, D317). A renamed name no longer resolves in a file the commit does not stage, the package pair loses its edge there, and the cycle's line goes stale. The quick check counts only the commit files' edges, so the first try passes (seen on the model repository). Cost: a wrong pass; the rule is deferred.
- **Pack edges that move from another file** (D271). A migration's edge to an app's first migration moves when another file adds or replaces that migration, and an inherited relation moves when the abstract model's file changes. Both sit in files the commit does not change (by reading, no probe). A new pack edge in a staged file passes too, because the quick check makes none. Cost: a wrong pass; how often is not counted.
- **A package-pair line of a rule that reads pack-only edges, after a refresh** (D319). The patch does not keep such a line. Cost: an extra full check or first run on a retry, and a wrong pass for a commit that then removes the pack edge, or that drops the line in the ledger alone. None on PostHog today; it had one such line for a week in November.
- **What the index cannot see arrive** (D267, D313, D314, D317). Cost: a wrong pass, rare (estimate); neither case is counted:
  - a loader call that a pull or a merge brings, in a file no later commit reads, and a new migration that names a setting no other one names, keep their setting out of the stored names until the next first run. A first run in another worktree replaces the stored names with that tree's;
  - a pull that changes the file of a stale line between a blocked first run and its retry, and a dropped change whose file another check brings back to HEAD's blob, can each let a later commit pass.
- **A settings flow across settings modules moves the `setting` attribute in modules the commit does not change** (D297). A list that one settings module hands another (`[*BASE]`, `A + B`, `B = A`) sets `setting` on the other module's `dotted-path` edges. The old settings rule covered it. `pack_attr_gaps` names the rules that read such an attribute; for `setting` the gap covers unchanged settings modules too. Cost: none on PostHog, where only deferred rules read `edge.setting`; a config with a served rule that reads it can pass such an edit. A row of the rule that would block goes to the full check (D325). A digest of each settings module's flow would cost most of what the old rule cost, for a case no preset serves.
- **Two reads the symbol test does not count** (D315): a pack fact on an app's entry symbol that turns a kind from unknown to none, and `[[assign]]` or `[exports]` tables that pick symbols by a base or a decorator, which matter only for a pack that writes those facts. And the settings part works only while the test runs, so a config with fewer than two kinds and no rule that reads a fact still misses a settings-only move. Cost: none on PostHog's preset.

Speed costs left after the seventh fix round, each measured on PostHog (one Linux box) unless it says otherwise:

- **A loader file costs a first run** (D313). A commit that edits one of the 12 files with a loader call is a first run of 21 to 22 s, where it was a full check of 12 s (142 of about 16,800 commits in two months). A commit that only reads such a file after a pull changed it was quick and is a first run too: at most 137 more commits, about +16 s each, so up to +0.13 s on the mean commit (estimate). The replays show no such first run, so nothing is built. Way out: rebuild only when a call names a setting that the index does not hold.
- **A ledger that is stale at HEAD** (D317, D319). On a branch that carries one, each retry is a full check of 8.1 to 8.7 s against 1.65 s, and so is the first try of a commit to the file of the stale line. The index cannot tell this ledger from a line the commit caused. Verdicts are right. `hoglint ledger shrink` ends it, and CI blocks such a ledger, so master should not carry one.
- **A hand-off that linked from a root keeps no summary** (D277), so each retry judges the tree again: 9.6 s beside a pack-made line (D318), 8.1 s beside an unknown in a file that a pull changed, whose first try takes 20.9 s because it links HEAD too (D319).
- **A pull that records a ledger line anew for a file that did not change** (D317) makes one later commit a first run, 28.5 s in place of 2.3 s, once per index. It happened once in the two replayed days, and it added about 0.3 s to that day's mean.

Not fixed in the earlier rounds, each with its cost:

- **A staged check links a core for retarget admission** (D266, D278). Product summaries carry no declaration names, which come only with rule images under the test seam, so a staged check whose grown lines need retarget admission links a core for a side its own graph does not hold (read from the code). Cost: one core link when it happens (estimate: 5 to 9 s on PostHog); not measured.
- **Older indexes, more refreshes** (D297). With fewer first runs each key's index is older, so a quick check refreshes more stale files and judges a wider focus. Cost: on the replays of Dec 15, one quick check rose by 1.27 s to 3.71 s, and the day's p90 rests on such checks (3.42 s, 3.24 s after D302 to D312, and 3.39 s after D313 to D320 on a machine about 4% slower; measured). Past 50 stale files to refresh, a check turns into a first run: not reached in two days (6 at most), and the count grows with the days a key goes without a first run (estimate).
- **A repair after store damage links beside the first graph** (D287). `Capture.evaluate` runs the check again after store damage, and the first graph stays alive through the rule context's cycles during the second link. Cost: about one more graph at peak (estimate: 1.6 GB on PostHog), only after store damage.
- **`check --index --lines` with the stores off was 0.11 s over main** on 4 trees of Dec 15 (measured, D279; the 0.31 s more that earlier pairs measured was the replays' compile). It is this branch's native link and rules, less a shorter Python pack path: about 1% of a full check. The native part is not split. The fifth round did not move it; the sixth took 0.08 s off a full check (4 same-minute pairs against the tree before, CPU too), not measured against main since.
- **Peak memory rests on the allocator** (D298, D312). `compare`'s lower peaks and the shared thread pool's trade (a first run 0.53 GB lower, a process that links once about 60 MB higher) come from how glibc keeps freed pages and per-thread arenas, measured on one Linux box. Cost: on another glibc or on macOS the levels may land elsewhere, either way (estimate); `compare` with four links had 1.1 GB left under the 1.5 GB rule there.
- **Byte pressure from many policies** (D282). Nine policies on one tree held 0.38 GB of the change store. Many policies on different trees were not measured against the 2 GB budget; past it, the oldest index root goes, and its index pays one "no root" first run.
- **A publish reads the page list of every stored root** (D256, D320). Cost: a little per root, so it grows with the roots in a developer's cache; seen in the test suite, not measured at PostHog's size.
- **Follow-ups kept from the fix rounds:** linking only what propagation added (D280), the code that runs only under the test seam (D278), and a reader that links from the index's own root (D273).

## Sources

`docs/history/decision-log-3.md` ("After the N7 spike", "The second opinion on the architecture", "N8 spike", "N9 spike", D59 in three parts, "The owner's calls of Nov 11", D60, D61, D69, D253 to D325); `docs/research/focused-design.md` (the quick check's prototype design, Dec 19); `docs/research/incremental-plan.md`; `docs/research/spike-n7.md`, `spike-n8.md`, `spike-n9.md`; `docs/research/second-opinion-reuse.md`.

## Change prediction (D255, D256)

**Decided.** A quick check's first run records verified answers, and the quick checks' patches publish new roots; the full checks the quick check sends read them and store no summary when they did (D273, D277). `compare`'s head links cold. Turning off answer caches disables all of it. The recorder compares staged interfaces with a compatible ancestor, then follows reverse reads of changed names and values. Tests compare that prediction with the producers whose answers changed across two full runs.

A SQLite database in `changes/` retains up to eight roots per worktree, and the root of every index of a clone while the index lives (D282). A root that leaves queues its pages for reclaim, whatever removes it (D283). A directory maps hashes of section keys to verified bodies. Read one pinned snapshot. Use a full check on missing evidence or a failed repair. A failed publication can cost reuse on a later check. The main file is limited to 2 GB, including free pages (D268). Transactions and checkpoints can need additional temporary space. Blocked commits retain the ancestor they used. After 30 idle days the daily prune can remove the database and sidecars together under an exclusive lock.

**Why.** Following imports misses failed lookups, writes across module boundaries and changes to which binding wins. Independent pages let two checkouts share unchanged answers.

**Considered and rejected.** Scanning every saved answer makes a leaf edit pay for unrelated sources. Deleting all expired objects during publication can charge a small edit for an earlier large change.

## Reading selected answers (D257, D258)

**Decided.** Seed the last questions of each selected writer. Resolve prior contributions by spelling and read kind. Recompute the selected set against one snapshot until its writes reach no new readers. Fall back on missing evidence, unexpected layout, a retry limit or a changed parent. Close the native candidate reader before publishing. The model tests compare selected answers with a fresh link before packs run.

**Why.** A stored source can affect a new reader even when its own output is unchanged. Record the candidates in producer order and retain the facts needed to check the original address. Compare producer effects as well as today's findings. A missing write might only matter after the next edit.

**Considered and rejected.** Restoring every writer's rows to rebuild the graph would charge a small edit for all sources. Keeping only previously accepted edges would miss a newly eligible destination.

## Pack dependencies (D259, D260)

**Decided.** An item records the paths, membership and query answers it reads. A changed input reaches its items through reverse postings. Discovery also tracks negative lookups so adding a source or a stub can replace an earlier owner. Steps publish the input identity with the ordered outputs and their subscriptions. If a necessary page is absent, repeat the work. On a hit, retain all competing claims in their original order. An item without a storable result runs on every check. If two items disagree about an input, rerun the step before applying its claims. Subscriptions serve only a build whose capture publishes (a first run, the quick check) or linked from a stored root, and such a step stores item frames too, so the builds after it reuse through frames as on main (D279, D292). A hand-off the bound sent cold builds as a plain full check, because on a cold link the subscription steps cost more than frames (D292). A gate at a capture that publishes alone was measured and turned down: a hand-off from the root then runs the Django pack's models step, which asks the link for every subclass (D291).

The ordinary step memo belongs to the engine and policy that built it. When recording staged changes, the shell also supplies checked pages for use sites. It pins a directory for the duration of a check and publishes its replacement only after producing a complete candidate. The model tests compare ordered frames and reported bytes with a fresh run.

**Why.** An item can start matching when a file appears. A losing claim can become the winner after a deletion.

**Considered and rejected.** Keeping only the winner loses that replacement. Rechecking every item on a full comparison just to populate the reverse index adds work that the comparison never uses.

## Judgment from changed inputs (D261, D262)

**Decided.** Reuse verified judgments on the frozen graph. Only a run under the change core's test seam (`NativeAnalysis.PARTIAL`) reuses them; first runs and runs that read a root judge every rule with main's code (D273, D278). In tests, compare them with a fresh pass. Track failed lookups as well as successful ones. Check the parent, address and digest of each saved witness before reuse. Recompute when evidence is missing.

**Why.** A new offer can change a violation in an untouched importer. Two files can also contribute the same cycle arc. Keep the contributors in pass order so that deleting the first promotes the next witness. Coverage and levels need the same ordering.

**Considered and rejected.** Tracking only positive findings misses newly accepted candidates. Caching export routes independently can change the first trail to a shared type, so the walk keeps a shared visited set.

## Serving the full checks (D263 to D265, D273, D277, D280, D288, D289, D292)

**Decided.** A quick check's first run links cold and records a root. The full checks the quick check sends (a hand-off, a quick check that raised, a key in backoff after a first run found no room, a check while another worktree of the clone builds the index, an index that cannot be read) start from the nearest verified root within 400 changed and 400 selected sources, publish nothing, and store no summary when they linked from a root, which is also the only case that keeps pack subscriptions (D292); without one they compute the full result. The changed sources are counted from the two trees' blobs before any stored read, so most far roots are dropped with no page read (D289). Past the bound, after `follow` or after a round's propagation, the run links cold, once the failed round's link is freed (D288). `compare`'s head links cold. `HOGLINT_NO_ANSWER_CACHE=1` disables the change store along with other answer caches. Plain `check --index`, working tree checks, ledger rewrites, configured graph outputs and `scan` keep their full evaluation or exact summary lookup, and record nothing.

**Why.** The first eligible check builds a full link. Later checks can recompute only the writers and readers affected by the staged edit. If the parent, selected facts or a requested candidate cannot be checked, discard the attempt and use the full engine. Release readers before publication. The store prunes old roots before admitting new pages. It can decline a publication if space is tight. The next check can always start from full inputs.

**Considered and rejected.** Storing only visible rows would leave a later comparison incomplete. A staged summary includes every finding, omission, removal and group contribution needed for comparison. An optional index maps line evidence to row positions; only runs under the test seam write it (D278). Read complete findings if the index is missing. A deferred HEAD check has its own input tree, ledger and reader and cannot promote its pages into the live directory. Owner resolution uses the current provider files. The full JSON report keeps format 1; the compact line report moved to format 3 with the quick check (D272).

## Retarget evidence (D266, D310)

**Decided.** Keep the core declaration names from before pack additions with the staged summary. Verify the snapshot and Python builtins, then resolve each side of a possible retarget independently. Link that side again if its evidence is unavailable or damaged. A `compare` that frees its graphs keeps each one's core names and modules by core key, and retarget admission reads them before it links a core (D310).

**Why.** The line report may need to decide whether an importer followed a renamed target even when it already has every finding for HEAD.

**Considered and rejected.** Using the live declaration set for both trees can hide the rename. Always linking both trees repeats work for a question the summaries can answer.
