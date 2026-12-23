# 5. The engine: Rust link, Python shell, packs

> Design record by topic, compiled Nov 11, 2026, from the decision log and the research.
> Current as of Dec 11, 2026.

## As it stands

- Hoglint is a thin Python shell over one PyO3 extension; Rust extracts facts, links the graph and judges every rule.
- Python runs the command line, config, git, ledger, run summaries, `compare` and output, and words each row the engine judged.
- A rule, label or selector change is written once, in Rust: rule judgment, edge values, module and symbol labels, entity-selector evaluation and the label glob dialect (D168).
- Python asks Rust for every label answer and words it: `explain`'s sources, conflict messages, owners at report time (a link-free labeler of paths) and entity selection (layout files, a level's `select`, the watched covers).
- Python still runs the providers (`ProviderRunner`) and hands their values over; Rust settles them.
- The seam rule: Python hands Rust the config and the snapshot once and gets back the rows it prints.
- There is one engine: `--engine native` stays accepted for an older base's scan, and any other engine name is refused.
- Stored rows, tables and messages of the model repository, stored rule runs and the real-size compare stand in for a second engine.
- Every pack ships in the wheel under `hoglint/packs/`, and a config loads one only by `extends = ["hoglint:<name>"]`; core imports none.
- The PostHog pack, `drives` included, and most Django producers stay Python; `django.uses` runs in Rust.
- Hoglint keeps the Python that runs it apart from the project's Python, as mypy and pyright do (D232).
  The project's Python is `[discovery] python`, else `$VIRTUAL_ENV` when set, else `<repo>/.venv` when it is a venv that git does not track, else the interpreter Hoglint runs in.
  `[discovery] python` is trusted as `[engine] install` and plugin modules are; Hoglint runs no interpreter the tree holds unless the config names it.
  The third-party sources, the builtin names, the framework digest of the summary key, the distributions a provider imports and a pinned base engine all come from it.
  So `uvx --from hoglint==<pin> hoglint check` reads the project's Django as a run inside the project's venv does.

## Decided (current form)

**Shape: a thin Python shell over one PyO3 extension; Rust does the per-row work** (architect, D47 revised, Nov 10).
- Rust: facts, the link (name resolution, class ancestry, core edges), the rule evaluator, labels, `django.uses`, and the contract-surface analysis (D39, N1, D49, D62).
- Python: the CLI, config, git calls, the ledger, the run summary, `compare`, output, plugin readers, and Python producers (`drives`, most Django producers) (D47 revised, D49).
- TOML holds the policy (D39).
- **The seam rule:** Python hands Rust the config and the snapshot once, and gets back rows it prints.
  A call per row, or a row turned into an object nobody prints, is the defect to look for.
- The bridge is in-process PyO3: pure core crates plus a thin binding crate, maturin, abi3 cp312 wheels and a `.pyi` stub (D2).
  The layout matches an existing PostHog PyO3 package (owner, Nov 9).

**One engine** (owner, Nov 13).
The native engine builds the graph: core producers, name resolution, class ancestry, what a surface hands out, the pack queries, `django.uses`.
The Python graph build that did the same is retired; `--engine native` is still accepted, because a newer `compare` passes it to an older base's scan, and any other engine name is refused.
- **The native evaluator alone judges every rule** (Nov 13).
  The Python rule classes no longer judge a row again, at run time or on a ledger write; the ledger-write confirm (D50, D55) is gone with them.
  A rule, label or selector change is written once, in Rust (D168).
- **Python words what the evaluator judged and holds the metadata** (D51, D53).
  The evaluator gives each row what its message names: the identity, the two ends' names, the edge's label and the refs the judgment read as unknown.
  Python keeps each rule type's class (its metadata, its plan, its messages and remedies), the wording of a label set two ways and of `explain`'s sources (from the parts and sources Rust gives), and the steps with no Rust twin: a layout rule's file and registry checks, the coverage adapter, a cycle rule's strongly connected parts, levels, stale names, the classification compare.
  `explain edge:`, the couplings a rename scope keeps and `explain`'s label values come from the evaluator too.
  A graph that is not linked natively gets no rule context; hand-built test graphs are loaded into a native link first.
- **What stands in for the comparison of the two engines:**
  - the model repository's stored result: its reviewed rows (`tests/model_repo/expected.toml`), the row count and digest of each of the ten tables (`tests/model_repo/tables.toml`) and every message and reason (`tests/model_repo/messages.toml`), checked by `bin/model-repo` and the suite;
  - what `explain` says on the model repository, held to the run it explains (`tests/model_repo/test_explain.py`): every label it prints is the value the evaluator holds; for every rule judged per destination and every edge, the truths `explain edge:` prints give a row exactly where the run has one, and each finding's identity is what the evaluator reads again at its edge; a reach or cycle finding is a path `explain edge:` reads as selected; a small stored sample (`tests/model_repo/explained.txt`) holds the wording;
  - the stored runs of the hand-written rule cases (`tests/native/stored_rows.json`), written while both engines still agreed on them, and of one generated config per rule mode, picked by hand (`tests/native/generated_runs.jsonl`);
  - relations between sibling rules on the evaluator alone (`tests/native/test_rule_relations.py`), and the tables `tests/rules/judgment.txt`, `connectives.txt` and `missing_side.txt`, each read by a Rust test;
  - hand-written label tests (`tests/rules/test_labels.py`, `tests/rules/test_kinds.py`, `tests/rules/test_selectors.py`): path assigns, conflicts, namespace labels, kinds, `door`, the hand-out zones, registries, providers, set groups and selector operators with unknown values, each with its expected value written by hand;
  - the rule tests on hand-built graphs, the slot table test, the generated exactly-once test, and the producer and pack tests, which link hand-written records in the native engine and assert stored rows;
  - `bin/prove --real <snapshot> --base <rev>`: every row of the ten tables of the head against a base build at real size, the moved rows written out.
- **What these cannot show:** a stored value holds the engine to its own earlier output, so an error the engine always had stays (the reason D7 amended kept an oracle).
  A relation holds wherever an error is the same in every sibling rule, so an atom read wrong everywhere is seen only where a stored value reads it.

**Labels, label globs and entity selectors are written once, in Rust** (the owner, Dec 7, D168; replaces D157).
The Python labeler, entity-selector evaluation and the label glob dialect are deleted, and with them the labeler twin test.
Rust settles provider values, words each label set two ways as parts and sources, gives `explain` each value with its source, and answers entity truths and identities at the entities Python names.
Owners at report time read a link-free labeler of paths (`PathLabels`), one module at a time, so D12 holds.
What the twin test checked now rests on hand-written label tests and the stored outputs above.
The coverage globs and inputs of `hoglint/globs.py` speak the same capture dialect; `tests/rules/glob_dialect.txt` holds its answers, and the tests of both sides read it (Dec 8 review, wave 2, S8). A brace that is no capture name (`{a,b}`, `{9x}`, `{}`) is refused on both sides; the label globs used to capture it under that name.

**The judged rules and the coverage rules' edge covers share one pass over the edges** (the build agent, Dec 7, D181, D182).
Python hands the evaluator the rules a run is about to run once (`Rules.prepare`); each edge they read is read once, its source and per role its destinations, and judged by every rule and cover that reads it. Each rule's rows and each cover's kept destinations keep their own order, so no row moves.

**The Django use shapes live in Rust only** (the owner, Dec 7, D169, under D168).
The link words the failure of a file it cannot read (`Staged.failed()` gives each file's text, in Python's `ExceptionClass: message` form), so the Python twin `OrmShapes` and its tests went; `hoglint/packs/django/shapes.py` keeps only the names the link reads.

**The project's Python is not the one Hoglint runs in** (the owner, Dec 11, D232).
- One lookup per command (`hoglint/project_python.py`), on first use: `HOGLINT_PROJECT_PYTHON`, which an engine sets for the processes it starts, else `[discovery] python` of the config the command loads (a command that loads only a commit's config, such as `warm-base`, `scan` or `summary key`, reads the head config's first) (relative to the repo root, or absolute; anything but an existing file is a config error), else `$VIRTUAL_ENV` when set (made absolute from the working directory), else `<repo>/.venv` when it holds `pyvenv.cfg` or `bin/python`, else the running interpreter.
  A set `$VIRTUAL_ENV`, or a `.venv` with `pyvenv.cfg`, whose `bin/python` is missing or a dangling link is an EngineError (exit 3), never a silent fall-through to another environment.
- Trust: a `<repo>/.venv` that git tracks in any form (the entry itself, as a link, a file or a submodule, or a path under it; the working tree's listing, one `git status` per process), or that is a link into the repo's own tree, is never run, since a clone would run what a commit put there; the run reads the running interpreter's environment and its messages say why. `[discovery] python` is an explicit opt-in, trusted as `[engine] install` and plugin modules are.
  A base engine runs on a base checkout, a temp tree with no `.venv`, where a relative `[discovery] python` names another file; the variable keeps it on the head's project.
- Under `uv run --with`, `VIRTUAL_ENV` names uv's overlay of the tool, which holds no project packages: the run reports the externals missing and exits 2, never a wrong clean answer. The hooks set `VIRTUAL_ENV` themselves, and flox sets it wherever it sets `UV_PROJECT_ENVIRONMENT`.
- When the project's Python is the running one (CI, a hook inside the venv), nothing extra runs. Otherwise one subprocess asks it for its site-packages, its version, its builtin names and its `sys.path`, kept for the command; the locations of editable `[discovery] external` installs come in one more question when there are any. Each answer goes to a temp file the question names, never stdout, where a banner or a printing `.pth` would land; a question gets 10 s.
- From the project's Python (`ProjectPython.purelib`, the one accessor of its site-packages): the third-party sources, the framework part of the summary key, `config:missing-external` and its message, the link's builtins, the pack memo's key, `{python}` in `[engine] install` and the interpreter of a pinned base engine.
- The framework part's formula stays as every published engine computes it: `compare` and `hook warm` look a base summary up under the head's framework part, and a pinned older engine stores it under its own. The builtin names therefore key only the pack memo, not the summary key, as before D232. A stored summary records a digest of them (`builtins` in its envelope section), and the store reads one of other names as a miss; one of an older engine records none and is read as before.
- From the running interpreter: the answer stores' and the migration summaries' keys, which name the code that computed them; a source checkout's base engine, whose native module is built for it.
- A provider or coverage adapter that declares `distributions` imports them from the project's environment: its `sys.path` entries go after this process's own, so Hoglint's dependencies keep precedence, and only when both are the same minor version; otherwise the provider fails, as one whose distribution is missing does. Each declared distribution itself is imported from where the project's own import system finds it (an editable install through a meta-path finder too), even when Hoglint's environment holds one, so the copy that runs is the one the framework digest hashes.
- A pinned base engine is installed with its dependencies, per version of the project's Python, and run with the install as a site directory, so the project's environment need not hold Hoglint's dependencies (`docs/design/11-repo-and-packaging.md`).
- `LockPin.running` reads the distribution next to the running package, so a stale Hoglint in the project's venv is never taken for the running one.

**What was ported, in order.**
Each phase landed with zero delta unless a delta is named.

| Phase | Moved | Commits, date |
|---|---|---|
| 3, 3b, 3c, 3d | Native link prototype, fact database, typed pack reader and sink (packs refine core edges, never copy them), label sets | Nov 9-10 (D16-D30) |
| 4a, 4b, 4c | Commit path: one captured tree, declared side inputs, summary keyed by input set; D40, D41 | 2e9fadc662d, e9f4830295c, b736d282928 (D33-D41) |
| N1 | Labels and per-edge judging in Rust; grouping and the read audit deleted | b10fc74cf04, Nov 10 |
| N1b, N2, N2b, N2c | All rule types in the evaluator; fixes D43-D55 | up to 2ac1c21e243, Nov 10 |
| N3a | `django.uses` as a Rust producer | ad83640b66e, Nov 10 |
| N4a, N5a, N6 | Findings as a table; pack records released per step; record compression | up to 461ef834c48, Nov 10-11 (D56-D58) |
| N3b | Facade facts into the engine (see `09-contract-surfaces.md`) | 7f26c49 to 4719fd5, Nov 11, in the Hoglint repo (D62-D64) |

**The pack API, and where PostHog's parts live** (D49; "Every pack in the wheel", owner, Nov 17):
- All Rust and every pack live in the Hoglint repo and ship as one abi3 wheel.
  The consuming monorepo pins the wheel and holds config, ledger and exceptions, and no Hoglint Python.
- A pack is a directory of `hoglint/packs/` with its `pack.toml` (vocabulary, sections).
  A config loads it only by naming it, with `extends = ["hoglint:<name>"]`; that reads the `pack.toml` and imports the pack's module.
  Core (the rest of `hoglint/`) imports no pack; a test holds it.
- `drives` (1,180 lines; PostHog's query-runner dispatch) stays a Python producer (owner, Nov 10), in the PostHog pack, `hoglint/packs/posthog/` (owner, Nov 17).
- The pack API must be stable enough for a version pin.
  It is not published as a public surface (D31 dropped).
- `PackSink` takes new edges, refinements by edge handle, symbol facts and producer failures.
  Two refiners that disagree on a field are a producer failure (D22).
- A failed step makes every rule that reads a kind it makes or refines incomplete.
  A pack that fails as a whole (it raises outside a step, or a policy file is missing) marks the kinds it makes (`edge_kinds`) and the core kinds it refines (`refined_kinds`): a rule that reads a refined kind would otherwise judge the edges without the pack's fields, such as a settings key, and give rows, not unknowns (D165).

## Why

- The resolver in Rust ran 10x faster than in Python on one thread (5.0 s to 0.42-0.57 s).
- Starting the shell costs 0.06-0.10 s (measured at b10fc74cf04, three runs).
  A binary would save about 0.1 s.
  tach has the same shape (a Python CLI over an abi3 PyO3 extension) and checked the PostHog repo in 2.3 s wall.
- The cost was Python work per row and Python copies of data, not Python being present.
- `drives` in Python: coarse native queries gave no gain (83 lines of Rust, 24,000 calls removed).
  A port would put PostHog logic into Rust and make each of its changes a release.
- The old scanner gained about three new static-Python reads a month since August 2026.
  In a Rust-only pack, each would be a release.
- Packs refine, never copy: copy detection on six fields let independent edges pass as copies, and a hand-kept field list is a trap in a public API.

## Considered and rejected

| Idea | Why rejected | Who, when | Source |
|---|---|---|---|
| Rust facts plus a Python rule layer, in a subprocess writing JSONL | Python per row cost about 19 s CPU and 12.5 M objects | Architect default Nov 4; replaced Nov 9 | `docs/research/data-model-2.md`; `docs/research/engine-synthesis.md` |
| A cleaned Python engine (12-20 s) | Pre-commit stays a full run, so too slow | Engine round, Nov 9 | `docs/research/engine-synthesis.md` |
| Persistent queries across runs (option C3) | Untracked reads and 82 order-dependent cycle results break it; costlier | Adversarial review and second opinion, Nov 9 | `docs/research/engine-adversarial-reviews.md`; `docs/research/second-opinion-adjudication.md` |
| Make the Python layer cheaper (D29, D30, D38) | D29 saved about 10 % where the profile promised 45-50 % | Architect, stopped by D39, Nov 10 | `docs/history/decision-log-2.md` |
| One Rust binary, Python plugins in a child process (D47, first version) | A preference stated as a requirement; about 0.1 s gain | Architect withdrew it, Nov 10 | `docs/history/decision-log-2.md` |
| Publish a polished Python pack API (D31) | Packs became built-in or a monorepo plugin | Architect, Nov 10 | `docs/history/decision-log-2.md` |
| The PostHog pack as a built-in Rust module in the Hoglint repo | D47 revised removed the reason | Architect; owner, Nov 10 | `docs/history/decision-log-2.md` |
| The PostHog pack as the monorepo's own plugin, loaded by `[discovery] plugins` ("The PostHog pack's home", Nov 10) | Packs in two places, loaded two ways. The engine id and the base pin cover a pack in the wheel, and the monorepo needs no repo root on `sys.path` | Owner, Nov 17 | not published |
| Port `drives` to Rust | See Why | Architect, D49 | `docs/history/decision-log-3.md` |
| `mentions_many` for installs and signals | 0.43 to 0.42 s, inside the noise | N3a build; skipped | not published |
| A two-row compatibility view for pack copies | The parity tooling already names every delta | Architect, D22 | `docs/history/decision-log-2.md` |
| Keep the Python rule classes as a second judge inside every native run (D27, D42, D50, D55) | By the record it never caught a real difference at run time or on a ledger write; it made every rule change get written twice and cost a ledger write about 5 s. The stored runs, the relations test and the judgment tables stand in for the test-time comparison | Architect, on the owner's delegation, Nov 13 | not published |
| Delete the Python resolver at adoption (D7, original) | Ten equal tables cannot show an error that both engines share. Reversed on Nov 13: the owner retired the Python graph build, with the stored tables above in its place | Architect, D7 amended | `docs/history/decision-log-2.md` |
| A hook that runs `uv sync` when the venv holds another Hoglint than `uv.lock` pins | A hook that changes the developer's environment is a surprise, slow and can fail halfway; agents do not run `uv sync` when told either | Owner, Dec 11 (D232) | `docs/history/decision-log-3.md` |
| Run whatever Hoglint version is installed | A stale or newer engine would judge a tree it was not made for, which D192 refuses | Owner, Dec 11 (D232) | `docs/history/decision-log-3.md` |
| A Hoglint version field in `hoglint.toml` | `uv.lock` already pins it and `[engine] lock` points there; two pins can disagree | Owner, Dec 11 (D232) | `docs/history/decision-log-3.md` |
| Keep the Python twin of labels and entity selectors (D157) | Every label change was written twice, and owners at report time now have a link-free native path; replaced by D168 | Owner, Dec 7 (D168) | `docs/history/decision-log-3.md` |

## What would change the answer

- A rate of new patterns far above about three a month, or a need to run without Python, would reopen a single binary.
- A profile that shows a remaining Python producer worth a port.
  The other Django producers stay Python until then.

## Open

- **A contradiction in the notes, settled.**
  `docs/research/native-engine-design.md` sections 4 and 9 move the PostHog pack into the Hoglint repo.
  The decision of Nov 10 ("The PostHog pack's home") reversed that.
  On Nov 17 the owner put the pack back in the Hoglint repo, as Python (`hoglint/packs/posthog/`).
- The PostHog preset lives in the monorepo; the copy left here is the model repository's test data (D15, D144).
- One snapshot object per run, to replace process-wide registries (`WorktreeStatus.taken`, `WorktreeListing.taken`).
- Module-level sequences on demand: not built, because it changes the `limit-12` sites a run reports; it comes with the goal-directed hook's demand model.
- Proposals not yet decided by measurement: facade facts as a generic engine analysis for any repo (partly done in N3b); the PostHog pack's name lists moved into a `[posthog]` config section.

## Sources

`docs/history/decision-log.md` (D1, D2, D7 original); `docs/history/decision-log-2.md` (D7 amended, D22, D29-D31, D38, D39, D42, D47, "The PostHog pack's home"); `docs/history/decision-log-3.md` (D49, D62-D64, D157, D168); `docs/research/native-engine-design.md`; `docs/research/engine-synthesis.md`; `docs/research/spike-n3.md`; `docs/research/data-model-2.md`; not published (the progress log; "Every pack in the wheel", Nov 17).

## Inputs and identities across a check (D253, D254)

**Decided.** Capture run inputs before judging. Apply pack outputs in plan order and freeze the link. Queries own temporary names. Identify a row by the producer and local position that made it and verify its digest.

**Why.** All judgments must see the same inputs even when a provider reads a file or a query asks about a name the graph never contained.

**Considered and rejected.** Keeping temporary names on the graph makes later calls depend on earlier ones. A global row number can refer to a different producer after a single insertion.
