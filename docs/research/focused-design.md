# Focused pre-commit check against one index per repository (FOCUSED-INDEX)

> The prototype design of the quick check (the "focused check" in the code), Dec 19 and 20, written before it was built and amended while it was built (sections 15 and 16).
> Replaced in part: what ships is in `docs/design/08-fast-hook.md` and decisions D267 to D274 in `docs/history/decision-log-3.md`.
> The environment switches it names (`HOGLINT_FOCUSED`, `HOGLINT_FOCUSED_TIMERS`, `HOGLINT_FOCUSED_LAZY`, `HOGLINT_FOCUSED_PATCH`) and the phase timers of section 8.2 are gone (D270); `lines.focus` names the mode instead.
> The `bench/` harness of sections 10, 11 and 14 stayed on the scratch branch.
> Four points changed after it shipped. An unknown on a staged line of a head-stale file goes to the full check and no longer warns (row 20, step 14; D319). A commit with a new loader call goes to a first run and not to the full check (section 15; D313). Of the four rules that row 1 says read every kind, only `foundation-direction` reads pack edges (D314). A config error that the code gives goes to the full check, which compares it with HEAD (section 15, item 12).

Scratch design, Dec 19, on a scratch branch from `61c00014`; line numbers are as of that commit.
Row numbers (`row 4`) are the rows of section 1 of LOCALITY, a study of what each rule and finding kind reads (not published).
Other studies it cites, also not published: the cost model (MODEL), the idea ledger, CORE-GAP, FOLDS, the Dec 18 phase split and RESULTS (the prototype's measured rounds).
Paths are relative to the repository root.
No line of this design was built or run when it was written: every time below is an estimate with its basis.

## 1. What runs, in one paragraph

`hoglint check --index --lines` with `HOGLINT_FOCUSED=1` looks up one index for the repository. With
no index it runs today's full check, which records a change-store root, and turns that run into the
index (the first run). With an index it links only the commit's Python files against the index,
refreshes the stale index entries those files read (at most 50 files), judges only the edges whose
source is a commit file, counts ledger lines from the fresh rows plus the index's per-file counts,
and prints the `--lines` verdict with `"focused": true`. Rows it cannot judge exactly are deferred
and counted, so the slip test shows the gap. After the verdict it patches the index with the commit's
files and the refreshed files. It runs no pack replay, no full label build, no full summary and no
whole-run counts.

## 2. The index

### 2.1 Key

One key per repository and analysis settings, never per commit:

| Part | Where it comes from | Why |
|---|---|---|
| `focused-v1` | constant | format version |
| repository | `git rev-parse --git-common-dir`, resolved | every linked worktree of one clone shares it |
| engine | `LocalEngine.id` (`hoglint/cli.py:732-737`) | a new engine reads facts and answers otherwise |
| framework | `LocalEngine.framework(config)` (`hoglint/cli.py:739-743`) | third-party packages change resolution |
| analysis settings | `NativeGraphSource.memo_config(config, packs, policies)` (`hoglint/native/source.py:170-178`) | discovery and pack sections, export and contract surfaces, registries, pack policy files by content. It holds no rule section (`hoglint/config/model.py:381`), so a rule-policy change keeps the index |

The link's own inputs (`LinkInputs.options`, `roots`, `config_digest`, built in
`hoglint/native/analysis.py:154-168`) are stored in the index's meta row. A focused check that
computes different ones treats the index as missing (first run, reason `link-inputs`).

Path-glob labels are not in the index. The focused evaluator computes them from the current config
at check time for the modules it reads (section 4, step 9), so a rule-policy change needs no rebuild.

### 2.2 Where it lives

Two stores, both under `cache_root()` (`hoglint/ledger/cache.py:73-74`), so every worktree on the
machine reads the same index:

1. **The change-store root** in `changes/v1.sqlite` (`hoglint/native/answer_store.py`). It holds
   every file's link answer: interfaces, hand-outs, binding tables, symbol kinds, views, queries,
   postings, the reader index (`read/<module>`), `blob/<path>`, `headers`, `participants`, `late`,
   `used`, `layout`. Row: `checkout` = the git common dir, `identity` = `focused-v1|<key>`. One row
   per key. The digest rule of `directory()` (`answer_store.py:185-188`) binds the body to the
   identity, so the alias in 3.3 recomputes the digest.
2. **A sidecar** `focused/v1.sqlite` (new, `hoglint/focused/index.py`). Tables:

| Table | Rows | Content |
|---|---|---|
| `meta` | one per key | change-store directory digest it pairs with, rolled-tree digest, link inputs (JSON), created, patched, patch count, first-run reason |
| `blobs` | one per key | zlib JSON `{path: oid}` of every source path of the rolled tree (about 34k entries, about 1 MB compressed, estimate) |
| `files` | one per (key, path, blob) | per-file judged results: rows per rule, counted rows per ledger key, obligations `(rule, key, reason, mark)`, config-conflict problems. At most two blobs per path: the newest and the one before, so a retry after a blocked commit still finds HEAD's version |
| `lookups` | one per (key, name) | `symbol_facts`: every pack symbol fact (`NativeSymbols.added`, `hoglint/native/graph.py:205-209`). Later cuts add the model registry, migration graph, connect helpers and drive summary |
| `relations` | one per (key, rule policy, name) | cut D only: offers, export walk index, reach index, package graph, exception allow counts |

Size: the change-store root is the step 0 first root, 300.79 MB main file (LOCALITY section 3,
CORE-GAP:119). The sidecar is estimated at 30 to 80 MB: per-file results for files that have rows
(findings 41,295 per N7, obligations, 7,024 ledger lines) plus the blob map. Harness item 5 measures
both.

### 2.3 The rolled tree

The index has no git tree. Its tree is a blob map: the source files of the last patched snapshot.
The next index is the previous blob map with the commit's files (and the refreshed files, section 4
step 6) replaced by their staged blobs, and with the commit's added and deleted source files added
and removed. Files no commit touched keep the blob they had when the index last saw them. That is
the stale part.

The focused link reads this rolled tree, not the staged tree, for every source file outside the
commit. Non-source files (config, ledger, exceptions, YAML) are read from the staged tree as today.
The stored answers then match the blobs the link lists, so the change store's checks
(`install_inputs(headers)`, `install_views`, `link.delta_parts`) see one coherent snapshot.

## 3. The first run

### 3.1 When

The index for the key is missing; or its sidecar digest does not pair with the change-store row (a
torn patch); or the link inputs differ; or opening the root raises `Miss` or `Damage`. Each reason
is counted (`first_run_reason`).

### 3.2 What runs

Today's full staged check, unchanged: `Commands.check_tree` (`hoglint/cli.py:2066-2180`) with the
change store on. `track_link` (`hoglint/cli.py:1957-1965`) captures the link, and `record_work`
(`hoglint/cli.py:1967-2002`) publishes the cold root through `Observation.observe`
(`hoglint/native/changes.py:535-564`). A cold publication needs no base: `base_tree` raises
`Miss("no compatible ancestor")`, which `predict_and_publish` records, then `save` publishes
(`changes.py:477-501`). The check prints the full verdict with `"focused": false` and
`"index": "built"`. It is as slow as a step 0 cold recording check: 24.13 to 28.42 s
(the idea ledger's FOCUSED-INDEX `first_run`), plus the index build below.

### 3.3 Building the index from that run

A new hook `FocusedBuild.after_record(active, run, summary)` runs at the end of `record_work`:

1. Alias the root: read the row `record_work` just admitted (`identity = root_key(snap, env,
   tree)`, `changes.py:133-137`) and insert `(checkout = git common dir, identity = focused-v1|key,
   body, sha256(identity + body))`. Pages are shared, so nothing is copied. `retained()`
   (`answer_store.py:292-298`) keeps them alive while either row exists.
2. Blob map: `active.inputs.blobs` (`analysis.py:157`), the source blobs of the staged tree.
3. Per-file results from the run, in one pass over `run.result.runs`: for each row of each
   `FindingTable` (`hoglint/rules/findings.py:105-242`), its rule, identity, `counts(row)` and source
   module (`subjects(row)[0]`), mapped to a path with `graph.modules`. Obligations come from
   `summary.incomplete` (`IncompleteRecord`), placed by `path`, else by subject module.
4. Lookups: `graph.symbols.added` after the packs ran.
5. Meta: link inputs, digests, `created`.

Cost estimate: 0.5 to 1.5 s on top of the full check (one pass over about 41k rows in Python, one
1 MB write, one root alias). Harness item 5 measures it.

## 4. A focused check, step by step

Each step names the timer it reports (section 8) and the functions it reuses.

1. **CLI** (`cli`). `Commands.check` writes the staged tree, reads HEAD's tree, loads the config,
   refuses another pin and reads the staged lines: `hoglint/cli.py:1845-1861`, unchanged. The new
   branch starts here, before `check_tree`, when `lines` and `index` are set and
   `HOGLINT_FOCUSED=1`.
2. **Index open** (`index_open`). Compute the key (2.1). Read `meta` and `blobs` from the sidecar.
   Check the pairing digest against the change-store row. A miss starts the first run (section 3).
3. **Changes** (`changes`). From the staged tree listing (`self.policies.listings.tree`, already
   read in step 1) and the blob map:
   - commit files `C`: the source paths of `StagedLines.paths` (`hoglint/lines.py:260-270`).
   - dirty `D0`: paths in `C` whose staged blob differs from the index blob, plus `C`'s adds and
     deletes against the index.
   - stale `S`: source paths outside `C` whose staged blob differs from the index blob, including
     paths only one side has.
   - the rolled listing: the staged tree listing with every source path outside `C` set to its
     index blob or removed (`TreeListing`, `hoglint/ledger/listing.py:390-436`).
4. **Analysis setup** (`analysis`). `NativeAnalysis.run` (`hoglint/native/analysis.py:120-216`) on
   the rolled listing: snapshot, discovery, extract options, link config. Reused as is. A
   `FocusedCapture` (subclass of `Capture`, `changes.py:54-114`) is the active target; the one new
   branch in `NativeAnalysis.run` (`analysis.py:175`) calls `focused_link` instead of `partial`.
5. **Link** (`partial`, `views`). `focused_link` (new, `hoglint/focused/link.py`) is `partial()`
   (`changes.py:642-788`) without reader propagation:
   - base: the index row by identity, through `Reader` (`answer_store.py:198-239`), not
     `base_tree` (`changes.py:140-150`).
   - selection: `D0`, plus siblings of the same module (`owners/<module>`). No
     `Prediction.follow` reader expansion (`changes.py:401-409`), no `propagate`
     (`changes.py:411-428`). The commit's readers are off its staged lines, so they cannot change
     its verdict.
   - reused unchanged: `WriterInputs` (`changes.py:567-612`), `native.link_blobs` with
     `dirty=selection` (`binding/src/link.rs:1914-2059`), `link.change_parts`,
     `Prediction.listing_delta` for adds and deletes (`changes.py:333-350`), `finish_late`
     (`changes.py:626-639`), `link.install_inputs(headers)`, `link.install_views`,
     `link.patch_queries`, `open_candidates` (`changes.py:615-623`).
6. **Refresh** (`refresh`). The coordinator's addition. Before round 1 the read set is the
   absolute imports of the dirty files at their staged blobs (`FocusPrediction.import_names`, from
   the interface memo, `changes.py:355-398`). After each round it is `link.fetched()`, the foreign
   files the linked producers loaded (`binding/src/link.rs:551`), which also covers relative
   imports and hand-outs. `R = (read set ∩ S) − selected − refreshed`
   (`FocusedCapture.next_refresh`). Only stale files both trees hold are refreshed: an add or a
   delete would change the listing the link was built on. `FocusedCapture.relink` swaps their
   blobs in the link arguments and the live inputs, so paths and inventory stay the same. Then
   they join the selection and the round links again, up to 3 rounds (`MAX_ROUNDS`) and at most
   50 refreshed files in all (`REFRESH_CAP`). Facts are keyed by blob, so a refreshed file is
   extracted only when no check on the machine read that blob before. A stale file past the cap,
   or added or deleted, is a stale read. Destination modules and labels' modules are not refreshed
   on their own: at report time, a blocking row or owned unknown whose subjects name a stale file
   that was not refreshed becomes a warning (`FocusedLineReport.stale_paths`, section 6).
   Refreshed files are judged with the commit's files and patched into the index (section 7), but
   only the commit's staged lines can block.
7. **Packs** (`packs`). Cut A runs no pack. It adds the index's stored pack symbol facts with
   `NativeSink.add_symbols` (`hoglint/native/graph.py:251-256`), so `dst.kind == "model"` and the
   other pack kinds read as in the full run. Every rule that reads a pack-only edge kind, or a
   Django use shape, is deferred (section 5). Cut C replaces this step with PackFocus (5.3). Then
   `link.freeze()`.
8. **Plan** (`plan`). `RulePlan` (`hoglint/native/plan.py:136-240`) as today, with one change: the
   provider columns cover the focus module set `L` (step 9) only, not every module
   (`RulePlan.provided`, `plan.py:152-167`). PostHog's only provider sets `owners`, which no
   compiled rule reads, so the column is empty in practice (D54).
9. **Labels** (`labels`). New Rust constructor `Rules::from_focus` (section 9). It computes
   `L` = commit modules ∪ refreshed modules ∪ destination modules of the commit modules' edges
   (origin, surface and via roles) ∪ their dotted ancestors ∪ the export modules whose hand-outs
   name an origin those edges target. It labels `L` only: `Labels::new` (`src/link/rules/labels.rs:
   675-700`) over `L`'s paths and names, `handed` (`src/link/rules/mod.rs:1043-1071`) over `L`'s
   export modules, `endpoint_keys` over the commit modules' edges, ordinals over the commit modules
   only. Symbol kinds come from the index's saved kind shards with an overlay for the classes of
   commit and refreshed files (9.2). The full constructor (`mod.rs:818-1003`) is not called.
10. **Judge** (`prepare`). New `Rules::prepare_focused(indices, modules)` (section 9): the candidate
    edges of each judge-mode rule are the commit modules' source rows
    (`link.index.source_rows(m)`, as `Delta` reads them in `src/link/rules/delta.rs:349`), filtered
    by kind, resolution and context as `Rules::subscribe` does (`src/link/rules/pass.rs:242-267`).
    Then the existing pass: `pick` (`pass.rs:439-468`), `judged_with` (`pass.rs:472-485`), offers
    from `Offers::read` over `L`'s export modules, `kept_rows`. No `Delta`, no rule images.
11. **Rules** (`rules`). `FocusedEngine` (new, `hoglint/focused/evaluate.py`) mirrors
    `Engine.evaluate` (`hoglint/rules/engine.py:485-531`): served rules run their primitive
    (`EdgeRule` reads `ctx.judged`, `hoglint/native/rules.py:598-612`); deferred rules get an empty
    `RuleRun` and a deferral count; `apply_exceptions` on the focused rows; `scan_lines`
    (`engine.py:533-544`); `mark_accepted` (`engine.py:546-556`) against the focused scan
    (step 12); registry calls, `unparsed` edges and limit sites filtered to commit paths; no levels
    (row 18), no stale names (non-blocking, no place).
12. **Ledger** (part of `rules`). For every ledger key `k` with a fresh row, or with index rows in a
    commit file or a deleted file: `scan[k] = fresh[k] + Σ index_count[f][k]` over files `f`
    outside the commit; presence keys clamp to 1. The ledger is restricted to those keys, then
    `check_equality` (`hoglint/ledger/equality.py:41-61`) runs on the restricted pair. That gives
    status (row 19), local stale lines (row 22, local part), dropped lines (row 23) and growth
    (row 24) without reading any other file.
13. **Summary** (`summary`). `focused_summary(result, graph, ...)`: the parts of
    `ScanSummary.from_run` (`hoglint/ledger/scan.py:341-410`) that a line report reads (lines,
    growth columns, `finding_rows` with a `FindingIndex`, labels, incomplete records, limits,
    equality, exceptions, advisory, offered, modules by reference). No group triples, couplings,
    removal scan, declarations. Never stored (`self.summaries.put` is skipped).
14. **Attribution** (part of `summary`). `attribute(head, reference)`
    (`hoglint/ledger/obligations.py:38-57`) with `head` = the focused summary's obligations and
    `reference` = the index's obligations of each commit file stored at HEAD's blob. A commit file
    whose index entries are of another blob than HEAD's ("head-stale") gets no reference: its
    unknowns are `UNATTRIBUTED`, which never blocks (`BLOCKING`, `obligations.py:33`), and each one
    is a warning. Cut B replaces this with a HEAD pass (5.2).
15. **Report** (`report`). `FocusedLineReport(LineReport)` (new, `hoglint/focused/report.py`): the
    exit code of `LineReport.exit_code` (`hoglint/lines.py:668-678`) over the focused summary, with
    `moved` empty (row 28), stale demotion (section 6), the outside fields null, `"focused": true`
    and a `focus` block (section 8). `head_scan` answers from the index's counts for the commit
    files (local keys), never from a full HEAD run.
16. **Patch** (`patch_link`, `patch_index`). Section 7.

## 5. LOCALITY rows: served or deferred

Cuts are the build order in phase 2. A: link, core-edge judge, ledger, report, patch. B: HEAD pass,
export walk of staged export modules, layout for new files, kind overlay. C: PackFocus. D: stored
relations. A deferred rule runs nothing: its staged-line rows cannot block, and the check counts
the deferral and the rule's index rows in the commit's files (an exposure measure for the slip
table).

### 5.1 Table

| Row | Kind | Cut A | Later | Why |
|---|---|---|---|---|
| 1 | core edge rules with path labels | Served | — | One edge's inputs are its own facts and its destinations' labels and binding tables (`delta.rs:23-48`, `94-180`), all in `L`. Gap until C: pack refinement attrs on staged core edges (installs `hook_callback`, app setup, autodiscovered, setting names, `hoglint/packs/django/*`), and pack edges sited in staged files for the four rules that read every kind (presentation-uses-facade, facade-no-drf, thin-commands, foundation-direction). Slip test measures it |
| 2 | no-product-lists-in-core, core-package-surface | Served | B: kind overlay | `dst.exported` and `dst.door` read the destination's hand-outs and export mask (`env.rs:830-903`), in `L`. Class-ancestry export membership reads kinds: saved shards in A, refreshed for commit classes in B |
| 3 | facade-logic | Served | — | `src.handout_zones` reads the zones of the modules the source's hand-outs come from; their modules are destinations of the source's imports, in `L` (`env.rs:424-446`) |
| 4 | facade-bypass, core-internals (offers) | Served | — | `L` holds every export module that hands out an origin the commit's edges target, so `Offers::read` over `L` gives the same first offer. A stale export module is refreshed (step 6). The offers fold over `L` costs less than the whole fold's 0.003 s (FOLDS row 51) |
| 5 | advisory rules | Deferred (judge-mode advisory rules print) | — | Never block (`lines.py:553-555`). public-surface and hogql-compiler-boundary are judge mode and print their staged rows; request-path, reached-watched, has-facade, health-checks-no-dags do not run. Unowned unknowns: row 18 |
| 6 | model-crossings | Deferred | C | Needs Django use shapes on the commit's reference edges (`NativeUses`, `hoglint/packs/django/native_uses.py:35-127`) and the model registry |
| 7 | facade-no-state, aio-behavior-no-orm-io, model-registrations, get-model, receiver-direction | Deferred | C | Use shapes, `get_model` labels, signal definitions: all pack outputs |
| 8 | reverse-accessor; model-label and relation edges | Deferred | C | Pack relation step and the registry's fields and subclasses. top-direction reads model-label and relation: its core-kind rows are served, its pack-kind rows deferred |
| 9 | migration-database | Deferred | C | Migration graph fold (`MigrationItems`, `hoglint/packs/django/pack.py:112-140`); C reruns it only when a migration file or the routing YAML is in the commit (FOLDS row 32: 0.045 to 0.093 s) and else takes its stored data |
| 10 | drives | Deferred | D | Class W. Needs the drive summary of LOCALITY row 10; not built in this prototype |
| 11 | installs; dynamic-imports | installs Deferred, dynamic-imports Served | C: installs | dynamic-import edges are core edges, loader names come from the config (`toml:179-330`). installs needs the connect-helper set from all scan files (`installs.py:178-208`) |
| 12 | facade-signature, orm-independent | Served | — | Rows of a staged facade sit in that file; the origin def's signature facts are in the link (a stale origin file is refreshed). Origin-only changes sit at unstaged facade lines, which today's hook only counts (`produce.rs:6901-6960`) |
| 13 | export-shape | Deferred | B: staged export modules; D: staged origin files | B walks only the staged export modules (`export.rs:901-960` with a root filter). A staged origin file needs the reverse map symbol → export modules (D) |
| 14 | contracts-no-django, sources-vendors-independent, request-path unknowns | Deferred | D | The witness is the whole path from a start (`graphs.py:94-97`). Needs the reach index |
| 15 | no-new-package-cycles | Deferred | D | Needs the package graph of all other files |
| 16 | wiring-watched | Deferred | D | Own unknowns block only for new files; inherited ones follow rows 10 and 14. Counted when the commit adds a file in a covered module |
| 17 | product-code-at-home, temporal-placement | Deferred | B | Per-module entity rules; B runs them for the new files' modules only (`entities_focused`). Counted when the commit adds a file |
| 18 | levels | Deferred; unowned test Served | — | Level results never block in the line scope (`lines.py:607-617`). Unowned test: an unknown of a rule a level requires whose subject has no `package` label blocks; labels of `L` decide it |
| 19 | status (new, accepted, allowed) | Served | — | Step 12: fresh counts plus the index's per-file counts. Every counted identity holds `src.module` (`preset:565,569,571`), so its rows sit in one file |
| 20 | unknowns of edge rules | Served | B: HEAD pass for head-stale files | Step 14. Head-stale commit files: unattributed, warning, no block |
| 21 | run-level unknowns | Served for placed items | — | Registry calls and unreadable files of commit files are placed; failed producers and missing externals have no place and never block |
| 22 | stale ledger line the commit caused | Local keys Served | Non-local: not served | Local: a key whose rows sit only in commit files; HEAD's count is the index's count at HEAD's blob. Non-local drops (a new export reclassifies rows in other files) need the commit's readers linked again: the change core's reader prediction and propagation (`changes.py:375-428`). That is no whole-repository stage, but it can touch hundreds of files (one alias edit read 488, STEP0 "Preliminary rebase"). Deferred and named here as the stage it needs |
| 23 | dropped ledger line | Served | — | The staged count of a dropped key is fresh rows plus the index's counts of every other file (step 12) |
| 24 | ledger growth | Served | — | Ledger file against HEAD's (`cli.py:1722-1728`), moves empty |
| 25 | ledger header | Served | — | The ledger file alone |
| 26 | exception problems | Deferred | D | A stale entry allows no row anywhere: needs per-entry allow counts per file. Counted when the exceptions file is staged |
| 27 | config error caused by staged code | Served | — | Conflicts met while labelling `L`. HEAD comparison: the index's per-file conflicts at HEAD's blob; head-stale → not caused → exit 3, the hook's answer for an uncaused error (`cli.py:1885-1899`) |
| 28 | moves | Nothing moves | — | Never slips; blocks a pure rename that keeps a finding. Counted as `renames_in_commit`; wrong blocks show in the slip table |

No row needs a whole-repository stage. Row 22's non-local part needs reader re-linking (the change
core's propagation), which this prototype does not run.

### 5.2 HEAD pass (cut B)

For head-stale commit files only, and only when the focused run owns an unknown or a config
conflict in one of them: a second `focused_link` with the commit files at their HEAD blobs, the same
`Rules::from_focus` and `prepare_focused`, and its obligations as the reference. Cost: one more
link round of those files (estimate 0.1 to 0.4 s, when it happens).

### 5.3 PackFocus (cut C)

Packs run as today, with a focus set (the commit paths) in a context variable, read in three places:

- `Subscription.run` (`hoglint/core/subscriptions.py:508-554`): dirty items are the items keyed by a
  commit path, and items woken by a commit file's key through the reverse file index
  (`Subscription.wake`, `subscriptions.py:355-388`). No `Questions.check` pass over every query page
  (`subscriptions.py:250-277`). For items not dirty, `take(key, data)` runs with the stored data and
  the stored outputs are not decoded unless the key is a commit path.
- A `FocusedSink` drops edges whose site is outside the commit files and keeps symbol facts and
  failures.
- Steps whose constructor reads every scan file (`NativeUses.__init__`, `native_uses.py:38-60`;
  `GetModelItems`, `SignalItems`, `InstallsItems`) take `files` restricted to the commit files; the
  model registry keeps all keys and takes stored data.

The memo states of the index live under their own policy (the memo `policy` digest salted with the
index key, `hoglint/native/source.py:187-199`), so normal checks never evict them.

### 5.4 Stored relations (cut D)

LOCALITY's exact light versions, in the sidecar `relations` table, keyed by rule policy: export walk
index (row 13), reach index (row 14), package graph (rows 15 and 22 cycle keys), per-entry allow
counts (row 26), drive summary (row 10). Each is built by the first run from the full run's folds
and patched by the commit's rows. A rule-policy change defers these rows until the next first run.

## 6. Stale entries: refresh, then warn

A stale file is a source path outside the commit whose blob differs between the rolled tree and the
staged tree. The coordinator's model counts stale files on 91 to 95% of focused checks, p50 570 and
p90 1,261 Python files under the analysis key, mostly from worktrees that moved to a newer master.

1. **Refresh on demand** (step 6). Only the stale files the commit's files read are refreshed: the
   targets of their absolute imports, then the files their producers loaded in each link round.
   At most 50 files per check, in sorted path order, and only files both trees hold. A refreshed
   file is linked and judged at its staged blob and patched into the index, so staleness drops
   over time where commits work.
2. **Warn past the cap.** After the last round, every row or unknown on a staged line whose subjects
   name a module of a stale, unrefreshed file is a warning: it never blocks. This also covers a
   destination module or a labels' module that no round loaded: its row names it, so it warns. An unresolved target
   whose dotted name has a stale module as a prefix (a module HEAD added and the index lacks) counts
   as naming it.
3. **Head-stale commit files** (step 14) give warnings for their unknowns and config conflicts.
4. **Ledger counts from stale files** (step 12) are not warnings: the index's count of a stale file
   is the count of its index blob, and a key whose count comes partly from a stale file is a
   `stale-count` warning when its equality diff would block.

The JSON lists each warning with the rule, the place and the stale files behind it. Counts per
check: `stale_files`, `refreshed`, `refresh_rounds`, `refresh_capped`, `stale_reads`,
`warnings`, `head_stale_files`.

## 7. The patch

After the verdict, blocked or not. Mine: patch after a blocked verdict too, over patching only
passing trees, because the next attempt stages most of the same files and finds them in the index.
The two-blob history of the `files` table keeps HEAD's results for that retry.

1. **Change store** (`patch_link`): `link.delta_parts(reader, dirty, blobs, listing_delta)` over the
   final selection (commit files plus refreshed files), wrapped in `Overlay`
   (`answer_store.py:242-289`), then `publish(db, identity, parts, checkout, protected=identity)`
   (`answer_store.py:602-643`). This is `Observation.incremental` (`changes.py:503-533`) with the
   index identity. `Overlay.verify` (`answer_store.py:287-289`) refuses the write when another
   worktree patched the root meanwhile: compare-and-swap for free. The loser skips its patch and
   counts `patch_conflict`; the next check rereads.
2. **Sidecar** (`patch_index`): in one transaction, only if `meta.root` still names the parent
   directory: the new directory digest, the rolled blob map (commit and refreshed files at their
   staged blobs, adds and deletes applied), new `files` rows and `counts` for the commit and
   refreshed files from the focused run, with the old rows of deferred rules kept
   (`evaluate.merged`), and `patched`, `patches`. Pack symbol facts stay as they were in cut A and B (no pack ran); cut C
   writes the commit files' facts.

Readers of the commit's files are not linked again, so their stored answers are of the old
interface. That is the accepted imprecision: such readers are off the staged lines of this commit,
and a later commit that stages one links it fresh.

The patch rolls: files no commit and no refresh touched keep their old blobs.

## 8. Output and phase timers

### 8.1 JSON

The `--lines` shape of `LineReport.hook_json` and `to_json` (`lines.py:986-1009`, `927-984`), with:

- top level and `lines`: `"focused": true`;
- `lines.outside`: `findings`, `problems`, `text`, `unattributed_unknowns` all `null` (PostHog's
  telemetry reads `outside.findings` and `outside.problems`; null says "not judged", LOCALITY
  section 2);
- `lines.focus`: `index` (short key), `first_run` (false), `commit_files`, `dirty`, `refreshed`,
  `refresh_rounds`, `refresh_capped`, `stale_files`, `stale_reads`, `head_stale_files`,
  `warnings` (list), `deferred` (`{rule: index rows in commit files}`), `focus_modules` (`|L|`),
  `edges_judged`, `patched`, `patch_conflict`, `patch_error`.

A first run prints the full report with `"focused": false` and `lines.focus.first_run` = reason.

### 8.2 Timers

`PhaseTimers` (new, `hoglint/focused/timers.py`): monotonic wall per phase, exclusive, written as
one JSON line per check to the file `HOGLINT_FOCUSED_TIMERS` names, and added to the run's
`record()` observation (`hoglint/core/work.py:47-50`) so the existing replay probes read them.
Names follow the phase split of Dec 18 where one exists:

| Timer | What | phase-split name |
|---|---|---|
| `cli` | step 1 | cli |
| `index_open` | step 2 | new |
| `changes` | step 3 | new |
| `analysis` | step 4 outside the link | analysis |
| `partial` | step 5, first round | partial |
| `refresh` | step 6, later rounds | new |
| `views` | install views, queries, candidates, late | candidates, late |
| `packs` | step 7 | packs |
| `plan` | step 8 | rules (part) |
| `labels` | step 9 | rules (part) |
| `prepare` | step 10 | prepare |
| `rules` | steps 11-12 | rules (part) |
| `summary` | steps 13-14 | summary |
| `report` | step 15 | publish |
| `patch_lazy` | the lazy parts of section 16, before 7.1 | new |
| `patch_link` | 7.1 | save |
| `patch_index` | 7.2 | new |
| `first_run` | section 3, whole | — |
| `outside` | process wall minus the sum, computed by the harness | outside |

## 9. Rust changes (phase 2 writes them; none compiled here)

### 9.1 Signatures

```rust
// src/link/rules/mod.rs
impl Rules {
    /// The modules a focused judgment reads: sources, destinations of their edges in every role,
    /// dotted ancestors, and export modules whose hand-outs name an origin those edges target.
    pub fn focus_modules(link: &Link, sources: &FxHashSet<Sid>) -> FxHashSet<Sid>;
    /// `from_paths` over the modules in `focus` only, with no delta and no path cache;
    /// `symbols` is the saved kind-shard page of the index, if any.
    pub fn from_focus(link: &Link, text: &str, threads: usize, focus: &FxHashSet<Sid>,
                      symbols: Option<&[u8]>) -> Result<Rules, String>;
}
// src/link/rules/pass.rs
impl Rules {
    /// `prepare` over the source rows of `sources` only: candidates as `subscribe` filters a
    /// delta's dirty edges, then `judged_with`.
    pub fn prepare_focused(&self, link: &Link, met: &Met, indices: &[usize],
                           sources: &[Sid]) -> Result<Prepared, String>;
}
// src/link/rules/export.rs: the walk with its roots restricted to `modules` (cut B)
// src/link/rules/entities.rs: entity rows for `modules` only (cut B)
// binding/src/evaluator.rs: Python entry points, as hoglint/focused/evaluate.py calls them
//   Rules.focus_modules(link, sources: list[str]) -> list[str]   (static; module names, graph order)
//   Rules.focused(link, plan, modules: list[str], symbols: bytes | None) -> Rules
//   Rules.prepare_focused(rules: list[int], sources: list[str]) -> (Prepared, met)
//       (the shape `NativeLabeler.ask` reads, as `prepare` gives today)
//   Prepared.edges_judged() -> int   (for the `edges_judged` count)
//   Rules.export_focused(rule: int, modules: list[str])
//   Rules.entities_focused(rule: int, modules: list[str])
//   Rules.symbol_page() -> bytes   (first run: the encoded facts and kind sets, `facts.encode`)
// binding/src/link.rs (optional): Link.read_modules(paths) -> list[str], the destination modules
//   of every edge of `paths`, for the refresh set (Python can compute it from `ids_from` meanwhile)
```

### 9.2 Kinds without the full symbol build

`SymbolFacts::new` plus `kind_sets` walks every class fact (FOLDS row 45: 0.28 s). `from_focus`
opens the index's saved page instead (`SymbolFacts::open`, as `Journal::derive` does with journal
page 3, `src/link/rules/producers.rs:425-431`) and overlays the bases and decorators of the classes
defined in commit and refreshed files, read from `link.class_facts` for those owners only. A kind
query for a symbol first reads the overlay, then the shards. Descendants of an overlaid class in
other files keep their saved kinds (a stale lookup; counted when a staged row reads one).

### 9.3 Why not the existing delta path

`Rules::from_paths` with a `Base` (`mod.rs:818-1003`) labels every module, restores path labels,
journal, origins and offers for the whole graph, and `Delta::select` binds every stored part
(`delta.rs:307-449`). That is the own-writer hit's 2.9 s of rules and prepare
(the Dec 18 phase split). The focused constructor builds tables for `L` alone.

## 10. Files and functions, with line estimates

Written now, in commit `exp/focused-index` after `61c00014` (counted with `wc -l`):

| File | Function or class | Lines | State |
|---|---|---:|---|
| `hoglint/focused/__init__.py` | package | 4 | written |
| `hoglint/focused/timers.py` | `PhaseTimers` | 58 | written |
| `hoglint/focused/index.py` | `IndexKey`, `FileResults`, `FocusedIndex` (meta, blobs, results, counts, lookup, build, patch), `alias_root`, `Changes`, `rolled_listing`, `module_paths`, `named_by`, `head_blobs` | 435 | written |
| `hoglint/focused/link.py` | `FocusedCapture` (`next_refresh`, `relink`), `FocusPrediction`, `link_round`, `focused_link` | 265 | written; uses only Rust calls that exist (`link_blobs`, `fetched`, `change_parts`, views) |
| `hoglint/focused/evaluate.py` | `FocusPlan`, `FocusedRuleContext`, `FocusedEngine`, `IndexCounts`, `fresh_counts`, `file_results`, `head_reference`, `head_lines`, `focused_summary`, `merged`, `split_obligations` | 522 | written; calls the Rust entry points of 9.1 |
| `hoglint/focused/report.py` | `FocusInfo`, `FocusedLineReport` | 180 | written |
| `hoglint/focused/check.py` | `index_key`, `FocusedBuild`, `FocusedCheck` (missing, first run, focused, unchanged, build, info, report, patch, config error) | 600 | written; calls the Rust entry points of 9.1 |
| `hoglint/cli.py` | `Commands.check` branch; `Commands.record_work` hook; `focused_build` | +15 | written |
| `hoglint/native/analysis.py` | `NativeAnalysis.run`: `FocusedCapture` dispatch, no cold fallback | +17 -8 | written |
| `hoglint/ledger/cache.py` | `HOGLINT_FOCUSED`, `HOGLINT_FOCUSED_TIMERS`, `RunStores.focused_timers` | +10 -1 | written |
| `hoglint/native/plan.py` | `RulePlan(focus=...)`: `modules` and `provided` over the focus | +16 -2 | written |
| `bench/focused/*` | harness (section 11): `box.py`, `guard.sh`, `replay.py`, `slips.py`, `mutations.py`, `patch_cost.py`, `summarize.py` | 1,111 | written |

Checked on the Mac without running Hoglint: `ruff check`, `ruff format` and `ty check` pass on every
file above. Nothing was imported, built or run.

Phase 2:

| File | Function | Lines |
|---|---|---:|
| `src/link/rules/mod.rs` | `focus_modules`, `from_focus` | 160 |
| `src/link/rules/pass.rs` | `prepare_focused` | 60 |
| `src/link/rules/symbols.rs` | saved-page open with focus overlay | 90 |
| `src/link/rules/export.rs` | root filter (cut B) | 30 |
| `src/link/rules/entities.rs` | module filter (cut B) | 25 |
| `binding/src/evaluator.rs` | five entry points | 90 |
| `hoglint/core/subscriptions.py`, `hoglint/core/memo.py`, `hoglint/packs/django/pack.py`, `native_uses.py` | PackFocus (cut C) | 220 |
| `hoglint/focused/relations.py` | cut D relations | 350 |
| `tests/focused/test_focused.py` | index round trip, rolled listing, refresh cap, stale demotion, JSON shape, one end-to-end on the model repo | 250 |

## 11. Measurement harness (phase 2 runs it)

Scripts in `bench/focused/` on the scratch branch. All read the step 0 replay inputs read-only
and write under a fresh `$OUT`.

| Script | Brief item | What it does |
|---|---|---|
| `guard.sh` | all | takes the build machine's lock, checks 15 GB free for a build, 24 GB for a proof, 20 GB memory available, runs the command under `nice -n 19`, releases the lock |
| `replay.py` | 1, 4, 5 | per day, in replay order: for each event of `day1N-checks.tsv` (main arm rows give worktree, tree, commit, parent), sets the worktree's HEAD to the parent and its index to the event tree (`git read-tree`), runs `check --index --lines --json-out` with `HOGLINT_FOCUSED=1`, `HOGLINT_FOCUSED_TIMERS`, four threads, `python -B`. Each event holds the lock. The first event of the day builds the index (item 5: its wall and the sizes of `changes/v1.sqlite` and `focused/v1.sqlite` after it). With `--fresh-commit-facts` it removes the facts of the commit's staged blobs from the cache before each check, inside the lock window and outside the timer: a real commit's edited files are usually new to the cache, the seeded facts already hold them |
| `slips.py` | 3 | per event: focused exit and blocking staged-line rows against the main arm's `report.json` under `timed/<day>/<event>/main/`. Classes: equal, slip (full blocks, focused passes, or a blocking row missing), wrong block (focused blocks, full passes), each split by rule and by cause (deferred rule, stale warning, refresh cap, head-stale) |
| `mutations.py` | 3 | the 16 planted mutations of LOCALITY section 4 on the Dec 15 day-start tree, each as one commit on a fresh worktree: full hook (main engine) and focused hook on the same index tree; same classes as `slips.py` |
| `patch_cost.py` | 2 | synthetic commits of 10, 100 and 600 changed Python files on a Dec 15 tree, in two shapes: `body` (a comment appended: new blobs, same interfaces) and `interface` (a public function appended: new symbols and pages). Index built once at that tree, its cache copied for each run, three runs each; `patch_link`, `patch_index`, encoded producers and pages |
| `summarize.py` | 1-5 | tables: time per check against the model (1.5 to 2.5 s plus 0.1 to 0.5 s patch), per phase; patch cost by size; slips and wrong blocks with the 3/n bound; stale files, refreshed files and cap hits per check; first-run cost and index size |

## 12. Estimated time per focused check

Basis: own-writer hit phases of the Dec 18 phase split (22 checks), FOLDS rows, and
the patch law of the cost model. Replay path (with the 0.24 s bytecode compile of `python -B`).

| Phase | Low s | High s | Basis |
|---|---:|---:|---|
| outside + cli | 1.00 | 1.15 | phase-split outside 0.50 and cli 0.58 on own hits; unchanged |
| index_open + changes | 0.04 | 0.10 | 1 MB zlib JSON read, a 34k-entry dict compare (estimate) |
| analysis | 0.25 | 0.45 | phase-split analysis 0.45 (snapshot, discovery, native build); the rolled listing skips nothing in it |
| partial (round 1) | 0.25 | 0.55 | phase-split partial 0.84 on own hits, which link the commit plus its readers over up to 8 rounds; one round of 2 to 6 files (gitfacts p50 2, p90 6) |
| views | 0.20 | 0.25 | phase-split candidates 0.20 plus late 0.03; whole-repo restore in Rust, unchanged |
| refresh (typical) | 0.00 | 0.40 | 0 to 10 refreshed files: patch law low end 0.051 × n^0.9 (0.40 s at 10) |
| refresh (at the cap, 50) | 1.70 | 2.70 | 0.051 to 0.079 × 50^0.9, plus about 5 ms per unseen blob extracted (FOLDS pair 31: 180 extractions about 0.9 s) |
| packs | 0.01 | 0.03 | cut A: one `add_symbol_facts` call of about 1k models; cut C adds 0.1 to 0.4 s (estimate) |
| plan + labels | 0.05 | 0.15 | FOLDS rows 46, 48, 50, 51 scaled from 32k modules to `|L|` of 200 to 2,000; plan JSON as today |
| prepare + rules | 0.05 | 0.15 | 100 to 1,000 edges; FOLDS row 52 is 0.98 s for 1.8M edges |
| summary + report | 0.03 | 0.08 | a few hundred rows instead of 41k |
| patch_link | 0.10 | 0.25 | phase-split save 0.17 plus observe 0.03 on own hits |
| patch_index | 0.05 | 0.10 | 1 MB blob map rewrite and the commit's file rows |
| **Total, no refresh** | **2.03** | **3.26** | |
| **Total, typical refresh** | **2.03** | **3.66** | |
| **Total, refresh at the cap** | **3.73** | **5.96** | |

Against the model's assumption (1.5 to 2.5 s plus 0.1 to 0.5 s patch, the cost model's
"FOCUSED-INDEX, as modelled"): the estimate is about 0.5 s above it. The gap is the fixed part: process start, CLI and
analysis setup (1.25 to 1.6 s) and the whole-repo view restore (0.2 s). The developer path removes
the 0.24 s compile. The first build in phase 2 will show which of these estimates hold.

## 13. What I could not settle

1. **A root with readers left stale.** `delta_parts` has never published a selection that omits the
   changed files' readers. The next `focused_link` may hit `Miss` or `Damage` on `participants`,
   `late` or `used` consistency. The design falls back to a first run (counted). Only a run shows
   how often.
2. **The whole-repo view restore.** `install_views` and `patch_queries` read every file's view
   (`src/link/answer/views.rs:153-334`). I treat them as reused change-core work, as the brief
   allows `link_blobs` and `change_parts`. If they count as a whole-repository stage, the link
   needs lazy views, a Rust project of its own.
3. **Kinds without `SymbolFacts::new`.** The saved shard page and an overlay (9.2) should work, but
   the shard format may not take an overlay cheaply. The fallback is the full build (0.28 s),
   which the brief forbids; phase 2 should time it separately.
4. **Pack refinements on core edges before cut C.** Installs, app setup, autodiscovery and setting
   names set attrs on core import and dotted-path edges. Whether a served core rule reads one of
   them for a staged settings or app module is a static question I did not finish; the slip test
   answers it.
5. **Exit 3 on a config conflict outside `L`.** The full hook exits 3 for any label conflict it
   meets anywhere; the focused check meets only `L`'s. It may block (1 or 2) where the full hook
   exits 3. Rare; counted as a wrong block.
6. **Read set coverage.** `link.fetched()` lists the foreign files the producers loaded. I have not
   confirmed it lists files whose stored views (not facts) answered a resolution. Such a file is
   not refreshed; a row that names it warns at report time, so the gap shows as warnings, not as
   a wrong verdict.
9. **No Rust yet.** `Rules.focus_modules`, `Rules.focused`, `prepare_focused` and
   `Prepared.edges_judged` (9.1) do not exist, so the Python cannot run until phase 2 writes them.
   `FocusedEngine` passes `symbols=None`: until the first run stores the kind page
   (`Rules.symbol_page`), `from_focus` builds kinds over the whole link (item 3).
10. **Deferred rules' ledger lines are not judged.** A ledger problem on such a line (stale or
    grown) is not seen. The slip test counts it under "deferred".
11. **Refreshed files' unknowns** have no HEAD reference (only the commit's files get one), so they
    read as new. They are off the staged lines and never block, but they fill the focused JSON.
12. **Config errors while loading inputs** (`Runner.inputs`, before the index opens) go to the
    existing handler in `Commands.check`, which may run HEAD's tree. That is a whole-repository
    stage on a rare path; the focused path's own config errors (`FocusedCheck.config_error`) do
    not run HEAD.
13. **A fresh row whose first subject sits outside the commit** is counted twice in `IndexCounts.scan`
    (fresh, and the index's count of that file). Edge rules put the source module first, so I
    expect none; the equality diff in the slip test would show it.
7. **Concurrent patches.** Compare-and-swap through `Overlay.verify` and the sidecar's pairing
   digest is designed, not tested. Two worktrees committing in the same second lose one patch.
8. **Pressure eviction.** `reserve` deletes the oldest root that is not protected under the 500 MB
   cap (`answer_store.py:581-596`). The index root can go; the next check then runs a first run.

## 14. Phase 2 order

The build and the timed runs ran on one Linux machine, one job at a time under a lock, at `nice -n 19`.

1. Write the Rust of section 9 for cut A, then a first test file (`tests/focused/test_focused.py`).
2. Build (release, 4 jobs; 15 GB free needed), then run `tests/focused` and the change suite
   (`tests/model_repo/test_changes.py`) serially, to show nothing else moved.
3. Items 5 and 1: replay Dec 14, then Dec 15 (`bench/focused/replay.py`, one lock window per event; the first
   event is the first run). About 55 and 62 events at 3 to 6 s plus setup.
4. Item 3: `slips.py` over both days, then `mutations.py` (16 mutations, each a full hook of about 13 s and a
   focused hook, one lock window each).
5. Item 2: `patch_cost.py` (one first run, then 3 sizes, 2 shapes, 3 runs each); 600 files is near the
   patch law's cap.
6. `summarize.py`, then the report.

Disk per run directory: a change store of 0.3 to 0.5 GB, a sidecar under 0.1 GB, the fact database
shared, about 2 GB of worktrees per day.

## 15. Phase 2 changes

- Phase 2 change: no `prepare_focused`, `export_focused`, `entities_focused` or `symbol_page`. `Rules::from_focus` (`src/link/rules/mod.rs`) keeps the commit's source modules, and `Rules::candidates` then gives only their edges (`link.index.module_ids` per kind and module). So `prepare`, `judge`, cycle pairs and the touched-source reads judge only those edges, with no new entry point. Python calls `Rules.focus_modules(link, sources)` and `Rules.focused(link, plan, modules, sources)`, then the usual `prepare` (`hoglint/focused/evaluate.py`).
- Phase 2 change: the focus set (`src/link/rules/focus.rs`) is every graph module that is a dotted prefix of a name the source modules' edges read (origins, surface, via hops), plus each namespace directory's inside modules and one module below it, the hand-out owners of those modules, and the export modules that offer an origin the edges target. Taking every prefix, not only the longest, keeps `name_owner` and `namespace_paths` answering as over the whole graph.
- Phase 2 change: kinds still come from the full `SymbolFacts` build (item 3 of section 13): the saved kind page is not built. The `labels` timer holds that build. Cut A2 (section 16) builds the page.
- Phase 2 change: inventory rules (`classify`) defer: they compare a classification file with every identity a run sees.
- Phase 2 change: a focused check that raises counts `focused_error` and runs the full check, which gives the verdict (`FocusedCheck.run`). A prototype bug never reads as a block in the slip test.
- Phase 2 change: the build machine's lock is a file one holder creates exclusively and removes, as the other builders take it, not an `flock`. The harness worktrees have no checkout (`update-ref` HEAD, `read-tree` index), as the step 0 driver staged them. Each day starts from the step 0 seed: a full check of the first parent in a scratch cache, of which only the facts stay. Mutation and patch edits go into the index with `hash-object` and `update-index`.
- Phase 2 change: rules that read a pack field are no longer all deferred. A rule defers for pack shapes only when it needs a Django use shape to select (any read of `edge.shape`, `shape_detail`, `flow_shape` or `instance_write` other than `!= '<text>'`). A rule that only excludes a shape (`edge.shape != 'registered'`, as core-internals and facade-bypass do) is served: with no pack the edge has no shape, which differs only on the edges the pack marks. Rules that read refinement attrs (`edge.setting`, `app_setup`, `hook_callback`, `autodiscovered`) are served and listed in `lines.focus.pack_attr_gaps`, so the slip test can name that gap. This matches rows 1 and 4 of section 5.1, which the first test run showed the code did not follow (core-internals deferred).
- Phase 2 change: the first run turns off the stored-summary stand-in (`Commands.memo`), since only a live run records the root the index is built from.
- Phase 2 change (from a builder's calibration, Dec 19): a check on a restored copy of a cache waited about 6.8 s on I/O at flat CPU. So every timed run that follows a seed or a copy reads the copied files once inside its lock window and before its timer (`box.warm`: the whole cache before a day's first run and before the mutation and patch bases, the change store and the sidecar after each restore). Every phase records CPU (`time.process_time`, all threads) next to its wall (`PhaseTimers.cpu`, `cpu_timers` in the timer rows), so an I/O stall shows as wall far above CPU.

- Phase 2 change (mutation 16, Dec 19): row 28 no longer reads every rename as a delete plus an add. A stale ledger line whose rows sit at HEAD in a file the commit renames away (git's `-M`, `StagedLines.renamed_from`) is a move, as `LineReport.stale_split` calls it, and never blocks; the index's per-file counts at HEAD's blob stand in for HEAD's witness paths (`renamed_lines`). New findings still never count as moved: the full hook's move admission reads HEAD's couplings and core symbols, which the index does not keep. So a commit that renames a source file and has a finding, an uncovered dropped line or ledger growth that blocks goes to the full check (`FocusedCheck.moves_decide`, counted as `full_check`), which gives the verdict; the index is not patched then.
- Phase 2 change (follow-up to mutation 16, Dec 19): without a rename, the full hook still moves a new finding when its growth key did not grow, which happens when HEAD's ledger over-records another line of the key, or a line of the same source module with another target (retarget admission). Growth keys hold labels of the source module that only a full scan knows for every module, so the focused check reads a label-free superset: HEAD's ledger lines of the same rule whose identity columns in the growth key equal the finding's (`payers`). One of them counting more in HEAD's ledger than in the staged code (the focused scan, else the index's rows outside the commit, a stale file's rows counted as none) is necessary for the move, so such a commit goes to the full check. A staged ledger line that grows or uncovers a finding always goes there too: export admission reads every file's witnesses. Each hand-off is counted as `full_check` with its reason.
- Phase 2 change (Dec 19): a commit that stages a policy file other than the ledger and the exceptions file (the config, a file of its `extends` chain, a data file it names: the policy paths `Snapshots.policy_of` lists) goes to the full check before any link, counted as `full_check` "a staged policy file". Such a file can change a rule's identity, growth key or ledger columns, and the index's counts and HEAD's ledger are keyed by the old ones.
- Phase 2 change (mutation 13, Dec 20): a commit file with a call of a loader the packs watch through import aliases (`FactNeeds.watch_aliased`), written with an attribute chain as its first argument (`import_string(settings.X)`), sends the commit to the full check, counted as `full_check` "a call that loads what a setting names" with the files as `loader_files` (`hoglint/focused/loader_calls.py`, read in the packs phase from the commit files' `calls` and `imports` facts). The Django pack's setting-loads step makes such a call a `dotted-path` edge to what the setting's value names, which core-internals and every other served rule that reads dotted paths judge, and the focused check runs no pack: a new load slipped, and an edit of a file that holds one read the index's recorded rows of it as gone. The test resolves no name, so it is a superset of the step's. On PostHog master it matches 12 files, which about 0.7% of the commits of the 90 days to Dec 20 touch, and none of the readable Dec 14 and 15 replay events. Making the edge in the focused check instead needs the pack's reader over the focused link and the views of the setting value's target, which lazy views do not install: that is PackFocus (5.3). The setting-name refinement on the settings modules' own edges sets `edge.setting`, which only deferred rules read (request-path, wiring-watched).
- Phase 2 change (Dec 10 and Dec 11 wrong blocks, Dec 20): step 6 refreshes only stale files both trees hold, so a module the staged tree adds outside the commit after the index was built is not in the rolled tree. A commit file's import of it did not resolve, and rules with `on_unresolved = "finding"` (core-internals, facade-bypass, top-direction, prod-imports-test) blocked where the full hook resolves it and passes. Now the commit's absolute import targets, read before the first round (`FocusPrediction.import_names`), name such files: the module, a package of it, and `package.name` for a `from package import name` (the file's imported names, `scan_names`), then the files those import in turn (`stale_adds`). When any are named, the check starts again before the link (`Relist`, counted as `relist`), with them in the rolled listing at their staged blobs. They count as refreshed: linked, judged, patched into the index, within `REFRESH_CAP`. Relative imports are not in the prediction's import list, so a file only they name stays out; a blocking unresolved finding now reads its identity and witness surfaces for a stale module as an unknown reads its key (section 6.2), so such a row warns.
## 16. Cut A2: lazy views and the saved kind page

Cut A spent 1.4 s of every check in two whole-repository stages (RESULTS, Dec 19): views at
0.84 s and labels at 0.58 s. Cut A2 removes both. The verdict and the output stay byte for byte
the same. Nothing here is built or run yet.

### 16.1 What reads views on a focused check

The sparse link fills the tables of clean files from their views. A focused check reads:

- **The focus set** (`src/link/rules/focus.rs`). It reads the sources' edges and the hand-outs of
  the modules they read. To find the export modules that offer an origin, it scans the hand-outs
  of every module. That scan is the reason a check installed every view.
- **Symbol facts and kinds** (`SymbolFacts::new`, `kind_sets`, `src/link/rules/symbols.rs`). They
  read every inherit and decorate edge and every symbol. That is the `labels` stage.
- **Symbol conflicts** (`src/link/rules/conflicts.rs:139-175`). With two symbol assignments
  that set a field, they read every symbol.
- **The query directory** (`patch_queries`, `binding/src/answers/discovery.rs`). It read all
  1,024 query shards. Only pack queries ask it, and a focused check runs no pack.
- **Everything else** reads only views of the focus modules or of the commit's files: the edge
  judgment, `dst.exported` and `dst.door` (`env.rs`), `src.handout_zones`, `Offers::read`, the
  signature facts, the labels of the focus modules, and the run-level items, which keep commit
  paths only. The served primitives are edge, entrypoint and signature rules (section 5).

### 16.2 Lazy views

`install_focused` (`hoglint/focused/link.py`) installs views in up to three passes:

1. Pass A installs the modules of the commit's files and of the files the check linked.
2. `Link.focus_files` computes the focus over those modules. For a module not installed, it reads
   the hand-outs from the index (`HandOutStore`, tables `handouts` and `offers`). Pass B installs
   the files of the focus modules.
3. If the symbol page cannot serve this check (16.3), pass C installs every view. That check is
   then the check of cut A.

The evaluator computes the focus again over the installed link. It gets the same set: every
module the store named is now installed, and the store's rows match those views.

The hand-outs pair with the change-store root (`lazy.root`). A view changes only when its file is
in a check's selection, and that check's patch writes the file's hand-outs. A patch with no lazy
parts drops all of them. So the store never answers with older rows than the views.

The query shards are read only for the buckets of the dirty files (`partial=True`).

A check installs every view, as in cut A, when the config has two symbol assignments, or with
`HOGLINT_FOCUSED_LAZY=0`.

### 16.3 The saved kind page

The index keeps the page that `SymbolFacts::encode` writes (`symbols::page`), with two
companions:

- **owners**: the digest of the third-party bases, the class owners of each module, and each name
  that `base_names` asked `declared_class` about, with the answer and the owners it shaped;
- **links**: each base name with the classes that name it.

A check opens the page and makes again the rows of every owner of the selection's modules, before
and after: bases, decorators, frozen decorators, kinds. All other rows stay the page's. The patch
writes the merged page back (`Patch::page`).

That is exact while no row outside the selection depends on a changed row. `page::open` refuses
the page, and the check takes pass C, when:

- a class outside the selection inherits, at any depth, a class whose bases changed;
- a name in the selection changed whether it is a class, and an owner outside the selection asked;
- the third-party bases changed;
- a kind has no `subclass_of` and takes core declarations (its members could be any symbol).

The first focused check after a first run has no page. It installs every view, builds the facts
over the whole link with a trace, and its patch writes the page and all hand-outs (`bootstrap`).

The lazy parts carry the kinds digest. A `[kinds]` change drops them until the next bootstrap.
`HOGLINT_FOCUSED_PATCH=0` skips the whole patch, so a test can run both paths on one index.

### 16.4 Counts and timers

New counts: `lazy` (`lazy`, `bootstrap`, `full: <why>`, `off`), `view_files`,
`lazy_focus_modules`, `lazy_store_reads`, `page_rows`, `page_changed`, `hand_out_records`,
`symbol_page_written`. New phase: `patch_lazy`. It runs before the change store moves, so a lazy
part that fails leaves both stores as they were.

### 16.5 Estimated time per check (estimates, not measured)

| Phase | Cut A, measured p50 (s) | Cut A2, estimate (s) | Basis |
|---|---:|---:|---|
| views | 0.84 | 0.25 to 0.45 | Shard reads follow the buckets of the installed files: 200 files touch about 18% of the 1,024 shards, 2,000 touch about 86%. Decoding follows the files. Query shards: dirty buckets only |
| labels | 0.58 | 0.05 to 0.15 | RESULTS: the 0.58 s is the full `SymbolFacts` kind build. The page opens as `Journal::derive` opens journal page 3; rows made again are the selection's classes only |
| packs | 0.10 | 0.04 to 0.08 | The freeze indexes the installed edges only (FOLDS row 24: edge indexes 0.24 s at full size) |
| analysis, index_open, cli, changes | 1.06 | 1.06 | Unchanged |
| patch | 0.17 | 0.18 to 0.35 | Plus `patch_lazy`: the page is encoded again only when a row changed, from every block of the page |
| **Wall to verdict** | **3.24** | **2.1 to 2.6** | |

A bootstrap check costs what a cut A check costs, plus the traced build and the full page and
hand-out write: 0.3 to 1.0 s more, once per index. A refused page costs passes A and B on top of
a cut A check: 0.1 to 0.2 s more.

### 16.6 What is not proven exact

- Edge ids and witness numbers differ from a check that installs every view. Their order stays
  the same. No output field I read carries them (`fingerprint`, `finding_rows`), and the tests
  compare the whole JSON.
- The interner gives strings other ids. The change core already differs from a cold link in the
  same way.
- The query directory holds the dirty files' rows only. A cut C pack query needs every shard.
- Many focus modules still touch most view shards. Only the decoding then shrinks.

### 16.7 Tests and phase 2 commands

`tests/focused/test_lazy.py` runs each case twice on one index: the whole path
(`HOGLINT_FOCUSED_LAZY=0`, no patch), then the lazy path. Exit, text and JSON must be equal. Cases:
a plain commit, a commit file at the index's blob, a stale file nothing reads, a refreshed file
the commit imports, a class the commit adds and drops (the page is written and read again), and a
base class whose bases change under a child (pass C, then the page that check wrote). Rust unit
tests in `src/link/rules/symbols/page.rs` cover `within`, the descendant refusal and the merged
page.

On the build machine, each under the lock (`$NATIVE` is the build's output):

```sh
bash bench/focused/guard.sh build bash bench/focused/build.sh   # release build, clippy, cargo test --lib rules
export PYTHONPATH=$PWD HOGLINT_REQUIRE_NATIVE=1 HOGLINT_NATIVE_DIR=$NATIVE/python \
  HOGLINT_FACTS_BIN=$NATIVE/release/hoglint-facts
bash bench/focused/guard.sh proof python -m pytest -p no:xdist tests/focused
bash bench/focused/guard.sh proof python -m pytest -p no:xdist tests/model_repo/test_changes.py \
  tests/rules/test_stores.py tests/model_repo/test_hook_lines.py tests/native/test_evaluator.py tests/native/test_offers.py
cargo fmt --all --check
```

Then the Dec 14 and Dec 15 replays of section 14, and same-minute pairs with
`HOGLINT_FOCUSED_LAZY=0` and `=1` on one index.
