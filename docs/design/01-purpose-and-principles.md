# 1. What Hoglint is for, and its fixed principles

> Design record by topic, compiled Nov 11, 2026, from the decision log and the research.
> Current as of Dec 21, 2026. Principle 6's exception for the commit hook's quick check (D267) is the latest change.

## As it stands

- Hoglint is one boundary linter for a large Python and Django monorepo; the PostHog monorepo is its case study.
- There it is built to replace five tools: tach, the import-linter contracts, the product lint's isolation checks, the crossings scanner and Django-booting invariant tests.
- It carries the safety of PostHog's Isolated test skip: a product may skip other products' suites only when no coupling is missed.
- Ledger lines and exceptions decide only whether a finding blocks; they never remove an edge from the graph or its views.
- Unknown is never clean: a parse failure, an unresolved name or an exhausted budget is a stored obligation, and an incomplete run exits 2.
- A cache problem only costs time: keys come from the bytes read, a miss is never an error, a corrupt store is moved aside.
- Core names no framework or company: Django and PostHog live in packs, and the engine's word for a public surface is `export`.
- Every run is exact: a reused answer must equal a full run, and an oracle must prove it. The one exception is the commit hook's quick check, which defers some rules to the push and lets stale evidence warn; the push and CI stay exact.
- One native engine builds the graph and judges every rule, and a change names every row it moves.
- The seam rule: Python hands Rust the config and the snapshot once and gets back the rows it prints; judging is a pure function of its inputs, and the shell does the I/O around it.
- The principles below are numbered as `AGENTS.md` numbers them, and each there says how it is checked (D222).
- Decided, not built: `hoglint impact`, one graph of what a change reaches, for other tools to read.

## Decided

**Purpose.**
Hoglint is one boundary linter for a large Python and Django monorepo.
Its case study is the PostHog monorepo.
There it replaces five tools: tach, the boundary contracts of import-linter, the isolation checks in `hogli product:lint`, the crossings scanner, and repo invariants that boot Django.
- A real build, under the name Hoglint (owner, Nov 4).
- tach and import-linter are not kept as a base.
  Their outputs served only as parity oracles while Hoglint ran in shadow (owner, Nov 5).
  The tool that ran them side by side, `bin/parity`, is gone: PostHog no longer has their configs (D170, Dec 7).
- Hoglint can still write tach's module map JSON, so tools that read it keep working until they switch.
- A later `hoglint impact` command is to give other tools one graph of what a change reaches, in place of several partial graphs (owner, in principle, Nov 9).

**The root: the linter carries the safety of the test skip.**
PostHog lets a product on its "Isolated" rung skip other products' test suites when only that product changes.
That skip is sound only if no coupling is missed.
The owner decided on Nov 4 that the linter carries this safety; the whole test-skip doctrine depends on it.
This is the root of most other decisions.
A more lenient test selector does not give this guarantee.
The seven principles below serve it; it has no number of its own, so the numbers match `AGENTS.md` and the citations in the decision log, the topic pages and the tests (D222).

**Principle 1: nothing deletes an edge.**
Ledger lines and exceptions decide whether a finding blocks.
They never remove an edge from any view.
An accepted edge still shows in reach, cycle and impact witnesses.
- Written into the data model (architect, Nov 4).
- Owner, Nov 9, as part of the Isolated recommendations.

**Principle 2: unknown is never clean.**
- Parse failures, unresolved names, unsupported forms and exhausted budgets are stored obligations with a stable identity.
  Rules that depend on absence read them as unknown (D8).
- Selectors use three-valued logic.
  A field outside its declared domain is a known `none`, not unknown (review blocker 1, agreed Nov 9).
- An incomplete run exits 2.
  An empty findings list with an incomplete rule is exit 2, never 0.
- Later applications: an unreadable source always blocks (D32 amended); a column the evaluator lacks is an error, not an empty answer (D43, D54); an unreadable `__all__` leaves a marker (N3b review).

**Principle 3: a cache problem is never a wrong answer and never a failed run.**
It may only cost time (D28).
- Keys come from the bytes actually read.
- A miss is never an error.
- A corrupt store is moved aside.
- Every later cache rule cites it: the summary store (phase 4a), the Django pack cache (phase 4b), damaged record rows (N6 review).

**Principle 4: core holds no framework or company name.**
- Code splits into the `hoglint` core (no Django, no PostHog), the Django pack, and the PostHog preset.
  Hoglint itself enforces that direction (architect, Nov 4, after the generality spike).
- Django shapes (lock, write, DRF) moved out of core into the Django pack (review blocker 5).
- The fact format (owner, Nov 9): neutral use positions in core, Django shapes in the pack, language-qualified ids, a schema hash in the ledger, run-local edge ids.
- Checked in the code on Nov 9: no Django or PostHog names in the extractor or core.
- A test holds it since Dec 14 (D222): `tests/core/test_packs.py` fails when core imports a pack, when the crate outside `src/link/packs/` uses a Rust pack, or when a core file names PostHog, Django, Celery, Temporal or "facade", comments and test data included.
- A pack's Rust part lives under `src/link/packs/<name>/` with its binding entry; the crate outside `src/link/packs/` names no framework.
  A pack written in Python needs no crate change; a Rust pack needs a crate change and a wheel release.
- "Facade" is PostHog's word.
  The engine's word is `export` (D48).

**Principle 5: one engine; every changed row is named.**
The native engine builds the graph and judges every rule (owner, Nov 13: the Python engine is retired, the graph build first, then the rule judgment).
Python words what the engine judged and holds the rule metadata.
A change keeps every row of the ten parity tables and every stored message, or names each one it changes: against the model repository's stored rows, tables and messages, the stored runs of the hand-written rule cases and of a sample of generated configs, the slot table test, and the real-size compare with a base.
See `05-engine.md`.

**Principle 6: every run is exact.**
A cached or reused answer must equal a full run.
D5 (the whole repo every run) is the current form.
Any reuse must keep this property and prove it with an oracle (D59 point 3, D61).
- The one exception is the commit hook's quick check (owner, Dec 19; D267).
  It judges the commit's files against an index that may be outdated, defers the rules it cannot judge from those files to the push, and lets evidence from a stale index entry warn, never block.
  So it may miss a block, which the push and CI catch; a block the full check would not give is a bug (D60).
  The owner: "'the agent learns about those findings only at push' this is totally fine, if we speed up things in turn", and of the index, "even with the danger it's outdated or imprecise".
- The push (`compare`) and CI stay exact, and so does every full check the quick check sends (D273).

**Principle 7: the seam rule, a functional core in an imperative shell.**
Python hands Rust the config and the snapshot once and gets back rows it prints.
A call per row, or an object per row that nobody prints, is the defect to look for (D47 revised; see `05-engine.md`).
- Judging is a pure function of the snapshot, the config and the facts (D223).
  The link, the rules, `compare.py`, `lines.py`, `watched.py`, `closure.py` and `selectors.py` read no file, run no process, read no environment or clock and print nothing; `tests/core/test_pure_core.py` holds it.
  The shell (`cli.py`, `hook.py`, the stores) does the I/O before and after; a date decides only at report time, from the stored review dates.
- The known exception: providers, which the shell opens through `RuleInputs.capture` before judgment (D40), and which run their own code against the installed environment.
  The research's list of inputs that can bypass the snapshot (the environment, Django settings, files outside the index, the owners files; `docs/research/engine-prior-art.md`) names them: they reach a run's keys through the files a provider declares, not through purity.

## Why

- The test skip needs a static check that does not miss couplings.
- Five tools meant five configs and several debt lists.
  The Django-booting checks cost about 4.5 minutes per main-branch CI run.
  The debt lists grew (tach `depends_on` from 163 to 600 edges between May and October 2026; crossings from 856 to 987 in six weeks).
  The scanners of the time missed couplings.
- Unknown as data: bugs 1 to 6 in the first engine read unknown as clean.
  In the prior art, semgrep reported findings in files that failed to parse as "fixed".
- The cache rule: one cache per machine serves every worktree, so its failure modes must degrade to a recompute.
  An adversarial review showed that one editor save could poison a machine-wide entry.
- No framework names in core: the owner did not want Hoglint coupled to PostHog's shape; not every repo has a `products/` folder.
  The generality spike on Sentry, Saleor and Zulip showed that a built-in package, zone and level model failed there.

## Considered and rejected

| Idea | Why rejected | Who, when | Source |
|---|---|---|---|
| Fork tach | Only about 2,000 lines of tach's Rust would be used; every wanted capability needs a whole-program index tach lacks; one maintainer | Owner, Nov 4 | `docs/research/tach-fork.md` |
| Build on ty's language server or ruff's import graph | Explored on Nov 3; a detector on ty looked like a narrow investigation, not the start of a linter | Owner, Nov 3 | not published |
| Keep tach and import-linter as a base | Both can be dropped completely | Owner, Nov 5 | not published |
| A built-in package, zone and level model | Failed on Saleor, Zulip and Sentry | Agreed by exclusion, Nov 9 | `docs/research/generality.md` |
| Unknown counts as clean, or `ignore` for unresolved | Breaks the test skip's safety | Architect, Nov 4 | `docs/research/data-model.md` |
| Keep this page's own numbering (the test skip as principle 1) | `AGENTS.md`, the decision log, `06-fact-cache-and-summaries.md` and the tests cite principles by the other numbering, so "principle 4" meant two things | Owner, Dec 14 (D222) | `docs/history/decision-log-3.md` |
| Hold principle 4 by reading the code at review time only | It drifted: by Dec 14, about twenty comments, a test fixture, a shipped help page and one error message in core named PostHog, Django, Temporal, Celery or "facade" | Owner, Dec 14 (D222) | `docs/history/decision-log-3.md` |

## What would change the answer

- The doctrine itself.
  If the Isolated test skip were dropped, or moved to a runtime proof, coverage and level rules could advise instead of block.
- A second repo that uses Hoglint with no `products/` folder tests principle 4.
  Configs for Sentry, Saleor and Zulip exist in `docs/research/generality.md`.


## Sources

`docs/research/data-model.md` (sections 8, 9, 16, 19); `docs/history/decision-log.md` (D5, D8, D28); `docs/history/decision-log-2.md` (D32, D43); `docs/history/decision-log-3.md` (D48, D54, D59, D61, D267, D273); `docs/research/adversarial-reviews.md`; `docs/research/tach-fork.md`; `docs/research/generality.md`; not published (the plan, the design page, the owner's messages).
