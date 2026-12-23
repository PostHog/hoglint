# Hoglint design record, by topic

> The design record of Hoglint, sorted by topic, compiled Nov 11, 2026.
> Current as of Dec 21, 2026. The chronological history is in `docs/history/`; the studies behind it are in `docs/research/`.

## As it stands

- Hoglint is a boundary linter for large Python and Django monorepos, built at PostHog for its own monorepo.
- A Rust engine reads every Python file, links one graph of couplings and judges it against rules written in TOML.
- Existing findings sit in a generated ledger, so a rule blocks new debt from its first day while the old debt waits.
- What Hoglint cannot read is never clean: it is a stored obligation, and an incomplete run exits 2.
- Levels say whether a product's test skip is sound; `hoglint watched` gives a test selector each product's watched files.
- `check --index --lines` serves a pre-commit hook as a quick check against a stored index of the repository, `compare` judges a push or a pull request against its base, and `--json` gives CI every row.

Hoglint is a boundary linter for large Python and Django monorepos, built at PostHog.
Its design was worked out from Nov 3, 2026 on, by its owner and an architect (an AI agent), with many reviews, spikes and second opinions.
Everything was logged as it happened.
That log is complete but chronological, and decisions were revised in place.
These pages sort it by topic.

Each topic page opens with an "As it stands" block: what is true today, in plain words, with no decision numbers and no history.
Read it first.
The page's sections then follow: what is decided now, why, what was considered and rejected (with the reason and the evidence), what would change the answer, what is open, and the sources.

## Before you propose a change

1. Find the topic below, read its **As it stands** block, then its **Decided** and **Considered and rejected** sections.
2. Read `traps.md`.
   Most proposals that look obviously right are in it.
3. If your idea is in a "rejected" row, say in your proposal what changed since: a new measurement, a changed condition from "What would change the answer", or a new decision by the owner.
4. Then read the cited source itself.
   These pages are a map; the sources are the evidence.
5. When something is decided, add it to the topic page and to the decision log.

## Who decided

- **The owner:** a decision the owner stated.
  Pages say "owner, <date>".
- **The architect:** everything else.
  The owner can veto any of these.
- **By exclusion:** choices where every alternative failed in some review round; the owner confirmed them on Nov 9.
- A proposal stays a proposal until someone decides it.
  An owner's question or remark is not a decision unless it answers a specific choice.

## Pages

| Page | One line |
|---|---|
| `01-purpose-and-principles.md` | What Hoglint replaces; the test skip's safety as the root, then the seven fixed principles, numbered as `AGENTS.md` numbers them (no edge deleted, unknown never clean, a cache never wrong, no framework names in core, one graph engine with every changed row named, exact runs, the seam rule) |
| `02-policy-exceptions-ledger.md` | Three files; facts in the root config, policy in presets; ledger identity, equality and growth per product; move, export and policy admission; removal records and clean packages; owners; no noise in the ledger |
| `03-levels-and-isolated.md` | The Isolated test skip specified apart from lint acceptance; claims; the watched files and `hoglint watched`; written limits; who owns an incomplete result; levels from rules |
| `04-rules.md` | Ten rule primitives and levels; selectors and domains; scoping by zone, tier, context and export; graph rules; reads past an import and relays; the locks as rules; rule states |
| `05-engine.md` | A Python shell over PyO3; Rust per-row work; one engine that builds the graph and judges every rule, Python wording its rows; labels and entity selectors written once, in Rust; port order; the pack API |
| `06-fact-cache-and-summaries.md` | The fact database keyed by blob; run summaries keyed by input set; the pack memo; the cache rules; cache size and bound; what may be copied to another machine |
| `07-speed-and-memory.md` | Every measured state with date and conditions; what worked and what did not; the lessons about estimates |
| `08-fast-hook.md` | The hook on every commit in 2-3 s; exact reuse in stages; the quick check against a kept index, with the rules it defers to the push; salsa, prewarm and a fast subset mode turned down |
| `09-contract-surfaces.md` | Exports with shapes; what a facade hands out; signature slots, aliases, dataclass fields; one contract policy with two reporters; a facade changes no state |
| `10-findings-triage-method.md` | How findings are triaged before the first ledger write; kinds of noise and tool defects |
| `11-repo-and-packaging.md` | The own repo, the wheel, releases, compare's base engine, the toolchain |
| `12-how-work-is-done.md` | Gates, independent verification, reviews; what went wrong and the rule each mistake left |
| `traps.md` | Ideas that look right and were turned down: design, engine and process |
| `glossary.md` | The words a newcomer cannot guess, each with the config key or module where it lives |

## Terms

The most used terms are below; `glossary.md` has the rest, each with where it lives in the config and the code.

- **Edge:** a coupling from one module or symbol to another (an import, a call, a subclass, a framework wiring).
- **Finding:** an edge or entity that a rule judges a violation.
- **Ledger:** the generated file of accepted existing findings, one line per (rule, identity).
- **Identity:** the key of a ledger line; **growth key:** the subset of the identity that growth is judged on.
- **Pack:** a producer of framework-specific edges (Django, or a company's own, such as PostHog's), under `hoglint/packs/`.
- **Preset:** a reusable policy file that a root config extends (PostHog's is `tools/hoglint/presets/posthog.toml` in its monorepo). It holds policy only; the repo's facts are in the root config (D144).
- **Export:** a declared public surface of a package, with a shape policy; PostHog calls one kind a facade.
- **Level:** a named set of rules that a product passes or fails.
- **Named delta:** a change between two engine versions where every changed row is listed and explained.
- **Phases** 3 to 4c and N1 to N6 are build steps of the native engine; **spikes** N1 to N9 are measurements in scratch before a decision; **stages** S0 to S7 are steps of the reuse plan.

## What is not here

PostHog's own policy decisions, the findings triage of PostHog's code, adoption plans, and the owner's own words are not published.
Where a page cites one of these as a source, it says "not published".
