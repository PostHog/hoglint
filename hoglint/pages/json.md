# hoglint JSON output

`hoglint check --json` and `hoglint compare --json` print one JSON object on stdout instead of the text report; `hoglint query --json` prints its groups as one. `hoglint hook warm` and `hoglint hook pre-push` write an outcome object with `--json-out` (see the end).
CI and other programs read it; a person reads the text.

- The object holds every row. The limits of the text view do not apply: nothing is cut, and `--all` changes nothing.
- The exit code is the same as without `--json`.
- `check --json` works with `--index` and with `--index --lines`. It takes none of `--rule`, `--write-ledger` and `--changed`.
- Keys are sorted, and lists are in a fixed order, so the same run prints the same bytes.
- A run that judges nothing prints an object too, with empty lists: a config error (one problem of kind `config` per error) and, for `check --index`, an index with merge conflicts (one problem of kind `merge-conflicts`, exit 2). stderr still says what went wrong.
- When hoglint could not run at all (exit 3 with one line on stderr), there is no object on stdout. A reader must handle that.

## `--json-out <path>`

With `--json-out <path>`, `check` and `compare` print the text and also write JSON. The file uses format 1 except when `check --index --lines` produces a line report. That compact file uses format 3, including when a line report exits 3. Config errors, merge conflicts and failures before a line report exists still use format 1.

- The exit code is the same as without it. The file is written whatever the verdict: a block, exit 2 and exit 3.
- When hoglint could not run at all, where `--json` prints nothing, the file gets an object with one problem of kind `could-not-run`, exit code 3. A file that an earlier run wrote is never left for this run's.
- The file is UTF-8, whatever the locale.
- When the file cannot be written or encoded, hoglint prints one line on stderr and keeps the exit code of the check.
- It takes none of `--json`, `--rule`, `--write-ledger` and `--changed`.

The object is built from the same rows and problems the text prints, so the two do not drift.

## The format

`format` versions the JSON contract independently of `hoglint watched`. Removing a key or changing its meaning changes the version. Adding a key does not. Full `--json` reports use format 1, but the line report of `check --index --lines --json` uses format 4.

### Format 4 for `check --index --lines --json`

It has the keys of format 1. After a quick check, `lines.outside`'s fields and each `lines.by_rule` entry's `outside` are `null`: the check did not judge off the staged lines (see `lines` below). In format 1 they were never `null`. A line report has format 4 whichever check ran. A config error, merge conflicts and other runs that judge nothing keep format 1.

### Format 3 for `check --index --lines --json-out`

The compact file contains only the keys below. Counts and attribution have the same meaning as in the full report. Each list preserves full report order without a display limit.

| Key | What it holds |
|---|---|
| `format` | `3`. |
| `command` | `check`. |
| `exit_code`, `verdict`, `attribution`, `counts` | As in the full report. Counts cover the full report. |
| `lines` | The full report's fields `outside`, `head_skipped`, `blocking`, `by_rule` and `staged`, and `focus` when the answer stores are on. After a quick check, which judges only the staged files, `focused` is `true`, `outside`'s `findings`, `problems`, `text` and `unattributed_unknowns` are `null`, and so is each `by_rule` entry's `outside`: the check did not judge off the staged lines. `focus` says which check ran and why (see `lines` below). |
| `findings` | Blocking findings and staged advisories. Each has `rule`, `identity`, `status`, `staged`, `blocking`, `owners`, `path` and `line`. |
| `unknowns` | Blocking unknowns. Each has `rule`, `key`, `reason`, `staged`, `blocking`, `path` and `line`. |
| `problems` | Blocking problems. Each has `kind` and `blocking`. |

Use `--json` for the headline, rule guidance, advisory unknowns and complete rows.

Format 2 of this file had the same keys; its `outside` and `by_rule` counts were never `null`.

## `check --json`

| Key | What it holds |
|---|---|
| `format` | `1`; `4` for a line report of `--lines`. |
| `command` | `check`. |
| `exit_code` | The exit code of the run. |
| `verdict` | The exit code as a word: `pass` (0), `fail` (1), `undecided` (2) or `not-judged` (3: `check --index --lines`, or `compare` whose base engine could not run). |
| `headline` | The first line of the full text view; with `--lines`, the first line of the line scope's view. |
| `findings` | Every new finding, moved finding and advisory row (see below). The ledger's accepted debt is counted in `counts`, not listed. |
| `unknowns` | Every incomplete item of a rule that can block, with its cause. |
| `advisory_unknowns` | The incomplete items of advisory rules. They never block. |
| `attribution` | How the unknowns were attributed: `against` (the commit, such as `HEAD`) and `counts` per label. `null` with no baseline. |
| `problems` | Every problem that is not a finding, in the order the text prints them (see below). |
| `rules` | For each rule a row, a problem or a problem's item names: `advisory` (the rule never blocks), `why`, `ways` and `explain` (the command that prints its page). A finding row names its rule, and the rule's words are here once. |
| `levels` | Per level: `pass` and `fail`, the counts of groups. |
| `counts` | `new` (new findings of rules that can block; with `--lines` some of them sit outside the staged lines and do not block), `advisory`, `moved`, `accepted` (findings in the ledger), `old_unknowns` and `advisory_unknowns`. |
| `notes` | Exceptions past their review date: `text`, `exception` and `review_by`. They do not block. |
| `lines` | With `--lines`, the line scope (see below); else `null`. |
| `unread_modules` | The line that leaves the names of every module unread, so that unknowns and lost levels in other files can come from it: `path`, `line` (the first by path and line), `others` (how many more such lines the code has) and `text` (what the text prints under the verdict). Absent when no line does that, or when the run reports no blocking `not-modelled` unknown and no lost level. |

### A finding row

| Key | What it holds |
|---|---|
| `rule` | The rule. |
| `status` | `new`, `advisory` (a rule that never blocks), `moved` (a ledgered finding at a new place: run `hoglint check --write-ledger`) or `accepted` (in the ledger, only in `lines.debt`). The words are those of `hoglint query --json`. |
| `blocking` | Whether the finding blocks. With `--lines`, a new finding blocks only when it is on a staged line, and not when it read a stale index entry (`lines.focus.warnings`). When `exit_code` is 3, nothing blocks. |
| `staged` | With `--lines`, whether one of its places is on a line the commit adds or edits; else `null`. |
| `identity` | The identity columns of its ledger line. |
| `message` | What the finding says. |
| `path`, `line` | Where the text shows it; `null` for a finding with no line. |
| `module` | The module whose owners it takes; `null` for none. |
| `owners` | The owners of that module. |
| `subjects` | The modules it is about. |
| `unknown` | Whether hoglint cannot tell part of the case. |
| `witnesses` | The edges that make it: `kind`, `path`, `line`, `column`, `surface` and `targets`. |

### An unknown

`rule`, `key`, `kind` (such as `unresolved`), `cause` (`introduced`, `ambiguous`, `exposed`, `inherited`, `extractor`, or `advisory` in `advisory_unknowns`), `blocking`, `staged` (as for a finding), `reason`, `path` and `line` (`null` when it has no place), and `subjects`.

### A problem

| Key | What it holds |
|---|---|
| `kind` | What kind of problem, below. |
| `title` | Its title, as the text prints it. |
| `blocking` | Whether it blocks. With `--lines`, a problem the commit does not cause does not block. |
| `rows` | Every row, as the text prints it, with each tab of a ledger line as a space. |
| `items` | The rows as data, when a row has parts (a ledger line's `rule`, `identity` and counts, an unknown, a removal hit); else empty, or one item for the problem. |
| `why` | Why it blocks. |
| `ways` | The ways out: `safety` (`safe`, `care`, `person` or `note`) and `text`. |
| `explain` | The command that explains its rule, or `null`. |
| `notes` | Lines the text prints after the ways. |

The kinds:

- `config`: the config has an error.
- `merge-conflicts`: the index holds merge conflicts, so there is no staged tree to check.
- `could-not-run`: only in a `--json-out` file, when hoglint could not run at all; the title is the line stderr shows.
- `unknowns`: blocking unknowns of one rule, kind and cause; `items` are the unknowns, without `blocking` and `staged` (the problem's own `blocking` says it).
- `removal-comeback`, `removal-record`, `removal-clean`: a removed coupling comes back, a record this change adds names a coupling the code still has, a clean package takes its first row.
- `removal-records-missing`: removal records the ledger must keep.
- `ledger-header`: the ledger's schema line, or a line it cannot read.
- `ledger-conflict`: the ledger holds git conflict markers. The way out: take master's ledger, then run `hoglint check --write-ledger`.
- `ledger-moved`: findings that moved, and the ledger records the old place.
- `ledger-stale`: ledger lines of findings the code no longer has; `items` hold `recorded` and `scanned`.
- `ledger-growth`: lines this change adds to the ledger; `items` hold `before` and `after`.
- `ledger-dropped`: with `--lines`, lines the staged ledger removes or lowers while the staged code still has their findings; `items` hold `before` (HEAD's ledger), `after` (the staged ledger) and `scanned` (the staged code). Those findings sit off the staged lines, so their rows have `blocking` false; this problem blocks.
- `level-lost`, `level-new`: a group no longer passes a level the ledger records; the ledger does not record a group that now passes.
- `exception-stale`: an exception that matches no finding.
- `exception-invalid`: an exception with a problem.
- `claim-failed`: a group fails the level it claims; `rows` are its reasons.
- `claim-unreadable`: hoglint cannot read the claims of a level.

### `lines`

With `check --index --lines`:

- `outside`: what CI judges and the commit does not own: `findings` and `problems` (counts), and `text`, the line the text prints (`null` when both are 0); `unattributed_unknowns` counts the unknowns off the staged lines that no baseline labels, which `problems` leaves out (0 when HEAD's summary was read). After a quick check (`focused` is `true`) all four are `null`, as is each `by_rule` entry's `outside`.
- `head_skipped`: `true` when the run did not compute HEAD's summary. That happens after a store miss, such as the first commit after a pull, when nothing the commit owns needs HEAD to decide: no unknown or new finding on a staged line, no stale ledger line, and no staged ledger file. The unknowns off the staged lines then stay `unattributed` (see `attribution`): `outside` leaves them out and `counts.old_unknowns` does not count them. A finding off the staged lines that only moved counts as a finding, not as a `ledger-moved` problem, and `outside.text` never says the commit may have caused a finding. CI judges them all.
- `blocking`: what blocks the commit: `findings` and `problems` (counts). Both are 0 when `exit_code` is 3.
- `by_rule`: per rule, the new findings with a place on a staged line (`staged`) and the others (`outside`).
- `debt`: the ledger debt on changed lines, a finding row each, at its first changed place. None is cut.
- `debt_advice`: what the text says above that debt.
- `recorded_debt`: the `rule` and `identity` of each row of `debt` whose ledger line this commit adds itself, such as with `--record-growth`. That is new debt, which blocks as `ledger-growth`.
- `recorded_debt_advice`: what the text says above those rows; `null` when there are none.
- `staged`: what the commit stages against HEAD: `ledger` (`added`: lines added or raised, `removed`: lines removed or lowered) and `exceptions` (`added` and `removed`: entries whose rule, match or scope HEAD's file does not hold). 0 when the commit does not stage the file.
- `allowing_exceptions`: each exception this commit adds or widens that allows a finding: `exception` (as the text names it), `rule`, `allows` (how many findings) and `widens` (it drops a match column of an entry HEAD has). It does not block: the owners of the exceptions file review it in CI.
- `exception_notice`: the line the text prints for those exceptions; `null` when there are none.
- `focused`: `true` after a quick check, which judged only the staged files against the index (`hoglint help hook`, "The quick check"). The object's top level carries it too. Absent after a full check.
- `focus`: which check ran, with the answer stores on; absent with `HOGLINT_NO_ANSWER_CACHE=1`, where every check is the full check.
  - `mode`: `quick`, `first-run` (the full check, which also built the index) or `full` (the full check: sent by the quick check, by a quick check that failed, by a first run of this index that found no room in a store in the last hour, by another check that builds an index of the same clone, or by an index that cannot be read).
  - `reason`: why a first run or a full check ran, in words, such as `no index`, `the index is older than 7 days` or `a staged policy file`; empty after a quick check.
  - `index`: the short key of the index (`first-run` and `quick`). The key holds the policy, so each policy has its own.
  - `error`: after a first run, the error that kept the index from being built, empty when it was built; after a full check that an error sent, that error.
  - `patch`, after a quick check: what became of the index once the verdict was known. `written`: the index now holds the commit's files. `gave up: <why>`: another check moved the index or held a store, or the change store turned the new root down (such as for its capacity), so the index stays as it was and the next check links the commit's files again. `error: <type>`: the patch failed, which leaves the index as it was or makes the next check rebuild it. Empty when the commit staged no source file.
  - After a quick check also: `commit_files`, the staged source files; `dirty`, those whose blob the index did not hold; `stale_files`, the source files outside the commit whose blob differs between the index and the staged tree; `refreshed`, the stale files the check linked again at their staged blobs, in `refresh_rounds` rounds, and `refresh_capped`, `true` when it stopped at the cap of 50; `stale_reads`, the stale files it read without refreshing them; `head_stale_files`, the commit files whose HEAD blob the index never judged; `warnings`, the rows that read a stale entry and do not block, each with `kind`, `rule`, `place`, `stale` (the files) and `what`; `deferred`, per rule it did not judge, the index's rows of that rule in the commit's files, and `deferred_reasons`, why per rule; `pack_attr_gaps`, served rules that read an attribute only a pack sets: a row of theirs that blocks goes to the full check; `focus_modules`, the modules it labelled, and `edges_judged`.

## `compare --json`

| Key | What it holds |
|---|---|
| `format`, `command`, `exit_code`, `verdict`, `headline` | As for `check`; `command` is `compare`, and `headline` is compare's verdict line. |
| `base` | `reference` (what findings and new pairs are against), `failure` (why the base scan failed: it blocks with exit 2 when the base pins no Hoglint, and leaves the change not judged, exit 3, when the base engine could not run), `source` (where the base summary came from, in words), `from_store` (`true` when a stored summary stood in for the base scan, `false` when the base scan ran, `null` when there is no base scan: the base predates hoglint, pins no engine, or its engine could not run; when head code is base code, the summary of head code under the base policy is the base, `source` says so, and `from_store` is that summary's), `note` (the base predates hoglint) and `growth_skipped` (why the growth check was skipped). Empty when none. |
| `head` | `source`: where the head's summary came from when a stored summary stood in for the run of the head, in words; empty when the head ran. `from_store`: `true` when a stored summary stood in for the run of the head, `false` when the head ran. `null` only in an object of a compare that judged nothing. |
| `sections` | Every section, by key, each with `title`, `fails` (its rows fail the change), `review` (a person reviews it), `rows` (as the full text view prints them; a ledger line keeps its tabs) and `items` (the rows as data). A section with no row is there with empty lists. |
| `counts` | `findings_new`, `findings_resolved`, `ledger_lines_added`, `ledger_lines_removed`, `zero_net_swaps`, `rule_growth`, `new_group_edges` and `old_unknowns`. |
| `review_required` | `true` when a section a person reviews (`review` true) has a row, whatever the exit code. A change that passes can still need a person: surface it where the owners of the target see it, not only in a green job's summary. |
| `review` | The growth that passes only because a person reviews it, one row per growth key (see below). |
| `check` | The head's `check` report, as `check --json` prints it. |

On a config error, `sections`, `counts` and `review` are empty, `review_required` is `false`, and `check` holds the problems.

### A review row

| Key | What it holds |
|---|---|
| `rule` | The rule. |
| `key` | The growth key's columns. |
| `from`, `to` | The debt on the key at the base and at the head: `from` is the base scan's (base code under the base policy), `to` the head scan's (head code under the head policy). When the change's own policy change allows the growth, `to` can be lower than `from`. |
| `why` | Why it passed: `move` (an admitted move), `retarget` (a target renamed or split on the target side), `export` (old couplings an export the change adds makes findings), `exception` (a new exception allows it), `policy` (the change's own policy change allows it) or `shrink` (debt the new scanner, policy or environment no longer sees). |

The same rows are in the sections `admitted_moves`, `admitted_retargets`, `admitted_exports`, `excepted_growth`, `policy_allowed_growth` and `shrink`. The review sections `policy_changes` and `new_limit_sites` are not growth; they count for `review_required` and keep their own rows.

The sections:

| Key | Rows |
|---|---|
| `findings_resolved`, `findings_new` | Findings against the base: `rule` and `identity`. |
| `ledger_lines_added`, `ledger_lines_removed` | Ledger lines with their `count`. |
| `zero_net_swaps` | An added and a removed line on one growth key. |
| `touched_debt` | Ledger lines in the modules the change touches (advisory). |
| `policy_changes` | `entry`, `change`, `label` (tighten, relax or neutral) and `why`. |
| `new_group_edges` | New (`source`, `target`, `kind`, `context`) group edges. |
| `new_limit_sites` | New or changed limit sites of the watched reading. |
| `unwatched_files` | Files that stop being watched: `group`, `path`, `was`. |
| `code_growth` | Growth from code, which fails: `rule`, `key`, `before`, `after`. |
| `removal_comebacks`, `removal_records_in_use`, `clean_package_hits` | Removal hits, which fail. |
| `missing_removal_records` | Removal records the ledger must keep, which fail. |
| `new_crossings` | New rows of a rule with removal records, by target, with the target's owners. |
| `admitted_moves`, `admitted_retargets`, `admitted_exports`, `excepted_growth`, `policy_allowed_growth` | Growth that passes for a person's review. `admitted_retargets` is growth of importers whose target was renamed or split on the target side. |
| `rule_growth` | Growth from a rule or policy change, which passes. |
| `shrink` | Debt the new scanner, policy or environment no longer sees. |
| `incomplete_introduced`, `incomplete_ambiguous`, `incomplete_exposed` | Unknowns that block. |
| `incomplete_inherited` | Old unknowns, reported. |

## `query --json`

`hoglint query --by <grouping> --json` prints the open findings and accepted debt of the working tree, grouped, as one line.

| Key | What it holds |
|---|---|
| `format`, `command` | As for `check`; `command` is `query`. |
| `by` | The grouping: `owners`, `target` or `package`. |
| `groups` | One row per group, sorted by `key`: `key` (the group) and `counts`, per status (`new`, `advisory` or `accepted`) per rule, the number of rows. |

## `hook warm --json-out`

`hoglint hook warm --json-out <path>` writes one outcome object to the file, whatever the outcome. It prints none on stdout. With `--background`, the warm in the background writes it when it ends.
The hook objects have a `format` of their own, now `2`, under the same rule as above: a key that changes meaning or goes away moves it.
Format 2 adds the head's keys and `base_seconds` to `hook warm`; its `exit_code` and `duration_seconds` now cover the head too. It adds `head_waited_seconds` to `hook pre-push`.

| Key | What it holds |
|---|---|
| `format` | `2`. |
| `command` | `hook warm`. |
| `merge_base` | The merge base of HEAD and `--upstream`; `null` when there is none. |
| `engine` | The id of the engine that runs `hook warm`, as `hoglint engine-id` prints it, which names its locks; `null` when the warm stopped before it asked. |
| `base_engine` | The id of the engine the merge base's summary is stored under: the engine the merge base pins, which may be another version than `engine`; `null` unless the outcome is `stored` or `warmed`. |
| `outcome` | The merge base's: `stored` (the summary was stored already, nothing was scanned), `warmed` (the merge base was scanned and its summary is stored now, whatever the merge base's own findings), `running-elsewhere` (another warm of this merge base and engine runs on this machine), `no-merge-base`, `timeout` (the deadline stopped the warm) or `could-not-run`. |
| `reason` | Why, in words, for every outcome but `stored` and `warmed`; else empty. |
| `exit_code` | The exit code of `hook warm`: 3 when `outcome` or `head_outcome` is `timeout` or `could-not-run`; else 0. |
| `warm_exit` | The exit status of the merge base's child (`hoglint warm-base`), which looks the summary up and scans the merge base on a miss; a negative number is the signal that ended it (`-9` after the KILL); `null` when no child ran. |
| `base_seconds` | The wall time of the merge base's part of the warm, in seconds; `null` when there is no merge base. |
| `head` | The commit HEAD named when the warm started, whose summary the warm stores after the merge base's; `null` when HEAD names no commit or the warm stopped before it asked. |
| `head_outcome` | The head's: `stored`, `warmed` (as for the merge base), `superseded` (HEAD named another commit before the head's scan started, so nothing was scanned: the warm of that commit stores it), `running-elsewhere` (another warm of this head and engine runs on this machine), `timeout` (the deadline stopped the head's warm, or no head scan slot came free before it) or `could-not-run`; `null` when there is no head. |
| `head_reason` | Why, in words, for every head outcome but `stored` and `warmed`; else empty. |
| `head_seconds` | The wall time of the head's part of the warm, the wait for a scan slot included; `null` when there is no head. |
| `duration_seconds` | The wall time of the whole warm, in seconds. |

## `hook pre-push --json-out`

`hoglint hook pre-push --json-out <path>` writes one outcome object to the file, whatever the outcome. A reader such as telemetry reads it, not the words of compare.

| Key | What it holds |
|---|---|
| `format` | `2`. |
| `command` | `hook pre-push`. |
| `head` | `--head`, as given. |
| `upstream` | `--upstream`, as given. |
| `merge_base` | The merge base of the head and the upstream; `null` when there is none. |
| `outcome` | `pass` (compare exit 0), `block` (compare exit 1 or 2) or `could-not-run` (hoglint did not judge the commit: no merge base, the deadline, compare exit 3, a crash, Ctrl-C). |
| `reason` | Why, in words; empty for `pass`. |
| `exit_code` | The exit code of `hook pre-push`: compare's own 0, 1 or 2; 3 when hoglint did not judge the commit; 130 after Ctrl-C. |
| `waited_seconds` | How long it waited for a warm of the same merge base; 0 when none ran. |
| `head_waited_seconds` | How long it waited for a warm of the pushed commit; 0 when none ran, or when the push ran the head itself because the warm would end later than a scan of its own. |
| `total_seconds` | The wall time of the whole command, the wait included. |
| `compare` | The object `compare --json` prints (see above), as compare wrote it with `--json-out`; `null` when compare did not run or wrote none. |
