# Engine decision log, part 3 (D48 to D70, then D100, D127 to D144, from D150)

> The engine decision log of Hoglint, part 3: the public surface in the engine (D48), the packs, N2, memory and the fact cache, the reuse spikes (N7 to N9, D59 to D61), the own repo, contract surfaces (D62 to D65), the ledger and triage (D66, D67), the public record (D68) and the settled contradictions (D70), Nov 10 to Nov 11, 2026; then the published decisions of Dec 1 to Dec 7 (D100, D127 to D144, from D150). The numbers between are not published.
> Partly replaced: the current state of each topic is in `docs/design/` (start at `docs/design/README.md`); the section "The record by topic, and what compiling it showed" settles contradictions in the earlier entries.

This is part 3 of a chronological log; read the note on how to read it, and who decided, at the top of `docs/history/decision-log.md`. A decision marked "the owner" was stated by Hoglint's owner; every other decision is the architect's (an AI agent), and the owner could veto it.

**D48. The public surface is first class in the engine (the owner, Nov 10).** The owner decided that the facade, or whatever other patterns call a public surface, is a first-class concept of the engine.
- The policy side is first class already: `[exports.*]` (membership by path or by class, with an audience), `[shapes.*]` (what an export may hand out) and the `export-shape` rule.
- The fact side is not: `presets_py/posthog/facade.py` (539 lines) derives what a facade module hands out through re-exports, the types in each signature slot (return, parameter, dataclass field), its declarations and its wiring decorators, with PostHog's layout (`products/<name>/backend/facade/`) written into it.
- So the engine derives those facts itself, for every surface a config declares under `[exports.*]`, with no pack. "Facade" is PostHog's name for one such export; the engine's word stays `export`.
- It follows the owner's standing principle on catch-all folders: a surface is public by its shape, never by its folder. The folder only says where to look; `[shapes.*]` says what may be there.
- When: with the packs decision after the N3 spike, which measures the facade producer's cost. The PostHog pack then holds `drives` only.

## The packs, after the N3 spike (Nov 10)

`docs/research/spike-n3.md`: profile per producer, a Rust port of one producer, coarse native queries in another, all measured end to end in same-minute triples, measured under load (medians of paired deltas, cross-checked on the two quietest triples).

- **Where the 1.3 s goes** (profile shares scaled to the reference load): django.uses 0.31 s, posthog.drives 0.29 s, posthog.facade-facts 0.21 s (0.06 s of it the sink making 42,000 `Edge` objects), django.migrations 0.11 s, installs and signals 0.08 s each (28,000 `may_mention` calls each, one per file), the six small Django producers 0.12 s together.
- **Rust port of django.uses:** 586 lines, equal on 101,466 refinements in order and on the whole graph after the packs (1,475,943 edges, 291,041 symbols), on its first build. The producer drops from 0.69 to 0.22 s in the loaded profile; on the quietest triples the Django pack goes from 0.90 to 0.63 s. So about 0.25 to 0.3 s at the reference load. Not ported in the prototype: the sink's conflict bookkeeping.
- **Coarse queries in posthog.drives:** 83 lines of Rust, 24,000 calls removed, no gain above the noise. The time is in the Python objects of the judgment (`Mention`, call-graph walks), not in the lookups. N1's rule, seen from the other side.
- **A new pattern** (signal receivers with `sender=`): 10 to 30 lines of Python; an estimated 400 to 600 lines of Rust plus a wheel release if the producer lives in Rust.

**D49. The packs move to Rust by measured value, producer by producer; the PostHog plugin stays Python (the architect).**
1. `django.uses` (with `shapes`) becomes a Rust producer in the Hoglint engine, with the sink's conflict bookkeeping. Generic Django, about 100,000 rows, logic that rarely changes: the case a port pays for.
2. Facade facts become the engine's export analysis (D48), written in Rust, so their 0.21 s and their 42,000 `Edge` objects go with the move they need anyway.
3. `PackSink.add_edges` takes columns, so a Python producer makes no `Edge` object per row.
4. `mentions_many` replaces the per-file `may_mention` loops in installs and signals.
5. `drives` stays a Python producer in the monorepo (D15), at about 0.29 s. A coarse query does not help it; a port would put PostHog's query-dispatch logic into Rust and make each of its changes a release.
6. The other Django producers stay Python until a profile shows one worth a port.
- Estimate for the packs phase after 1 to 4: 1.3 s to about 0.65 s. A full port (about 6,500 lines of Rust) would reach about 0.45 s.
- **What this means for the target, said plainly:** with a Python shell, a Python PostHog plugin and the Django pack partly in Python, one check lands at about 2 to 3 s wall on a laptop after N2, N3 and N5 (estimate: shell 0.65, analysis 0.3 to 1.15, packs 0.65, rules 1.0 on one thread, less on four). The 1 s target set earlier that day needed everything in Rust. The owner's bar is 4 s acceptable, effort decides; this stays under it with about half the port.
- Order: after N2, because both touch the same Rust crates. N3a = items 1, 3, 4; N3b = item 2, after the architect writes the design for the engine's export analysis.

## Phase N2 landed, and its reviews (Nov 10)

**N2 as built (a22fc4b8e84..a3ab31d45fb, fifteen commits).** Every rule type is judged in the evaluator; Python reads module labels from its columns; a finding keeps its edge as a handle; the stored summary reads witness rows from the link; a ledger write judges evaluator findings again; the selection path is deleted. The architect's pairs against the commit before it: a staged check 5.0 s to 3.85 s wall on one thread and 4.7 s to 3.5 s on four; the rules phase 2.15 s to 1.0 s on one thread and 1.85 s to 0.67 s wall on four; peak 1.40 GB on both sides. The architect's gates passed at a3ab31d45fb.

**The checkpoint worked as a control.** The first three steps (labels read from the evaluator, a finding's edge as a handle, signature in Rust) were measured in six pairs before the rest began: 1.1 to 1.4 s, measured under load, against a bar of 0.45 s. The rule from N1 held: each step named the Python consumer it removed.

**Reviews.** A code review (ten claims, by reading) and the adversarial review, which also reproduced or refuted the code review's four correctness claims:
1. HIGH, missed findings: an entity inventory that also sets `from` drops entities natively (Python 3 violations, native 1). The schema accepts `from` there, Python ignores it, the plan sent it.
2. MEDIUM, a lost config error: a conflict that only a level meets passes natively. `level_groups` reads labels in the evaluator after the met conflicts were raised.
3. MEDIUM, a promise not kept: the ledger-write rejudge covers edge, entrypoint, signature and use-shape rows; a made-up export, layout or inventory row is written to the ledger as accepted debt.
4. LOW, inferred: the rejudge compares the judgment, not the identity.
- Refuted: reach with no hops (the schema refuses `endpoint` on a reach rule).
- No exposure in the PostHog preset: the ten tables are equal. As after N1, every defect sat in a config shape no generator made.

**D50. A ledger write checks every rule type and the identity.**
- Rules with a per-row Python judge: the rejudge compares the judgment and the identity `project` gives.
- Export, layout and both inventory kinds: the rule's Python primitive runs whole, and its findings and incompletes must equal the evaluator's. These primitives cost about a second together, on a command a developer runs by hand.
- `check` stays as it is; D42 (the shadow run) is the net for a clean row that should not be clean.

**D51. Text is worded in one place.** The evaluator returns rows as data. A finding's message and an incomplete's reason come from one builder on the rule's Python class, which both engines call. N1b removed a Rust imitation of Python's `repr`; N2 added another (`python_repr` in `export.rs`), and four messages existed twice. Same principle as D44 for conflicts.

**D52. A key a rule does not read is a config error.** The schema accepted `from` on an entity inventory, the Python rule ignored it, and the two engines then disagreed about what it meant. Every rule type and mode gets the same check: what the schema accepts is what the rule reads.

**The generator follows the schema.** For each rule type every accepted key is present in some generated configs and absent in others, and levels are generated. Three rounds of review found their defects in shapes the generator did not make; a generator built from the schema's key lists cannot fall behind it.

Built as phase N2b, in parallel with N3a on disjoint paths.

## D48 in detail: what "first class" still needs (Nov 10, from `docs/research/facade-facts-map.md`)

A read-only study of who reads the facade producer's edges changed the size of this work.

- **The engine's public surface is first class already.** The core link emits `declares`, `decorate`, `inherit` and `exposes` edges for every module. `[exports.*]` names the surfaces, and the export primitive walks core edges by itself.
- **Most of what the PostHog facade producer writes has no reader in the engine.** No rule can name an `export` edge (the kind is in no kind list). Its `declares`, `inherit` and `decorate` edges repeat core's under other attr names, so the symbol facts ignore them. Seven of its attrs (`mode`, `def_kind`, `hops`, `defined_here`, `whole_any`, `stub`, `wiring_decorator`) have no engine reader. Their one reader is `legacy_ledger.py`, the script that proves Hoglint against the old scanner (the "crossings 968 + 2" invariant).
- **Three things it adds that rules do read**, all through `exposes` edges:
  1. the signature slots of a function a surface re-exports from elsewhere;
  2. a slot for a parameter with no annotation (`annotation=missing`); core skips those;
  3. the fields of a class decorated with PostHog's `@frozen`, as `param:<field>` slots of `C.__init__`. Core knows `dataclasses.dataclass` only (its `dataclass_decorators` setting) and names such slots `field:<field>`.

**So N3b is smaller than a port of 539 lines, and it has a policy side:**
1. The engine derives the three additions itself for the surfaces a config asks it for: unannotated slots and re-exported function slots in the core producer or the evaluator, and `dataclass_decorators` gets `posthog.dataclasses.frozen` in the preset.
2. The facade producer then runs only for the legacy ledger script, which keeps it until both are retired. A normal check no longer pays its 0.21 s or carries its 42,000 edges.
3. **This cannot be zero delta.** The edges table loses the producer's rows, and where a slot's name changes (`param:` to `field:`) a finding's identity changes, so ledger lines change. The gate is a named delta: findings, incompletes, levels and scan lines equal except the rows listed and explained; the edges table equal after the producer's rows are set aside.
4. **Open, and partly the owner's:** whether an unannotated parameter on the other surfaces (`exports.registration`, `exports.presentation-adapter`) becomes an unknown too. Only the facade got them, because only the facade producer wrote them. Making it uniform is the first-class reading, and it adds findings to PostHog's ledger. The architect proposes it with the count when N3b is measured; until then the preset keeps the existing reach through a per-export setting.
- When: after N2b and N3a are verified.
- Later: D62 corrects this scope.

**D48, point 4 refined (Nov 10; the question: what does "treating all three surfaces alike" mean?).**
- Rough count on the snapshot (the architect's own script, plain `ast`, public functions and methods with a parameter that has no annotation): facade 43 of 2,578 (56 parameters, flagged already); registration files 0 of 79; `backend/presentation/**` 400 of 2,808 (511 parameters; the adapter surface is a subset of these classes, mostly DRF methods such as `list(self, request)`).
- So "alike" is the wrong design, not only a costly one. A facade is a call contract: its signatures are the contract. A presentation adapter is exported to be subclassed: its method signatures are DRF's, not a contract with callers.
- **Design (the architect's): the shape says whether signatures are part of the contract.** `[shapes.<name>]` gets one key for it (typed signatures required, an unannotated slot is an unknown). The engine writes the marker for the surfaces whose shape asks. PostHog's preset sets it on `contract` and not on `registration`, which is exactly the existing behavior, now stated in config instead of following from which producer ran.
- The owner's, small: turning it on for the registration files too would add no finding (all 79 functions are annotated) and would keep them that way.

**The per-surface signature question is parked (Nov 10)** (D48 point 4: whether unannotated parameters on other surfaces count as unknown). It needs more context; the preset keeps the existing reach until the numbers are in.

**After N2b (Nov 10), two keys nothing reads, left for the architect by the agent.** `flow` and `resolve_calls` on edge rules are accepted and read by no code. The preset's `drives` rule sets `resolve_calls = "bare-name"`: it states how the drives producer resolves calls, and nothing checks the statement. Decided (D52 applies): the preset drops the key, and the schema then refuses both on edge rules. It changes the preset's policy hash and no finding, so it goes into a preset change, not into an engine commit of its own.

**Next engine step: memory (N5), by a spike first.** The peak stayed at 1.40 GB through N1 to N3a while a check went from 5.0 s to about 3.6 s. The spike: a memory map at HEAD, where analysis time goes, and two of three prototypes measured end to end (a mapped fact store, packs reading facts through the link, earlier release). Scratch only; the architect decides the phase from its numbers.

## After the simplification reviews of the evaluator (Nov 10)

Four read-only reviewers read the evaluator at ad83640b66e (reuse, simplification, efficiency, altitude). The altitude review named the cause behind the day's defect family.

**The cause: nothing in the code says what a rule type is.** Its parts are worked out again in seven places: `JUDGED` and `RulePlan.mode` (`plan.py`), `RUN_WHOLE` and `found_codes` (`native/rules.py`), `rule_mode`, `entity_rule` and `UNREAD_KEYS` (`config/schema.py`), `MODES` and `ENTITY_MODES` (the test generator), and the option bag of the Rust `Rule`. Each fix that day corrected one copy. They already disagreed once more: the schema checks a coverage rule's identity as an entity identity and Rust compiles it as an edge identity (harmless only because Rust never reads it). `UNREAD_KEYS` came from one manual audit, and its test checks the schema against itself.

**D53. A rule type is declared once, on its class.**
- Each primitive class states its native mode, whether it runs over entities, how a ledger write confirms it, which judgments make a finding, and the config keys it reads per mode (`READS`).
- The schema's unread-key check, the plan's mode, the ledger-write set and the generator's modes are derived from those statements.
- The plan for a rule is built by the rule instance (`rule.plan()`), from the selectors and defaults the class already derived, not by a second builder that restates them. The inventory `from` defect sat in that restatement.
- The Rust rule is a tagged enum (mode, then verdict kind), not a set of options plus a mode, so a combination Python cannot plan is a decode error and not a runtime check.
- One table-driven test holds it: for every mode, the class reads exactly the keys it declares, and the plan reads only keys the class reads.

**D54. The evaluator says which columns it reads (supersedes the guard half of D43).** `Rules.compile(plan)` returns the provider fields its compiled rules read; Python then sends those columns. `names_read` goes, and a column the plan lacks cannot happen. D43's rule stands as the invariant; this makes it true by construction.

**D55. D50 completed: every row a ledger write stores is confirmed with labels the evaluator did not compute.**
- The row rejudge reads labels from a plain Python `Labeler`. Before, it read the evaluator's own columns, so a wrong label passed on both sides.
- Reach, cycle, coverage and the level groups join the rules that rerun whole in Python on a ledger write.
- Not chosen: rerunning every edge rule whole in Python on a ledger write. Python per edge costs about 12 s on the PostHog monorepo, and a ledger write only needs the rows it stores to be right. A row wrongly judged clean is D42's job (the shadow run).

**Smaller, same family:** judgment and verdict codes travel as names, not as positions in an enum; `NO_PLACE` is defined once; `explain` passes a flag instead of swapping the labeler's evaluator to `None`; the Django shape vocabulary (managers, write methods, terminals) reaches the Rust producer from the Python tables, so the two cannot drift.

**Efficiency, from the review's reading (estimates until measured):** the largest bucket of the rules phase is Python, not Rust: one `Finding`, `EdgeHandle` and `Rejudged` per row for 41,295 rows, and `mark_accepted` rebuilding nearly every finding (about 0.3 to 0.4 s of 1.05 s). In Rust: the module of an edge's surface is found by string hashing per edge; destinations are built before the cheapest test that rejects the edge; candidate lists are rebuilt and sorted per rule; rules run one after another (about 0.15 to 0.3 s, and 0.1 to 0.2 s wall on four threads).

**Order (the architect's):**
1. **N2c, structure, no behavior change:** D53, D54, D55, the smaller items, the reuse and simplification lists, and `mod.rs` split by concern.
2. **N4a, the rules phase as one call, measured with a checkpoint:** findings stay rows through scan lines and accepted marks (a `Finding` is made for a new, printed or blocking one only); every rule judged in one parallel call; then the small Rust items, each kept only if pairs show a gain.

## Memory, after the N5 spike (Nov 10)

`docs/research/spike-n5.md`, on an export of ad83640b66e: a memory map of one staged check, the split of analysis time, and two prototypes measured end to end.

- **The 1.4 GB was the wrong number.** It is `ru_maxrss`, reached at the end of the run because freed pages stay resident. The memory the process owns (physical footprint) peaks at **1.25 GB, inside the PostHog facade-facts producer**.
- **Who holds the 1.25 GB:** Rust 0.74 GB (decoded fact rows 0.24, interner 0.15, edges 0.14, scopes, keys, tables and caches 0.15, not attributed 0.06); Python 0.34 GB (decoded pack records 0.19 to 0.22, the graph object 0.07); allocator slack 0.14 GB.
- **Fact rows are already binary in SQLite.** Reading, decoding and interning them is 0.29 s of a check. JSON is only what the packs read.
- **A mapped fact store (prototype A, 389 lines):** peak 1.25 to 1.11 GB, and about 1 s more CPU per check, because rows are decoded again on demand and the packs scan them 261,000 times. A full version with in-place views could keep the time flat; it can remove 0.24 GB at most and needs an estimated 2,500 to 3,500 lines.
- **Releasing each pack step's decoded records (prototype C, 31 lines of Python):** peak 1.25 to 1.16 GB, no time cost.
- No result changed under either (whole-graph digest equal).

**D56. D37 is withdrawn as the memory plan; the 0.5 GB target goes with it (the architect).**
- D37 assumed the per-run decode of facts was most of the memory. It is a fifth of the peak, and a mapped store that removes all of it costs about 3,000 lines.
- What the tool holds is the linked graph of the whole repo (edges, names, scopes: about 0.45 GB) and the facts it was linked from. ruff and tach do not build that; ty, which does more, takes 7.2 GB on the PostHog monorepo.
- **What the architect does instead, in order of cost:** release decoded pack records after each producer step (0.09 GB, 31 lines); N3b takes the facade producer out of a normal check, and the peak sits inside it; measure memory as physical footprint from now on, with RSS next to it. Expected landing: about 1.0 to 1.1 GB. That is an estimate.
- Not planned: a compact representation of the link's own structures. It is where a real cut would come from, and it is a rewrite of the link.
- On the question of 2 GB for a linter baseline: the two-runs-in-one-process case that gave 2.33 GB is fixed (4a), a check owns 1.25 GB, and about 1.0 GB is what cheap steps reach.

**Two findings about time, from the same spike:**
- **Snapshot and discovery are 0.42 s of Python per check** (listing 29,000 files from git and building the list), the largest single item in the analysis phase (link proper 0.33 s, index and scopes 0.11 s, decode 0.10 s, SQLite 0.12 s, interning 0.08 s).
- **Under load a warm check often pays 1 to 2 s of disk reads**: the fact database is 459 MB for 183 MB of fact bodies, and its pages fall out of the page cache (15 of 26 base lines in the spike). On a developer's laptop this can outweigh every CPU saving of the day.
- Both go into **phase N5a** with the pack-record release: measure, then cut what a measurement shows.

## The fact cache's size (Nov 10; the question: why is it over 300 MB?)

Measured by the architect on a live fact database (read-only, the architect's own script) and on the preset snapshot:

- Python source: 266.6 MB in 29,099 files; 26,694 distinct contents have a cache entry.
- Database 483 MB = JSON records 263 MB (mean 9.9 KB per file) + binary fact bodies 183 MB (mean 6.8 KB) + keys 2 MB + SQLite page slack about 35 MB. The cache is 1.8 times the source it describes.
- Both tables encode the same extracted facts (`src/encode.rs` writes the JSON line from the same `FileRecord`). The JSON exists for the Python packs, which read about 31 MB of it per check.
- JSON by kind: defs 21 %, callees 17 %, assigns 17 %, refs 14 %, imports 9 %, uses 8 %, derived 5 %, the rest 9 %.
- Nothing is compressed. zstd level 3 per row: JSON 4.2x (5.0x with a shared dictionary), binary 3.3x (3.9x). Decode through Python: JSON 680 MB/s, binary 430 to 470 MB/s, so a check that reads all 183 MB of bodies would pay about 0.4 s of CPU on one thread.
- The cache root measured held 2.5 GB against its 2 GB bound: three databases (three engine versions, each a new facts id), four directories of the Python engine's per-file records (260 MB each, one 135 MB), and 60 empty directories that the prune leaves behind. The bound is soft for a day, because the prune removes only units no run opened since the day before.

**D57 (the architect's; a direction, not yet built). The cache holds one copy of the facts.**
1. Drop the `records` table. A pack that asks for a record gets it decoded from the binary body by the binding. Gate: zero delta, and the packs phase not slower in pairs.
2. Compress the bodies only if same-minute pairs show no slower warm check. Try a fast codec first; zstd's measured decode speed costs up to 0.4 s on one thread.
3. The prune removes a database of another engine version as soon as a newer one has been opened twice, removes empty directories, and the bound goes from 2 GB to 500 MB.

Target: under 100 MB per engine version without compression loss of time, about 60 MB with it. The owner had not decided anything here; the bound is the owner's to change. Revised below.

## The rules phase after N2c: where one check's time goes (Nov 10, the architect's profile)

One warm staged check at 2ac1c21e243 under cProfile, one thread, measured under load. A profiler inflates Python against native code, so these are shares, not times. Whole check 8.96 profiled seconds:

| Part | Profiled s |
|---|---|
| Analysis (`link_blobs` 1.11 of it) | 1.97 |
| Django pack | 1.06 |
| PostHog pack (drives 1.07, facade facts 0.68) | 1.94 |
| `Engine.evaluate` | 2.09 |
| After it: `summary_of` 0.23, `store.put` 0.53, `report` 0.28, temp directory cleanup 0.25, site-packages walk 0.19, `policy_of` 0.18 | about 1.8 |

Inside `Engine.evaluate`: `Rules.judge` (native, 22 calls) 0.65; Python around the judged rows 0.26; `mark_accepted` 0.21 (41,298 `dataclasses.replace`); the coverage rule 0.32 (the turbo adapter globs the file system and strips 207 `package.json`); two `Labeler` constructions 0.30 (the owners provider opens twice, 0.19); evaluator compile 0.14; `pairs` 0.11; `export` 0.09; `reach` 0.07.

**What each of the 41,295 findings costs in Python, end to end:** made as `Finding` + `Rejudged` + `EdgeHandle` (0.26), replaced by `mark_accepted` (0.21), made again as `FindingRecord` (0.23), turned into lists and dumped (0.42 of `store.put`'s 0.53). Together 1.2 of 8.96 profiled seconds. All but a handful are accepted debt that nothing prints.

**D58 (the architect). A rule's findings are a table; a `Finding` is made for a reader that needs one.**
1. `RuleRun.findings` is a table in both engines: columns per row (edge id, destination, judgment, source and destination module, flags) and the distinct identities with the rows that carry each. The native engine fills it from the evaluator's columns. The Python engine fills it from the `Finding` objects it makes. Every later step reads the one table type, so the two engines cannot differ after the rules.
2. The steps that read every finding work on keys and columns: exceptions, scan lines, accepted marks, levels (only rows that can block), the summary's findings section. Status is per identity plus the few rows an exception allows; no row is copied to change it.
3. A `Finding` object is made on demand for a row something prints, explains or judges again: new findings, `--changed` debt, a ledger write's confirmation.
4. The summary's findings section is written from the columns. Its stored form may change (protocol number up); a reader of an older summary runs the check, as for any unreadable one.
5. Then, each kept only if same-minute pairs show the gain: every row-confirmed rule judged in one parallel call; the Rust items the efficiency review named (module of an edge's surface, destinations built before the cheapest test, candidate lists per rule); the labeler built once.

Expected (an estimate from this profile, to be replaced by pairs): 0.3 to 0.4 s of a 3.75 s check on one thread. Not in it: the coverage adapter's file reads, the temp directories of an index check, `policy_of`, the site-packages walk (N6). They are listed for a later phase on the check's shell.

**Round 6 timing (the architect's, ad83640b66e against 2ac1c21e243, measured under load, so absolute times are higher than the earlier ones):** one thread, six pairs: whole check median 5.40 against 5.36 s (median of pair gaps +0.03), rules phase 1.48 against 1.47, PostHog pack 0.84 against 0.87, peak footprint 1.25 against 1.16 GB, peak RSS 1.38 against 1.31 GB. Four threads, four pairs: 4.82 against 4.83 s (median of pair gaps +0.06). No measurable change in time; 0.09 GB less memory.

## Should a stronger database back Hoglint? (Nov 10, a brainstorm, nothing decided)

The question (Nov 10): should Hoglint, unlike ruff and tach, sit on a database with the convenience of SQLite and the speed of a server store, and what does the Rust world have? The architect's answer, with the numbers it rests on:
- **Storage is not where the time is.** SQLite reads the keys and the 183 MB of bodies in about 0.1 s of a 3.75 s check (N5 spike). A faster store moves that 0.1 s. The cache's size is a duplicate copy (D57), not SQLite.
- **A general query engine would be slower than the evaluator.** The rules are already selectors over an edge table; the special-purpose evaluator judges 1.48 M edges in about 0.45 s.
- **The form of the idea that pays is incremental reuse.** Only per-file facts and whole-tree summaries were cached. Link, packs and rules run over the whole repo on every check (about 3.2 of 3.75 s). CodeQL and Glean keep a program database for this reason, at a far larger scale. For a pre-commit check near 1 s, not redoing work is the only route left: D49 puts whole-program recomputation at 2 to 3 s.
- **Two ways to do it.** (a) Memoized steps keyed by content, as a build system does it: per file or per module, with the answers in the same cache. It needs steps that are pure functions of few inputs, not a new database. (b) A daemon that keeps the graph in memory and applies a change: fastest, and it holds over 1 GB while idle, needs a lifecycle, and does nothing for CI.
- **Rust-world names the architect gave (from memory, not checked that day):** salsa (incremental queries, in memory; rust-analyzer and ty use it), redb and LMDB through heed (embedded key-value files), fjall and RocksDB (LSM stores with block compression), DuckDB (embedded columnar), CozoDB and the Datalog crates (ascent, datafrog), differential dataflow.
- **What the architect proposed: a spike before any design.** For a sample of real commits, measure what one changed file changes in the graph and the findings, and how many other files' edges move with it. If the answer is "the file and its direct importers", per-module memoized steps reach about 1 s. If changes spread wide, only a daemon does.

## N7 spike, the architect's part: what salsa is and how ty uses it (Nov 10, read from primary sources)

Decided (owner, Nov 10): a spike, as cheap as necessary, with salsa and ty's use of it in scope. An agent measured the spread of real commits. The architect read the sources:
- **Salsa is an in-memory framework** for on-demand, incremental computation: inputs, tracked functions whose reads are recorded, memoized results, and a red-green check that reuses a result when what it read did not change (salsa README and book, version 0.26.1 on docs.rs).
- **It was built for a long-lived process.** Its issue #10, "Serialization to disk", is open since 2018 and sits in the "Far future" milestone. In it a Ruff maintainer wrote in April 2024 that a persistent cache is essential for CLI and CI use.
- **A persistence prototype exists.** PR #967, "Initial persistent caching prototype", merged in August 2025 behind the `persistence` feature. Its author lists the limits: every transitive dependency must be serializable, there is no easy way to update inputs after they are deserialized, query hashing is not implemented. The second limit is the pre-commit case itself: load, change a few files, recompute.
- **ty uses salsa for the editor and for `ty check --watch`**, where one process stays alive (ty docs, "Type checking"). The architect found no source that says a one-shot `ty check` reuses results of an earlier process; ty's published speed figures are without caching. A note by an engineer on the ty team says ty wants results to persist across invocations and points at issue #10.

**What follows for Hoglint (the architect's):**
- Salsa pays only inside a process that stays alive. For a hook that starts a new process per commit it gives nothing, unless Hoglint runs as a daemon or takes on the persistence prototype with its limits.
- Adopting it means the link, the packs and the rules become demand-driven queries with recorded reads. The link is one batch pass over shared tables, and the largest pack producer is Python (D49). That is a rewrite of the core, not an addition.
- Reuse between processes, without salsa, is what Hoglint already does at two levels (facts by file content, summaries by tree): the open question is the levels between, and the spike's spread numbers answer whether per-file or per-module answers can be reused.
- So the choice the spike informs has three arms, not two: (a) content-keyed stored answers per step, no daemon; (b) a daemon with an in-memory graph, where salsa or a hand-written delta applies; (c) stay at whole-program recomputation near 2 to 3 s.

**N4a checkpoint 1 (the agent's numbers, no profiler, measured under load):** the four per-finding consumers cost about 0.25 s of a 4.2 s warm check (made 0.08, `mark_accepted` 0.07, `FindingRecord.of` 0.06, the write about 0.035); native `Rules.judge` 0.47 s. The architect's estimate from the profile was 0.3 to 0.4 s: again too high, as the profiler weighs Python heavier than it is. One plain check makes 82,549 `Finding` objects for 44 new findings. Decided: go on in proportion: only judge rows become columns; no new stored format unless pairs show the gain; step 6 (the judge call itself) matters as much.

## D57 revised after N6's first measurement (Nov 10, the architect)

**The architect's premise was wrong.** The architect wrote that the cache stores the same facts twice. The agent compared all 26,386 entries: the binary body is a reduced projection for the link, not a copy.
- Whole keys of the JSON are not in the body: derived 11.3 MB, branches 3.0, sha256 2.0, watched 0.6, cfg 0.4, bytes 0.3.
- Defs, assigns, strs and calls are reduced in the body (a call loses its arguments, a def its parameter kinds and defaults). Those are 66 % of the bytes the packs read.
- What the packs read in one check: 10,257 loads over 3,519 files, 28.5 MB of JSON; warm 0.09 s in SQLite and 0.11 s in `orjson.loads`; with the file evicted 0.7 to 1.3 s in SQLite.

**So "one copy" would need a new lossless body format** (the agent proposed binary JSON with a string table per entry) and a link decoder moved onto it, with more intern calls in the analysis phase. Not chosen: it is several hundred lines of a format the project then owns, in the path every gate depends on, for a cache-size fix.

**D57 as it stands now:**
1. The records table stays, and each entry's JSON is stored compressed. A record read decompresses one entry; packs and `Link.raw` do not change. Expected from the architect's sample: 263 MB to about 60 MB with zstd; the cold read of a check drops from 132 MB to a few MB.
2. The bodies are compressed only if same-minute pairs show the analysis phase and the whole check no slower than 0.03 s on one thread.
3. The prune and the 500 MB bound as before.

Expected database size: about 250 MB with step 1 alone, 120 to 180 MB if step 2 passes its pairs (an estimate until measured). The cache is then an index of 0.5 to 0.9 times the source it describes. Getting far below that means the packs stop reading records at all (D49's question, not this phase's).

**Correction on record.** An earlier statement that the cache stores the same facts twice was wrong. Right is: it stores the full record as JSON for the packs and a reduced binary form of it for the link, and neither is compressed.

## Code review of N2c + N5a (Nov 10, on ad83640b66e..2ac1c21e243)

Ten findings; the architect read the code for each. Outcome:

| # | Finding | The architect's reading | Where it goes |
|---|---|---|---|
| 1 | Rows the rule's own code reports (`judged_alone`: unresolved-as-finding, unknown-violation; 662 rows in the preset) are not confirmed with plain labels on a ledger write | Confirmed: `confirm_findings` walks only `self.rejudged` | N4a step 5 |
| 2 | A row's subjects and the level results are not confirmed; `confirm_levels` compares group sets only | Confirmed by reading | N4a step 5 |
| 3 | A cycle rule lists `remedy` in `READS` but never reads it | **Rejected**: it reads it through `on_unresolved` -> `emit` -> `remedies()` | none |
| 4 | `cycle_rows` and `reach_found` convert names outside `engine_errors()` | Confirmed; low (a bare `ValueError` in place of an engine error) | N4a, small commit |
| 5 | `classify = false` with `exactly_one`: the schema checks an entity inventory, the engine runs an edge inventory over a file named "False" | Confirmed; older than the range; a config shape the generator does not make | N4a, small commit: `classify` must be a string |
| 6 | A ledger write reruns reach, cycle and coverage whole in Python; no memory figure | Known and accepted for time (D55); memory not measured | N4a reports the footprint |
| 7 | The plan is serialized, parsed and compiled twice per check | Confirmed by reading | N4a step 6, by pairs |
| 8 | `found_rows` copies every row and builds `Judgment` per row | Confirmed; N4a removes it | N4a step 2 |
| 9 | Rule classes import `hoglint.native.graph` for `CONTEXT_BITS`; `context_bits` exists twice | Confirmed: the meaning depends on the shell | N4a, small commit |
| 10 | `count_ordinals` defined after its caller | Confirmed | N4a, small commit |

**D55 is not complete until 1 and 2 are fixed.** Both are the same family as before: a ledger write trusts something the evaluator computed (a label on a row the rule code reports; a module name; a group label). No preset exposure is known: it needs a wrong evaluator answer first.

**D57, the bodies (Nov 10, the architect): not compressed.** The agent built it in scratch (lz4 per body, decoded in the parallel read) and measured 12 warm pairs per thread count: database 305 -> 209 MB; analysis phase +0.09 s CPU on one thread (middle half of the pair gaps +0.03 to +0.16) and +0.11 s on four; cold, on four threads, -0.15 s wall. The architect dropped it: 0.1 s on every warm check for 96 MB of disk is the wrong trade while the check is recomputed whole. It comes back if a later design reads bodies for changed files only. The cache for the PostHog monorepo is therefore about 305 MB (records lz4 94 MB, bodies 182 MB, slack), down from 465 to 483 MB. (The last section corrects this figure to 321 MB for layout 4.)

## After the N7 spike: how a check can stop redoing work (Nov 10, night; the architect's view, written before any second opinion)

**What N7 measured** (`docs/research/spike-n7.md`; 30 consecutive Python-touching main-branch commits plus 3 chosen hub commits, 48 trees, native engine):
- In 32 of 33 commits every edge, finding, incomplete item and label that moved was in a file the commit changed. In the one exception a deleted package moved the origin of a re-exported name, and the change reached importers one and two hops away along the re-export chain. Nothing moved in a file with no import path to a changed file.
- A change to a file with more than 2,500 importers (a core model file, a facade types module, a models module) moved no importer's edge: importers name a target by entity, so an edit that moves no origin does not reach them.
- Reach, cycle and coverage never moved. Levels moved in 2 of 33 (block lists only).
- The floor, a check that hits the stored summary of its tree: 0.55 s wall, 0.36 s CPU (listing 0.10, store read 0.10, output 0.08, policy files 0.06, start 0.05, write-tree 0.05).
- Limits the agent named, and one the architect adds: the spike shows where outputs moved, not whether a step can prove "unchanged" from what it can see locally; the sample is one day of mostly leaf edits; a finding was classed by the nearest of its witness and subject file, so a finding in an unchanged importer whose destination changed counted as "changed file". A rule's answer for an edge depends on the labels of both ends.

**The architect's reading.** Outputs are local, so reuse can pay. Whether it can be made exact depends on a second question: can a file's stored answer name everything it read from other files, so that "none of it changed" is checkable without recomputing?

**The model that fits Hoglint's identity design (D3, D4, D5, D28): stored answers with a record of what they read.** No daemon, nothing mutable, everything keyed by content.
- Every file has an *interface*: what other files' answers can read from it (its definitions and their kinds, bases, decorators and signatures, its imports that serve re-exports, the facts packs attach to its symbols, its module's labels). The interface has a digest.
- Every stored answer for a file (its edges per producer, its symbol facts, its rule rows) carries a *trace*: the files it read from and the interface digest each had.
- A check lists the tree, builds the table of interface digests, and reuses a file's answer when the file's content and every digest in its trace are the same. It recomputes the rest. A change that leaves a file's interface alone reaches nobody: that is the 2,500-importer case.
- Whole-graph rules read a small relation folded from the per-file answers; their result is reused when that relation's digest is the same.
- The tree's summary is the base tree's stored summary with the recomputed files' rows replaced.
- Cold (CI, first run) is the full run.

**The solutions the architect sees, to compare for the owner:**
- **S0, stay:** whole-program recomputation, 2.7 to 3.3 s after the current phases (estimate), floor 0.55 s only for an unchanged input set.
- **S1, prewarm:** no engine change. A git `post-index-change` hook starts the normal check in the background when the index changes; the pre-commit check then hits the stored summary. Hides the latency when staging and committing are seconds apart; does nothing for `commit -a`; spends a full check per index change.
- **S2, stored answers with traces:** the model above. Reaches floor plus work for the changed files. The cost is the boundary work: the link's per-file step and each pack producer must be a function of a file plus traced reads. Deliverable in stages (core edges, then rules, then packs).
- **S3, daemon:** the graph stays in memory and a change is applied to it. It needs the same invalidation logic as S2 (what does a change reach), plus a process lifecycle, and holds about 1 GB while idle. Salsa fits here and only here. A daemon that recomputes everything saves little: the time is computation, not start-up. So S3 is a step after S2, not a way around it.

**What the architect tests that night, in scratch:**
1. **S2's premise, on N7's 33 commits:** define the interface and the trace from data the engine already has; predict per commit which files' answers are invalid; the files whose answers really changed must all be in the prediction (a miss means the interface is wrong and names its carrier); the size of the prediction is the recompute cost. Rule rows are tested by site file with the labels of both ends.
2. **S1 as a prototype** on a staging repo: three flows (stage, wait, commit; `commit -a`; a ten-commit rebase), perceived wait and CPU spent.
3. **A second opinion from another model** on the architecture question, given the facts and numbers and none of the above.

## The second opinion on the architecture (Nov 11)

The second opinion was given the facts and numbers and none of the architect's conclusions (`docs/research/second-opinion-reuse.md`). It chose the same model as the architect's S2 and named the same next step.
- **Its pick:** persistent, dependency-validated reuse of producer outputs, with conservative whole-program fallbacks; the unit is one producer's result for one file; an old answer is valid when every recorded dependency has the same current answer; propagation stops when a recomputed answer is equal. Reverse dependencies and a manifest of the snapshot, so a launch does not walk the whole dependency graph.
- **Its first step:** a "dependency-certificate experiment": record dependencies on the parent tree, predict what is reusable, compare each predicted reusable output with the child's full output. This is N7 part 2, which was already running.
- **What it added to the architect's view, and the architect takes:**
  1. The largest silent-failure risks are **absence and set membership**: a name looked up and not found, a new subclass, a new file that mentions a searched name, a registry that gains a member. Each needs its own recorded dependency. Pack producers should split candidate discovery from per-file work.
  2. **Unchanged findings do not prove an unchanged input** for whole-graph rules: recompute when the relation they read changes, and keep edge counts in that relation.
  3. **Order and multiplicity are part of the contract**; N7's digests have no order. The ten parity tables do.
  4. **Persist semantic identities, never interner numbers or graph positions.**
  5. A targeted mutation list for the hard carriers; the architect sent it to the N7 agent as part 3 (ten mutations).
- **On the other options:** a daemon does not supply invalidation and start-up is only 0.05 s, so it comes later if loading dominates; a background hook run is opportunistic and needs coalescing; an embedded database is storage, not correctness, and SQLite is a fine start; a remote database is rejected.
- **On salsa:** it gives the tracked-query semantics wanted, and its docs show persistence options, so it is not memory-only. It cannot see reads inside Python producers. The second opinion favors a narrow layer of Hoglint's own first, and would reconsider salsa if that layer grows into a generic scheduler.
- **Its planning range:** 0.7 to 1.1 s for a one-file edit, only if the packs and the rules are incremental too; the linker alone cannot deliver it.
- **Its stop conditions:** broad dependencies force most packs and rules to run; validation costs approach recomputation; the Python producers cannot be confined to tracked reads; or the hook is not used enough to justify a persistent incremental engine to save roughly three seconds.
- **Two corrections it asked for, both right:** the analysis substeps the architect gave it sum to 0.63 s of 1.05 (the rest is the Python snapshot and discovery, 0.42 s), and the Django migrations pack has a narrower cache of its own.

**Correction on record (salsa).** An earlier statement that salsa's saving to disk is a prototype behind a flag was wrong. The current docs (salsa 0.28.5, `attr.tracked`) show a `persist` option on tracked structs and functions under the `persistence` feature, so it is a documented, feature-gated part of the API. Whether it loads a database of Hoglint's size in a fresh process fast enough, and lets inputs change after a load, cannot be read off the docs. So the architect started **N9**: a reduced model of the link's name resolution on the real 29,000 files, on salsa with persistence, measured in fresh processes.

**Three measurements decide the reuse question:** N7 parts 2 and 3 (is per-file reuse exact, and what does it recompute), N8 (prewarm hooks), N9 (salsa with persistence at real scale).

**D57, closing notes (Nov 11, the architect).**
- The fact cache of the PostHog monorepo is 305 MB (was 465 to 483): records lz4 94 MB, bodies 182 MB, keys and slack the rest. (Corrected to 321 MB for layout 4 in the last section.)
- Gate waived: warm packs phase +0.035 s CPU on one thread against the architect's 0.03 s line. Taken for 160 MB less disk and a cold check 0.3 to 0.7 s faster.
- The bound is 1 GB, not the 500 MB proposed earlier: the prune keeps two engine versions and one is 305 MB. The size trim never removes a row read since the day before; a root that is over the bound with only live data stays over it.
- The site-packages walk stays (0.11 s per check): the install record cannot be shown equal to the walk without the walk.

## N8 spike: prewarm by a git hook (Nov 11, `docs/research/spike-n8.md`, scratch prototype)

A `post-index-change` hook starts the normal check in the background; the pre-commit hook runs the check in the foreground. Three runs per flow, measured under heavy load.

| Flow | Wait without the hook | Wait with it |
|---|---|---|
| Stage, wait 6 s, commit | 4.6 to 6.8 s | **0.8 to 1.2 s** |
| Stage and commit at once | 4.6 to 4.8 s | 5.2 s (no help: the foreground check neither waits for nor reuses the running one) |
| `git commit -a` | 4.5 to 6.4 s | 4.8 to 7.1 s (no help: the hook sees the old index) |
| Ten `git add`, then commit | 6.4 to 9.0 s | 17.5 to 26.6 s unguarded: 19 to 20 checks at once, 17 to 20 GB, about 190 s CPU |
| Rebase of ten commits | 0.75 s | 1.6 s, and 14 checks at once (15 to 18 GB) |

- The storm has a cause inside hoglint: its own `git write-tree` on its index copy fires the hook again, so each background run starts another.
- A guard (skip when `GIT_INDEX_FILE` is set; one background check at a time) cuts the storm to one check, and then the final index state is not the one that was warmed.
- Hoglint has no "run in progress" mark, so a second process cannot wait for or reuse a run of the same tree. A stale background run is harmless: a result is keyed by the tree it read.

**The architect's reading: S1 is not a solution, at most an opt-in extra.** It helps one flow of five, does nothing for `commit -a`, costs a whole check and about 1.2 GB per staging, and needs a guard that makes it miss. It does show the floor is real: a developer who waits six seconds sees about one second.

## N9 spike: salsa with persistence, at the real size (Nov 11, `docs/research/spike-n9.md`, scratch prototype)

A reduced model of the link's name resolution (exports, re-export chains with star imports, cycles by fixpoint) on the real 28,794 files: 184,409 module-level definitions, 333,432 imports, 160,591 queries on a cold run. Salsa 0.28.5 with `persistence`, MessagePack file. Every incremental result was equal to a cold salsa run and to a plain resolver without salsa.

| Run | Wall | Re-run queries | Peak |
|---|---|---|---|
| Cold, compute everything | 0.27 s | 160,591 | 285 MB |
| Save | 0.22 s, 63 MB file | | 352 MB |
| Fresh process, load, no change | 0.41 s | 0 | 223 MB |
| Fresh process, a leaf file gains an import | 0.44 s | 3 | 226 MB |
| Fresh process, a hub's re-export is renamed (1,522 importers' origins move) | 0.45 s | 2,984 | 228 MB |
| Fresh process, the hub gains an unrelated definition | 0.44 s | 58, and no file's result re-ran | 224 MB |
| One live process, the same three changes | 0.027 / 0.042 / 0.024 s | 3 / 2,984 / 58 | 287 MB |

- **The bookkeeping is right and the change-dependent work is tiny.** The early stop works on real data: a hub that gains a definition re-runs 58 lookups, finds them equal, and stops.
- **A fresh process pays a whole-database load: 0.41 s here, more than computing this model from nothing (0.27 s).** Reading the file is 0.006 s; the time is decoding every slot and memo. It grows with the database (half the repo: 0.22 s), not with the change. There is no partial or lazy load, and nothing on salsa's main branch points to one. The real link stores far more per file than this reduction.
- After any change salsa verifies from the top down: about 160,000 memos in 0.024 s.
- Out of the box, load then change then query panics ("tracked function ingredients cannot be accessed before calling `init`", 0.28.5 and the main branch of Nov 9); calling each tracked function once after the load avoids it. No schema check across binary versions; postcard fails as a format; the book does not document persistence.

**The architect's reading:**
1. **Salsa is not the vehicle for reuse between processes.** It is the right tool inside one long-lived process: an editor server, a watch mode, a daemon. There a change costs 0.02 to 0.04 s at this layer.
2. **The spike names the rule any store for S2 must keep: a fresh process may read only what the change touches, plus a small manifest.** A store that has to be loaded whole loses to recomputation. So S2's answers are fetched by key, the reverse dependencies are looked up from the changed files outward, and nothing walks all memos.
3. **It also shows the upside is real:** on real data the set a change reaches is small (3, 58, 2,984 queries of 160,591), and the early stop keeps the 2,500-importer case cheap.
4. Python pack producers stay outside any such framework: their reads are invisible to it (the second opinion said the same).

## Code review of N4a + N6 (Nov 10, on 2ac1c21e243..5469719079c)

| # | Finding | Where it goes |
|---|---|---|
| 1 | Stored findings decode lazily, so a malformed row raises outside the store's guards: a traceback where a rescan was (D28) | N4a agent: check row shape at load; tests |
| 2 | A Python-engine namespace that is only read can be pruned under a running reader | N6 agent: a mark touched on open |
| 3 | `unpack` allocates `keys.json_len` bytes unchecked: a damaged row aborts the process (D28) | N6 agent: length check, miss |
| 4 | A record that does not decompress is extracted again on every run and never repaired | N6 agent: replace the entry, warn once |
| 5 | The prune now deletes other units daily, widening the list-then-unlink race with a run of an older build | N6 agent: re-read the mark before deleting |
| 6 | A one-key read decompresses the whole record under one lock | N6 agent: per-key frames (already in work), no lock across re-extraction |
| 7 | The status rule is written three times in `FindingTable` | N4a agent: once, with a test comparing the three paths |
| 8 | Four table methods have no caller | N4a agent: remove |
| 9 | `finding_keys()` and `query` build every `FindingRecord` to read keys | N4a agent: read raw rows |
| 10 | Two prune methods defined after their caller | N6 agent |

Verified by the architect's own reading: 1, 3, 8. Accepted on the reviewer's reading: the rest. None changes a result on the PostHog repo; 1 and 3 are D28 defects (a cache problem that would fail a run).

## N7 parts 2 and 3: per-file reuse is exact on what was tested, at name grain, and the packs block it (Nov 10, `docs/research/spike-n7.md`)

The same 33 commits, then 11 targeted mutations of the snapshot tree (a not-found name becomes found, a re-export deleted, `__all__`, a class gains and loses a base, a model renamed that strings name, a new `get_model` call, a facade function's annotation, an owners file, a body-only edit, a hub moved).

**Soundness.** With the interface and trace as the architect first defined them, the prediction missed in two places. With three widenings it missed no file in the 33 commits and the 11 mutations:
1. the trace holds the module an edge spells (the `__init__` an import goes through), not only its targets and its re-export chain;
2. a rule row is kept and invalidated under the files its identity names, not only under its site (a row about a new contracts module was sited in another module);
3. rules folded to packages or the whole graph (cycle, reach, coverage, package-view edge rules) are reused by the digest of the relation they read, never by file: their rows sit at a representative witness anywhere in the repo.

Labels that come from provider files (`product.yaml`, owners files) were covered only by a blunt rule: any non-Python change re-labels everything.

**Cost: the grain decides.**

| Per commit | Median files | Worst commit |
|---|---|---|
| Really changed | 4 | 47 files; 1.05 % of edges |
| Predicted, one digest per file | 7 | 3,686 files, 36 % of edges (a hub's interface moves, almost no importer changes) |
| Predicted, one digest per name | 6 | 361 files, 5.1 % of edges (a new field on a model class) |

**The packs are the blocker.** A pack step builds its whole output in one batch, and later steps read state built from the whole repo, so no read can be tied to an item. Reused per step, `posthog.drives` would rerun whole in 20 of 33 commits, `posthog.facade-facts` in 11, `django.models` in 4. Every one of the 292 pack reads whose answer changed named a changed file or a file whose interface changed, so the interface is wide enough; what is missing is producers that record reads per item.

**Whole-graph rules:** their relation digests at module grain moved in 17 of 33 commits while their rows moved in none. They would rerun in about half the commits unless the digest is taken at package grain (not measured: the agent's package mapping was wrong and it said so).

**Sizes of one tree:** interface data 87 MB as normalized JSON (525k name digests); traces 445k (file, name) entries.

**A surprise worth a look later:** the engine does not read `__all__` for star imports (mutation 3 changed nothing).

### D59 (the architect, Nov 10, night). What follows from the four spikes

1. **Prewarm by git hook (option S1 of that night's list): not pursued.** It helps one flow of five and storms without a guard (N8).
2. **Salsa: not the vehicle for the hook.** Its persistence loads the whole database per process (N9). It stays the right tool if Hoglint ever runs as a long-lived process (an editor server or watch mode).
3. **Stored answers with traces (option S2 of that night's list) is sound on everything tested and is the only route to a check near 1 s in a fresh process.** Its rules, from the spikes:
   - name grain, with not-found lookups and spelled modules in the trace;
   - a store read by key from the changed files outward, never loaded whole;
   - rule rows under site and identity files; aggregate rules by relation digest;
   - provider-file labels with their own trace;
   - an oracle in CI: the incremental result of a commit replay equals the full result.
4. **S2 pays only when the last whole-program consumer is converted.** While one pack step still needs the whole graph (`drives` reruns in 61 % of commits), the analysis cannot be skipped. So the saving arrives at the end of the program, not stage by stage, except for the rules phase.
5. **Option S2 is not started yet.** It is a program at least the size of the native port so far (the architect's estimate), so its scope is the owner's call, and a staged plan with a grounded size comes first.
6. **A product choice that would change S2's risk, the owner's to make:** CI stays the exact gate; the hook may be a fast check that is allowed to miss what CI then reports. That is not a cache problem under D28; it is a declared mode. It would let stages ship earlier.

### D59, corrected and extended after the staged plan (Nov 10, night; `docs/research/incremental-plan.md`)

- **Point 4 was too strong.** The architect wrote that S2 pays only when the last whole-program consumer is converted. The planner showed from the code that rules and packs can be reused before the analysis can: while the full link is in memory, a stored answer is checked forward by hashing what it read in the current snapshot. So the program has stages with value: an estimated 3.9 s to 3.3-3.5 (rule rows), 2.9-3.2 (aggregate rules, summary delta), 2.2-2.6 (packs per item), 2.1-2.5 (facade in the engine), then 0.9-1.3 s when the partial link lands. All estimates.
- **Size, an estimate from line counts of resembling code:** 13,200 to 20,700 lines for all eight stages, against 25,263 lines in 96 commits for the native round so far. The first five stages (exact results, 2.1 to 2.6 s) are about 40 % of that.
- **Three paths, not one:**
  - **A, exact and partial:** stages 0 to 4. A leaf commit at an estimated 2.1 to 2.6 s. No new store, no partial link.
  - **Full S2:** all eight stages, an estimated 0.9 to 1.3 s, exact.
  - **B, a declared fast mode for the hook, CI exact:** link and judge only the changed files with rules that read nothing a pack produces; an estimated 1,000 to 1,500 lines; the architect reads its time as about 0.8 to 1.0 s (the planner's 0.5 to 0.8 s is below the 0.55 s floor). It misses what packs, aggregate rules and unchanged files carry; CI reports those. Its lazy fact set and partial link are also what full S2's last stage needs, so it is not thrown away.
- **What the architect doubts until measured:** stage 1's saving (a forward check must digest 1.48 M edges per run before it can skip judging them), and B's coverage (measured on the N7 sample as part 4).
- **The architect's recommendation (the choice is the owner's):** build stage 0 (the oracle) and B, because B alone reaches the hook's bar soon and its parts are on the path to full S2; decide on stages 1 to 7 after B's coverage and the hook's use are known. If the coverage number is poor, A is the fallback and the hook waits.

### D59, the fast hook mode measured (Nov 10 to 11, night; `docs/research/spike-n7.md` part 4)

**A fast mode that links and judges only the changed files, with rules that read nothing a pack produces, sees 11 of the 88 findings that 33 real commits introduced (12.5 %); 9 of 84 in the 30-commit sample; 0 of 2,649 in the mutations.**
- What it sees: `facade-logic` 9 and `presentation-uses-facade` 2.
- What it misses in the commits: `export-shape` 29, `public-surface` 24, `facade-signature` 23, `no-product-lists-in-core` 6 (it reads `dst.exported`), `own-database` 1, `model-crossings` 1. So 76 of 88 come from the three facade and export rules, which read the facade-facts producer.
- Of the snapshot's 41,295 findings, 13 % are in rules the mode could run, 13 % in rules that need a pack, 74 % in aggregate, export and facade rules.
- One commit (a new product) carries 55 of the 84.

**So path B as defined is rejected (the architect).** A hook that stays silent on seven of eight new findings teaches people that it passes when CI will fail.

**What the number says about order (the architect):** the rules that fire on real commits are the facade and export rules. Their producer moves into the engine in N3b, which was already decided (D48). N3b is therefore the next engine phase, ahead of any reuse stage: it is a stage of every faster route, and a fast mode that includes the facade rules can only be measured after it.

**The architect's recommendation:**
1. N3b next.
2. Then the replay check (stage 0 of the plan).
3. Then choose the route, with two numbers that did not exist yet: what the first reuse stage really saves, and what a fast mode with the facade rules would see and cost.

## The owner's calls of Nov 11, and what follows from them

**The owner's calls.**
1. The hook's bar: the design targets a hook that runs on every commit in 2 to 3 s.
2. A subset in the hook: allowed (for example the staged files and everything related), if the lint quality is on par.
3. The repo (D15): Hoglint moves into its own repo.
4. The two cache trade-offs (bodies uncompressed, bound 1 GB): not decided.
5. The size of the reuse program is no obstacle. Open question: are salsa and "exact reuse, all eight stages" a fork in the road, and how does ty stay fast?

**D60 (the architect). The design targets a hook that runs on every commit in 2 to 3 s on a loaded laptop.**
- The check took 3.2 s (four threads) to 3.6 s (one thread) on a quiet machine; a loaded laptop or a low-power state moved times by about 1.4x, so the target needs about 2.2 s or less on a quiet machine.
- A hook on every commit adds bars that speed does not cover: memory of several checks at once (1.16 GB each), a cold first run, and a wrong block being worse than a miss (CI stays exact, so a miss is caught later; a wrong block stops a commit).
- A subset is allowed only with the replay check (S0) showing it reports what the full check reports for the commit.

**D61 (the architect). The road: exact reuse on Hoglint's own store, all eight stages; not salsa.**
- ty measured (0.0.80, the PostHog monorepo): one leaf file 0.08 s, a hub model file 0.21 s, four files 0.17 s, 30 to 140 MB. The whole repo on Nov 10: 9.9 s wall, 105 s CPU, 7.2 GB. It keeps no cache on disk. It is fast in the hook because it checks only the staged files and computes only what they need, from nothing, in each process. Salsa's memo pays in the editor server, which is a process that stays alive.
- So the lesson from ty for a hook is "compute only what the change needs", which is stage 7 (the partial link) and the owner's "staged files and all related". Hoglint needs more than ty for it: a ty diagnostic depends on what a file imports; a Hoglint finding also depends on who imports the changed file and on pack facts, so it needs importers and per-name interfaces on disk, read by key (S5, S6), and packs that run per item (S3).
- The fork with salsa is narrow and late: S0 to S5 are needed on both roads. They part at where answers live between two commits: on disk read by key (Hoglint's), or in a live process (salsa). Salsa's disk form loads whole (N9: 0.41 s to load against 0.27 s to compute the reduced model). Salsa stays possible later for an editor server, on S5's per-name queries.
- Order: S0 (replay check) and N3b first; then S3 and S5 side by side; S1 and S2 are reviewed again before they start, because a hook that may report only the affected files may not need every stored row S1 keeps.

**D15 step 2, done (Nov 11).**
- 256 commits were replayed from the tool's folder in the monorepo into this repo. Each kept the old commit's tree for the folder, author, committer, dates and message. In this repo they run from ebd8549ed7a to 461ef834c48.
- One commit was skipped, because it changed only the monorepo's root `hoglint.toml`.
- Checked: the head tree equals the old folder's tree; 256 of 256 pairs are equal in message, people, dates and tree; fsck clean; 206 files.
- Lesson: when extracting history from a partial clone, pack only the objects the new history reaches.
- Still inside the new repo, to move out later (D15): the PostHog preset (`presets/posthog.toml`) and pack (`hoglint/presets_py/posthog`, 2,229 lines). After N3b only `drives`, the owners provider and the name lists remain to move.

**D61, the order settled (Nov 11, the architect).** The architect wrote above that S1 and S2 get a second look. Done: they stay.
- S0 to S4 alone are the plan's alternative A: an estimated 2.1 to 2.6 s per leaf commit, exact, with no reverse index and no partial link. That already meets the owner's 2 to 3 s bar with the fewest new ways to fail. S5 to S7 are the stretch to about 1 s.
- S2's counts per identity are needed in any case: a ledger line's growth is a count over the whole repo, so a check that judges only the affected files still needs the stored count of the others.
- S1's forward check is partly scaffolding (stage 7 replaces "digest every file's edges" with traces), but its stored rows are what stage 7 assembles its output from, and it is the fallback if stage 7 fails its stop rule.
- Waves: 1 = S0 and N3b (running). Then T1 alone (types and lint config). 2 = S1 (rules), S3 (packs), S5 (link), three disjoint areas, each build agent working apart so that no agent commits another's files. 3 = S2, S6. 4 = S7.

**Open, from the every-commit target (the owner's calls).**
- What the hook does when Hoglint itself fails (an engine error, a missing wheel): block the commit, or let it through and leave it to CI.
- Memory: one check peaks at 1.16 GB; several agents committing at once multiply it. Stage 7 should cut it; by how much is not measured.
- The first check after a pull re-reads every changed file (a cold start costs more than a warm check).

**D62 (Nov 11, the architect). N3b's scope corrected: a contract surface exposes the whole signature of what it hands out.**
- The N3b agent stopped before coding and showed that the architect's brief (and D48's summary) was wrong: with the facade producer out of a check, 2,946 findings go (`facade-signature` 2,772, `export-shape` 174), not only those of the "three additions". 1,540 are findings on builtin types (`builtins.dict`, `builtins.object`), which core drops from every signature and only the producer supplied. `docs/research/facade-facts-map.md` lists "builtins" in its overlap table; the D48 summary lost it.
- Also found: every producer-witnessed `facade-signature` identity has `-` in place of the callable (1,673 of 2,738 ledger lines), because the identity reads an attr the producer's rows do not have; 286 findings are double counts of a core finding, and 33 name a type by an alias of the origin core already names.
- Decided:
  1. in the modules of a surface whose shape makes signatures part of the contract, core exposes every slot with every type name, builtins included;
  2. the identity names the callable (the `-` was a defect);
  3. the double counts are removed as a named class;
  4. "hands out" keeps the producer's rule (`__all__`, `import x as x`, lazy names, and every import of a module with no top-level function), kept apart from the export primitive's "every module-level import";
  5. handed-out dataclass-like classes get their field slots at the surface.
- No policy changes hands: the same real findings exist after it. One policy question comes out of it for the owner: the "module with no functions hands out every import" clause makes `frozen` a re-export of every contracts module; the agent counts what that clause accounts for.
- Lesson for the architect: a brief built on a summary of a map inherits what the summary dropped. The agent's first step (take the producer out, diff the findings) is the check the architect should have run before writing "three things".

**D62, continued (Nov 11, the architect): what the engine's own rows add beyond the producer's.** The N3b agent paired all 32,060 producer `exposes` rows and classified all 2,946 gone findings (identity 1,904, `param:` to `field:` 554, duplicates 312, same identity with another witness 165, origin name 11). Four kinds of new core rows had no partner. Decided:
- **C1 accepted:** `dataclass_decorators` is a global truth, so every `@frozen` and pydantic dataclass in the repo gets its non-builtin field rows (5,054 edges, no finding).
- **C2 held back, the owner's call:** field slots of a class the facade hands out but that is defined in another module (1,742 rows, 94 new findings). The architect's amendment assumed the producer did this. It did not, so it widens the rule's reach. Taken out of the phase, kept as a patch with the list.
- **C3 accepted:** a slot typed with a module-level alias names the alias and its expansion, as core already does on a function's own slots. The producer named only the expansion. About 69 new findings; the architect does not copy the producer's special case into core. (Reversed by D70 in the last section.)
- **C4 accepted:** a decorator is resolved, not matched by spelling, so `dataclass as stdlib_dataclass` counts (330 builtin field rows, some new findings).
- **Correction on record:** an earlier statement that no finding is added or dropped was wrong. C3 and C4 add findings the producer missed.

**D63 (the owner, Nov 11). The facade signature check covers the fields of a class the facade hands out, wherever the class is defined.**
- The owner's reasoning: a product may keep its classes in its own modules and import them thinly into the facade, as long as the layers still hold; so the check is switched on.
- So C2 of D62 goes in: 1,742 rows, 94 new `facade-signature` findings in 18 products. A new field of that kind is flagged from then on.
- The architect's, with it: where a class is defined is the product's choice, so no check of a contract may depend on it. The same already holds for functions.

## Code review of N3b (Nov 11, on 4328924..7f26c49)

Ten findings on how core derives the slots of a contract surface. None shows on the PostHog snapshot's tables as an engine difference; they are inputs PostHog's code does not hold, and gaps both engines share. A fresh agent fixes nine, test first in both engines; a finding whose test cannot be made to fail is rejected.

1. A handed-out def read from the wrong file when a module has a `.pyi` twin or a duplicate module name: a Rust panic or another def's slots. Fix.
2. The two engines read a type alias's value from different files with a stub twin. Fix.
3. An alias is expanded only when assigned in the module that uses it; an imported alias hides its inner types. Fix (the architect's reasoning: where an alias is defined must not change the verdict, the same reasoning as D63). New findings expected; counted.
4. `__all__` read only in its plain form; the annotated form, `+=` and concatenation are ignored in silence. Fix: read them; an unreadable `__all__` leaves a marker (unknown is never clean).
5. A handed-out name that cannot be followed gets no row; star imports are skipped. Fix: an unresolved row; a star import hands out its source's public names.
6. `self` and `cls` left out by name in any function. Fix: by position in a method.
7. A dataclass exposes only its own body's fields, not inherited ones. Fix: fields along the MRO. New findings expected; counted.
8. One fact written at two modules of the same product's surface (the architect's count: 108). The architect had left it; the reviewer is right that the ledger then counts both. Fix: when the origin is a module of the same surface, the origin alone reports it.
9. Wasted and unbounded work in alias expansion and field maps (an exponential case). Fix: one map per file, a memo, a bound.
10. The "module with no functions hands out every import" clause also catches imports that a class-only module merely uses. Not changed then: counted first, then the owner's call, because dropping those findings narrows what the old producer reported.

**D64 (Nov 11, the architect). Two follow-ups to the hand-out rule.**
- A module with no top-level function hands out an import by that clause only when its own code does not refer to the name. `frozen` (a decorator in 20 contracts modules) made 60 findings about its own signature; 26 more were classes and functions the module only uses. A product can still hand such a name out on purpose with `__all__` or `import x as x`.
- `__all__` built from a module-level literal (`sorted(_LAZY)`, `list(NAMES)`) is readable. The 8 unresolved rows the review fix added were all that idiom.

**D65 (the owner, Nov 11). A preset may name the models that may cross a contract surface.**
- A preset may hold a named list of models that are allowed to cross a contract surface. A rule by ownership ("any model core owns") is not enough, because a model that core owns today may later move into a product and would then pass a surface unchecked.
- Which models a company lists is its own policy and is not published.

**D66 (the owner, Nov 11). The ledger must not carry noise forward; the findings get a triage first.**
- The owner decided that the ledger must not grandfather noise, while real problems the work surfaced are handled.
- The architect's reading of it: a ledger line means real debt someone chose to carry. A rule whose findings nobody would fix is wrong and changes, so its lines vanish and are not accepted. Triage comes before the first ledger write. Verdicts per kind of finding: real (crucial ones named), noise (the rule change and how many lines go), tool defect.
- The policy changes that come out of a triage are the owner's to approve. The method is in `docs/design/10-findings-triage-method.md`. The triage reports are not published; shares are given there in general terms.

## How existing findings are carried: a trap the architect walked into, and the second opinion (Nov 11)

**The trap.** The question was whether rules can be turned off as in ruff, and whether zones or levels could cover the valid part of a noisy rule. The architect proposed a new ledger model: strict at a level, and below it only a count per rule and product. The owner turned it down: under a count, a product may never get better and can even get worse.
- The design of Nov 4 to 9 had already weighed it (`docs/research/data-model.md` sections 9 and 16, `docs/research/adversarial-reviews.md` items 4 and 9, `docs/research/prior-art.md` F3): one ledger line per (rule, identity); equality with the scan, so a fixed finding must leave the ledger; growth per growth key against the merge base, so new debt from code fails; move admission only when the same couplings existed. A count cannot see a swap and has no line to go stale.
- Lesson: a long chronological log is easy to answer from memory instead of from the decision. **Rule from then on: before proposing a change to a decided design, read the decision and its alternatives first, and say in the proposal what was decided before and why.**
- D66 (no noise in the ledger) is met at the rules, before the first ledger write, not by weakening the ledger.

**Scoping a rule instead of turning it off.** Whether a rule such as "objects passed without types" flags across the codebase or can be limited in config, for example to presentation code only. It can, and it is: `facade-signature` selects `src.zone == 'facade'`. Rules select on zone, tier, context and shapes per export. Not built: selecting on a product's level or claimed maturity.

**The second opinion** (`docs/research/second-opinion-ledger.md`; the architect's view was written first).
- Agrees: a precise per-identity ledger; do not baseline the current output; counts never as the sole protection; zones say where a rule is right, levels recognize progress.
- **Finds a hole, which the architect confirmed in `hoglint/ledger/growth.py`:** growth is `after <= before` per growth key, and most growth keys have no source package (`model-crossings`: `dst.symbol, edge.label`; `public-surface`: `dst.symbol, edge.kind`; `facade-signature`: `dst.symbol`). A coupling removed in product A pays for a new one in product B. The promise was "no net increase per target", not "no product gets worse".
- Its test for a scope: "Would this code remain acceptable here after the migration is finished?" Yes: scope the rule. No: debt. Unresolved: keep the rule experimental.
- A rule's states: off, experimental (own report, no ledger, no blocking, no evidence for the test skip), enforced. Promotion by hand with a review date; no automatic demotion or activation.
- A ratchet preserves improvements; it does not cause them: a few named migrations with an owner each.
- One logical ledger; store it in shards per source product; never per file or per team.
- For a hook on every commit, with agents writing code: config changes are not neutral (a semantic policy diff); the repair path must not be "regenerate the ledger"; "boundary rules passed" stays apart from "safe to narrow tests".
- Against itself: complexity. Launch fewer trustworthy rules.

**D67 (the architect's proposal, the owner's to decide because it changes what the ledger promises): growth is judged per product.** Every growth key gains the source package. Moves inside a product stay free; a coupling that moves to another product needs the move admission or a review.

**Decided by the architect:** the count-based ledger is withdrawn. A rule gets an off state. The hook's messages never suggest regenerating the ledger.

**D67 (the owner, Nov 11). Growth is judged per product.** Proposed after the second opinion. Every rule's growth key gains the source package, so a coupling removed in one product no longer pays for a new one in another. Moves inside a product stay free; a move across products goes through move admission. To build: a growth key may name `src.package` also where the identity holds `src.module` (the growth columns were identity columns), and the preset's growth keys change. It goes into the next engine phase with the triage defects.

**D68 (the owner, Nov 11). The record is versioned, and a public version lives in the Hoglint repo.** The owner decided that the working notes are versioned and that a public version of the record goes into the Hoglint repo, so future agents and engineers have the learnings and the earlier research, as much of it as possible.
- To do, after the record by topic is compiled: the repo gets `docs/` with the design record by topic, the list of traps, the decision log, and the earlier research (data model, prior art, reviews, spikes, second opinions), plus an `AGENTS.md` that sends an agent there before it proposes a design change.
- The architect's rules for the public form: no person's name (the owner is "the owner"), no local paths or session links, no finding about PostHog's code that is security-relevant, and PostHog-specific policy and the triage reports are not published.

**D69 (Nov 11, the architect). Stage 1 is not built: a forward check of rule rows costs three times the judging it would skip.**
- Measured by the S1 agent before building anything (its step 1; the key code kept as a patch; branch unchanged). 61 trees, about 4.57 M judged rows per tree in 22 per-row rules.
- The hit rate is fine: 99.87 % of row keys and 99.99 % of label keys are unchanged between a commit and its parent (worst: the hub move, 95.6 % by row).
- The cost is not: computing all row keys takes 2.1 to 3.0 s on one thread; the native `judge` calls they would replace take 0.66 to 1.0 s. About 1.0 s against 0.3 s on four threads. Judging reads few fields per row and stops early (0.15 to 0.2 microseconds per row); a key must read and hash every input of every row.
- So the architect's doubt in the plan's notes was right, and the plan's line "3.3 to 3.5 s after stage 1" is void. **Reuse of rule rows pays only when unchanged rows are not read at all: traces and the partial link (stages 5 to 7).** Stage 2 (relations over stored rows) falls with it in its "full graph present" form.
- The reads of a judged row are now listed in full in the agent's report (not published): stages 5 and 6 need exactly that list.
- A side finding to use at once: in the rules phase `judge` is only about half of the CPU. The coverage rule's adapter reads turbo and package JSON on every check, and the ledger's equality check and other Python around the rules are the rest. The architect's profile of Nov 10 had the same items and left them "for a later phase on the check's shell". That phase starts now (P1).

## The record by topic, and what compiling it showed (Nov 11)

**The record.** An agent compiled a record by topic from this log, the plan, the data model, the design page and the reviews: a README, twelve topic pages and a list of traps. Its public form is `docs/design/` (index: `docs/design/README.md`). Read the topic page and `docs/design/traps.md` before proposing a change to a decided design. The spikes, the briefs and some studies were not read in full for it; the README says so.

**Contradictions it found in the architect's notes, settled here.**
- **D70 (the architect). An alias whose expansion is known is not a finding.** D62 accepted the alias-name rows as findings (class C3, 114 of them). The triage showed they are noise: 385 `facade-signature` findings report an alias as an unknown type although its expansion is known. Reversed, and fixed with the other triage defects. This log did not record the reversal until then.
- **The cycle rule stays as decided (owner, Nov 5 and Nov 9): new or growing package cycles block, the existing cycle is recorded.** The triage called its 349 findings noise and proposed "advisory". A recommendation to drop the rule repeated the count-ledger trap: it did not name the earlier decision, and it was withdrawn. The owner had also decided on Nov 9 that every rule family blocks and that "advisory" was turned down as a way to start rules.
- **The fact cache is 321 MB** for the PostHog monorepo (layout 4, measured in the architect's verification round before the repo move). "305 MB" in "D57, closing notes" was the layout 3 number.
- **The PostHog pack's home:** `docs/research/native-engine-design.md` sections 4 and 9 still move it into the Hoglint repo. This log reversed that on Nov 10 (drives stays a Python plugin in the monorepo; owner, Nov 10). The log is right; the design page is history.
- **`featureflag-relations`:** a note of Nov 10 says to write its missing classification file; the triage says to retire the rule because a test in the monorepo already enforces the same. Open, the owner's.
- **Ledger identity grain:** the question (Nov 4): is a finer grain more future-proof? It was left for deliberation. The module-level default stayed after spike D, with no later decision. Open.
- **The level ratchet** (a product that holds a level cannot drop) works through the ledger's level lines and the equality check. No decision entry said so. Recorded here.
- **A rule's states:** only "off" is decided (the architect's; owner, Nov 11, for rules that are not ready). "Experimental" is the second opinion's proposal, not a decision.

## A model class registered into another package (Dec 1)

**D100 (the owner). A model class registered into another package is a crossing.**
- A product registers its models into a core registry by calling a function (`register_model("Action", Action)` in an AppConfig's `ready()`). Core then works with the model classes with no import edge, so no rule saw the coupling. The model repository held it as the wanted case `IN02`.
- Built (Dec 1): the Django pack's `installs` producer writes a `reference` edge with the shape `registered` for each model class a declared hook's call hands on, from the hook's module and def to the model, at the call's site. The crossing rules judge it as an import of the model by the hook's module: `public-surface` past the export, `model-crossings` through it. No config key: the `[django] hooks` list names the registration points, and a model is never a callable. The record is in `docs/design/04-rules.md`.
- The builder's choices, for the owner to confirm: the edge's module is the hook's while its path and line are the caller's; the finding's message is `public-surface`'s ("names"); a model held in a variable is data and makes no row, as any data argument of a hook (Nov 17).

## The locks (Dec 1)

**D127 (owner, Dec 1; Codex review accepted by the owner's driver). Four locks on the crossings, blocking with the release.**
- A: a new use may not bypass an export of the same object. B: a source package with no crossing keeps none. C: a removed crossing stays removed, through `removed:` records in the ledger. D: core takes no new product internal.
- No switch, no level, no per-product setting. Nobody waits on another team: the fix for B and D may be a facade function of the target added in the same change. No shadow period; the gate is a full replay of a month of master.
- From the Codex review: A judges the growing identity's own rows, and an import of a whole module is offered what an export offers of its names; B starts a new package at zero, inherits only through a whole-package rename, and reads package existence from every module; C is retained against the base ledger, never deleted by a tool, and a needed comeback is a reviewed exception; D admits a move only when the base rows were core too; the summary protocol reader also reads protocol 6, and a base without lock rows is judged under the head engine and policy on both sides.
- Design and replay plan: the locks plan v3 (not published).

## The watched evidence for its readers (Dec 1)

**D128 (the architect, Dec 1, for the owner's PostMono end state, step L1). In `hoglint watched`'s closure and group graph, a file's group is the zone root it sits under, not its group label.**
- The readers (the test selector and the merge-lane script) placed a file by its directory, `products/<x>/`, and the evidence replaces what they computed, so it places files the same way: the group of the zone root above the file (`[zones] within`). A file under no root is in no group, like core.
- A label-based lookup differs in two shapes: a package the label gives a product but that sits outside its directory (`ee/billing/` in the PostHog preset) joins the product's closure and adds edges; a watched file under no root brings the files with its label that it imports. Neither is in what the readers computed.
- The graph holds every group a zone root names, not only the level's: the lane script reads every product directory in the map.
- The watched files keep reading the label (a path belongs to the group of its module); only the closure and the graph read the location.
- The model repository's case: `WA24`.

## The locks after the November replay (Dec 1)

**D129 (the owner's driver, Dec 1, from the replay of every tenth master commit of November: 861 windows, 398 unique hits, 276 real, 122 false). The engine misreads the replay found are fixed; three shapes stay as written limits.**
- Lock C blocks a comeback only: a key with a removal record that has no row at the base and rows at the head. Before, it blocked every head row on a recorded key, so once a comeback landed, every later change blocked on the same row.
- Lock D judges at the origin. The replay's largest false family (108 hits, PostHog #128210 and #138045): core imported a product object through a core re-export (`posthog.models`, the Temporal worker's module), which makes no `public-surface` row, then from the product's path, which does. The PostHog preset gains `core-internals`, an advisory rule with no ledger that asks `public-surface`'s question for core sources at the origin; `[locks] crossings` names it, and lock D reads only the crossings rules judged at the origin (`core-internals`, `model-crossings`, `get-model`). Respelling a coupling takes nothing new, and a new use through a core re-export is a new coupling, which closes the loophole the v3 plan named ("a new caller of an existing core re-export makes no crossing row"). The config check fails a `[locks] core` with no crossings rule judged at the origin.
- The crossings rules that judge a name (entrypoint) get offers, as lock A's rules do. Outside lock A's rules, a row whose object an export hands to its source counts for no lock: a core re-export of an object the facade exports is no internal. A use-shape rule (`model-crossings`) gets none, so exporting a model is still no fix for a query on it. In a bypass rule the offer stays what lock A judges.
- An exception allows a coupling: a row whose identity, under the same identity columns, an exception allows in another crossings rule counts for no lock either, so a core import that `public-surface` reports and `core-internals` judges needs one exception, not two. The new-crossings report lists each coupling once, and never one a lock blocks.
- The locks judge couplings, not statements (6 hits). A, B and D ask whether an identity is new, and whether a key gained identities, never whether a count of rows grew: one more import or mention of a name a module already uses passes. Lock C's records keep the growth key.
- Lock D keeps covering core tests (the owner, Dec 1): core tests may not import product internals either.
- Written limits, no fix (8 hits): a symbol moved between modules inside the target product is a new identity (4); a move into a product is never admitted (3); an edge kind changed to a safer one is a new identity (1).
- A limit kept: a product source that names another product's object through a core re-export makes no `public-surface` row, so the new-crossings report cannot show it; `model-crossings` still judges its ORM uses at the origin.

## The locks after the second November replay (Dec 1)

**D130 (the owner's driver, Dec 1, from the second replay with the D129 build: 290 unique hits, 21 false). Two engine misreads are fixed; one shape stays a written limit.**
- A registration is not lock D's case (12 hits; PostHog #128984, #132550, #134475, #133898). A product's AppConfig hands its own model to a core registry (`register_model("Action", Action)`, D100's `registered` edge from the registry's module). `core-internals` counted that as core using the model, so lock D blocked PRs that removed core's direct imports of the model. Registration is product-initiated: it shows as a crossing (`public-surface` past the export, `model-crossings` through it, with the shape `registered`) and stays in the ledger, and `core-internals` leaves the shape out, so lock D does not judge it.
- A lazy export is an export (1 hit; PostHog #129511). The signals facade moved `SignalRemediation` from an import to a module `__getattr__` (PEP 562), so the engine saw no hand-out and an unchanged core test import of the name lost the facade's offer and became new to lock D. The lazy-map reading now also reads a `__getattr__` that maps literal names to imports: an `if` comparing its parameter with a string literal, and a run-time `from <module> import <literal>` inside it (`==`) or after it (`!=`). Any other body shape hands out nothing, as before (fail closed). The core link now asks the extractor for `branches`, keeps the `if`s in a def that compare a name with one string literal, and digests them, with their lines and the lines of that scope's imports, into the top-level def's interface entry, so a reused answer still equals a full run.
- Written limit, no fix (1 hit; PostHog #133605): a HogQL table definition moved from core into a product facade, so an unchanged core test that uses it now names a product object, a new identity. The earlier limits stand.
- A limit kept: a registration that names the model through the product's own facade makes a `model-crossings` row with the shape `registered`, which lock D still reads. The replay had none.
- The model repository's case: `IN02` loses its `core-internals` row; `tests/model_repo/test_hook_output.py` holds both replay shapes (`registration`, `lazy-export`) as compare outputs.

## The reading gaps (Dec 2)

**D131 (the architect, Dec 2, on the owner's direction "fix the engine reading gaps for all rules"). Four import forms that reached first-party code with no edge are edges of existing kinds, read for every rule.**
- The attackers of 0.3.0 passed every rule, not only the locks, with forms the link read as no coupling at all (the locks scrutiny of Dec 1, not published). Codex ranked the forms by simplicity and reach (the v4 answer, point 3, not published); they are built in that order.
- An attribute chain through a module alias is a `reference` edge when what it reaches lives in a first-party module the file does not import itself: a submodule through a parent package, or a name the module re-exports. A name the module defines stays its import's use, so no edge rule without `uses_at_import` gains a second row per imported module's function. A literal `getattr(alias, "name")` reads as `alias.name`.
- `importlib.import_module("m").f` and `getattr(importlib.import_module("m"), "f")` are a `dotted-path` edge to `m.f`. The extractor now writes a literal `getattr`'s step in a string's escape path as `.f`, as it already did in a name's chain; the fact cache re-extracts once.
- A star import of a first-party module is one `import` edge per name it binds, in every module, as it was in export modules; outside an export module a name the module binds itself is left out. A source whose names cannot be read is one unresolved `import` edge to `<source>.*`.
- The Django pack follows `import_string(settings.X)` and `importlib.import_module(settings.X)` to what the setting holds, when the settings modules bind `X` once to one string literal, or, when none binds it, Django's defaults do: a `dotted-path` edge from the caller, attr `setting`. Any other setting is an unresolved `dotted-path` edge at the call. Core names no framework: the settings object and `import_string` are the pack's.
- Written limits: a module bound to a name and read later, `__import__("a.b").b.f`, a dynamic `__getattr__`, a computed string, a setting read any other way or set at run time, `exec` and `sys.modules[...]` reads. A computed `import_string` argument outside the settings form keeps its old reading (strings of the file become path places, no item); making it an item is a wider change, for the owner.
- Not in this decision: a discovery-excluded first-party module an import reaches still makes no row (lock A attacker, finding 3), and a module in a migrations package used as a relay (findings 4) is a rule question, not a reading gap.
- Measured on the PostHog snapshot of Dec 2 under the Hoglint preset (`bin/prove --real`, base 1e94e82): 1,969 new `import` edges (star imports, 1,575 of them `posthog/settings/__init__.py` binding each setting), 2,364 new `reference` edges (4 more moved only in their `up` attr, the `getattr` step; 1,800 of the new ones read inside `warehouse_sources`), 16 new `dotted-path` edges (13 setting loads: 12 `SESSION_ENGINE` in tests, one `EMAIL_BACKEND` read from Django's defaults; 3 off literal loaders, 2 of them in migrations). Findings: `core-internals` +1 (a star import in `ee/hogai/utils/types/__init__.py` binds a product model, `Conversation`); one `no-new-package-cycles` message names 106 edges instead of 103. No unknown, no incomplete item, no level moved. The forms are rare in PostHog today: the edges close ways around the rules, they find little debt.
- The model repository's hook goldens move by the new cases' rows; the stale-ledger scenario's star import of a facade module now binds the facade's public names that it does not hand out. Under `core-internals`, which judges at the origin (D139), that gives one finding: `facade.api.widget_page`, a re-export of the product's own view; the third-party exceptions the facade imports give none. The sixty-findings scenario imports the test modules by name to keep its rows.
- A setting's value read by a settings-fed load moves a pack edge in an unchanged caller file: one more pack read the predictor does not see (`hoglint/native/predict.py`, "What it does not see"). The step is no memo item, so every run computes it.
- The model repository's cases: `RF01` to `RF05`; `tests/native/test_read_gaps.py`. The record is in `docs/design/04-rules.md`.
- Correction (Dec 2): the path through Django's defaults never resolved in 0.3.1. Third-party files were extracted with the lite kinds, which had no `binds`, so every default counted zero bindings and stayed unknown. The measurement above counted the `EMAIL_BACKEND` load as a new edge, but it was unresolved (PostHog's `posthog/email.py`). The lite kinds now include `binds`; the model repository's case `RF06` holds it.

## The locks as rules and a ledger feature (Dec 2)

**D132 (owner, Dec 2). Locks A and D become blocking rules with the ledger; locks B and C a small ledger feature (`removed:` records). `[locks]` is gone.**
- The owner's words: "A and D become blocking rules with the ledger; B and C a small ledger feature (removed: records)".
- Why: a blind design review of 0.3.0 found that a ledgered blocking rule already does what locks A and D did, except two things (an exact offer filter and refusing some moves), and that most of `[locks]` existed because PostHog runs `public-surface` advisory with no ledger. Three attackers reproduced 24 bypasses of 0.3.0's locks (not published). Codex agreed with the direction and named two verdict changes to settle on record (D134, D135).
- Built: `facade-bypass` and `core-internals` in the PostHog preset (D139); `removals = true` on a rule with `ledger = false` keeps removal records and clean packages (D136, D137); the rule key `offered` filters an entrypoint rule's rows by their offer. A config with `[locks]` fails and says what took its place. The summary protocol is 8 (no lock rows; a removal scan and the rules with `offered = true`); a reader reads 6 and 7 too.
- Standing: no switches, levels or per-product settings; nobody waits on another team; blocking from the day it ships; no new CI workflow.
- Measured at real size (the architect, Dec 2; PostHog master of Nov 30, 12:00, against Dec 2, 07:16, under PostHog's preset copy with these rules laid over it, both sides on this engine): the first ledger write adds 1,902 `core-internals` lines (1,076 of them in test modules) and 403 `facade-bypass` lines. The two days of master then block on 19 growth keys of `core-internals` (most of them in core tests) and 1 of `facade-bypass`, owe 1 removal record, and hit no clean package and no comeback; 26 new crossings are listed for their targets' owners; `compare` exits 1.

**D133 (owner, Dec 2). A change that loosens policy is not judged under the base branch's policy.**
- The owner's words: "introduces unnecessary complexity and iirc I was against it earlier already".
- A same-change policy change (a rule dropped, an allowance widened, the ledger moved) is caught by the required code-owner review of the policy files, not by the engine.
- So removal records and clean packages judge base code and head code under the head's engine and policy (the architect, under this decision). Growth by attribution (D9) is unchanged: it already scans head code under the base engine and policy, and nothing new is built on it.
- Retention of removal records reads the base ledger at the path the base's own config names: that is stored history, not base policy (Dec 1 attack BC2 moved the ledger to drop its records).

**D134 (architect, Dec 2). An export a change adds explains growth in files it does not touch.**
- Codex named the verdict change: with lock A as a rule, adding an export makes every old internal import of the same object a `facade-bypass` finding, though no importing file changed, and growth would fail the change that adds the export.
- Decided: growth of a rule with `offered = true` passes, listed for review ("old couplings an export this change adds makes findings"), when no witness of a grown line sits in a file the change touches; `check --write-ledger` records those lines without `--record-growth`. A new caller is in a touched file, so it fails.
- Why: the export is a step forward and the couplings are old; blocking it would make its author move other teams' callers.
- Limit: a change that turns a wrapper of a module the change touches into a re-export can make a new coupling in an untouched importer of it; it is listed for review, not blocked. No attacker found it; it takes a deliberate edit.

**D135 (architect, Dec 2). Move admission is unchanged; a product file moved into core is an admitted move for `core-internals`.**
- Codex named the verdict change: 0.3.0's lock D admitted a move only when the base row was core. Ordinary move admission counts every edge a rule's kinds and contexts read, reported or not, so a product file moved into core is admitted, listed under "admitted moves (review)".
- Considered: count only a rule's rows as its couplings. That restores lock D's answer, and also stops admitting a file moved into another product that now crosses (`tests/rules/test_compare.py` admits that move today; D67). Tried and reverted: it changes move admission for every rule, which is the owner's call, not part of this change.
- Open for the owner: whether a move admits only the couplings the rule reported at the base.

**D136 (architect, Dec 2). Removal records key on the resolved coupling.**
- A record is `removed:<rule><TAB><package><TAB><origin><TAB>1`: the source package and the object the code resolved to (Codex, point 4). 0.3.0 keyed on the growth key, the spelling, and an alias, a re-export inside the target, another edge kind or a module import brought the coupling back unseen (BC3).
- A head row uses a record when its origin is the recorded object or a module or package above it. A comeback (a head row on a base record no base row uses) blocks; so does a record the head ledger adds while a head row uses it (BC6, a merge of two changes that pass alone).
- Records follow verified module and whole-package renames; a record whose object is gone stays. A coupling that leaves the rule because an export now offers its object is no removal (it is a row of a rule with `offered = true`).
- Written limit: canonical resolution is no permanent object identity. An object deleted and created again under the same name is the same coupling; one that comes back under another name is new.
- Considered and rejected: a package-pair key (Codex: bans unrelated future couplings; needs an owner's decision).

**D137 (architect, Dec 2). Clean packages, computed per rule with `removals`, no stored state.**
- Base count 0 and head count above 0 blocks; a new package starts at 0; only a verified whole-package rename inherits; a dirty file moved into a clean package blocks; a base row an exception allows, or one the rule could not tell, is not zero.
- Where it adds protection: only for a rule whose own findings do not block (PostHog's advisory `public-surface`). A blocking ledgered rule already fails a clean package's first row as growth.
- Per rule, not across rules as 0.3.0 counted: simpler, no state across rules, and stricter (a package with only model-crossings debt is still clean for `public-surface`).

**D138 (architect, Dec 2). An exception of a rule with `removals` matches every identity column.**
- Codex, point 6: a partial match lets later couplings back without review (attacks D7, A7). For a rule with removal records an exception is the comeback path, so it names the whole coupling; a partial one is a problem the check fails on.
- Not extended to every rule: exceptions with partial matches on blocking rules stay as they are (owner, Nov 9), a question for the owner.

**D139 (architect, Dec 2). In the PostHog preset, `facade-bypass` judges at the origin and owns what an export offers, and `core-internals` blocks with a ledger.**
- `offered = true`, endpoint `origin`, allowed only through the export of the object's own package, so a relay through another product's facade (A2), a core re-export (the D129 limit) or a module the rules leave out (A4) is a bypass.
- The growth key is the identity: a removed bypass pays for no new one (A6, c07). The fix is always safe.
- `public-surface` and `core-internals` take `offered = false`, so one rule owns each coupling. An export offers only objects of its own package label (A5).
- Verdict change: a new use of a core re-export of an object the facade exports was no internal for 0.3.0's lock D; it is now a bypass, fixed by importing from the facade.
- `core-internals` blocks with a ledger, tests included (owner, Dec 1); the dotted-path exclusion in tests is narrowed to patch targets (D4). Growth key `dst.symbol, edge.kind, src.package, src.testcode` (D8). Allowed only through the product's own export. Registrations stay out (D130). Its fix is a facade function of the target added in the same change; a use through the product's export is clean, so this is no ban on core depending on products.
- `public-surface` leaves core sources naming a product object to `core-internals` (a registration aside), so one core coupling is one finding and needs one exception, not two as with 0.3.0's shared exceptions.

## Relays through modules no rule judges (Dec 2)

**D140 (the architect, Dec 2, on the owner's direction "fix the engine reading gaps for all rules", with the locks as plain rules). A discovery-excluded module is no silent bridge: the engine says which modules discovery excludes and where a module's own code runs, and a rule asks where an import lands.**
- The locks scrutiny of Dec 1 (not published, finding 3 of lock A): product code imported a name from a file under an excluded eval tree, which re-exported another product's internal. The import resolved through the excluded file to the internal, but its surface was the product's own module, so `public-surface` passed it, and the excluded file's own import was read by no rule. Hook and compare exited 0, with no row and no unknown.
- Two options were named. An import into an excluded path as an unknown or incomplete row in core: the engine resolves names through an excluded file, so the destination is known, and turning the edge unresolved would lose it; the rules that read an unresolved edge as incomplete (the cycle and direction rules) would then fail every PostHog run on the tests and commands that import its eval trees by design. Keeping excluded files in the graph and dropping them only as rule sources: the relay's own import would still be judged by no rule, so a rule judged at the module the code names passes the bridge all the same, and every excluded file's edges would join every table. Neither closes the hole alone; both need a rule that asks where the import lands.
- So the smaller change: two built-in endpoint attributes, `excluded` (`[discovery] exclude` holds the module's file) and `module_context` (where the module's own code runs, from its path and `[discovery] tests` and `migrations`: `test`, `migration` or `prod`, with `type_only` for a stub). They read the path and the config only, as `door` does, so the change predictor needs nothing new. The link keeps each file's context from its path (`Link::file_contexts`), analyzed or not. Core names no framework: the migration context is core's discovery list.
- An excluded file stays what it was: names resolve through it and no edge starts there. No rule in core reads the attributes; a config that excludes files and wants the bridge closed needs a rule that reads them, as the PostHog preset's does (D141). A config without one still has the bridge: a written limit of exclusion, as for a context a rule leaves out.
- `tests/native/test_relays.py` holds each relay and its clean neighbour, with no framework in its config.

**D141 (the architect, Dec 2, same direction). A migration or history module is no relay: the PostHog preset's `unjudged-imports`, blocking and ledgered, judges the imports of modules whose own imports no rule judges, excluded files included.**
- The scrutiny (findings 4 of locks B, C and D, and "a wrapper in a history or migration module"): a `_helpers.py` in a product's migrations package (Django's loader skips a leading `_`), `posthog/clickhouse/migrations/helpers.py` (history by label), and a `_` module in `posthog/migrations/` each imported another product's internal, and code outside imported the helper. Every crossing rule leaves migrations out by context and history by label, so the helper's own import made no row, and the consumer's import of the helper crossed nothing.
- The rule: code outside the migration context and not labelled history may not import (`import`, `reference`, `dotted-path`, judged at the module the code names) a module whose `module_context` holds `migration`, that is labelled history, or that is `excluded`. Migrations and history may import each other. A test's patch target is `wiring-watched`'s, as in `public-surface`. Tests are judged, since `public-surface` judges them and a relay in a test passes the same rules. An unresolved import is an unknown row, as in `prod-imports-test`. Identity `module-pair`, growth key `dst.module, src.package`.
- One rule for both classes, since an excluded file and a migration are the same hole.
- Considered and rejected: the migration context for the files Django loads only (a file with a `Migration` class keeps it whatever its name, a ClickHouse helper is history by label, and the helpers migrations share would move into every crossing rule); a `history` label on the migration packages so the rule reads one preset field (the same globs in two lists; a path added to one only would pass silently); counting migration-context rows of modules with no `Migration` class in the locks (the hole is every rule's, a ClickHouse helper and an excluded file would stay open).
- Measured on the PostHog snapshot of Dec 2 (`bin/prove --real`, base e44a6f4): only `unjudged-imports` moves, +392 finding rows, 53 identities (ledger lines) in 21 modules, no unknown, no incomplete item, no edge and no level moved. By destination: 48 identities into the excluded eval trees (39 from tests, 9 from production code: two management commands and a script that run the evals); 4 into `posthog/rbac/migrations` (`posthog/api/organization.py` and the `run_rbac_migrations` command run its data migrations); 1 into `posthog/clickhouse/migrations` (the `print_ch_migration_sql` command loads the package by its dotted path). None of them relays another product's internal today; all are debt the ledger would carry. Most rows are references to names the tests imported from the eval trees.
- Model repository: cases `RY01` to `RY03`; the root config excludes `products/*/evals/**` as the monorepo's does. `HZ06` and `RF05` gain an unknown row in the rule.
- Left for the owner: whether tests that import the eval trees by design belong in the ledger (39 of the 53 lines), or the monorepo moves those tests into the trees or stops excluding them. The rule judges them on purpose; leaving tests out would reopen the relay for the test couplings `public-surface` judges.

## The review fixes of the locks as rules (Dec 2)

**D142 (architect, Dec 2). Review fixes of the locks as rules: unknown offers are kept, a base config is history, removal uses the covering rule.**
- From the bot reviews of the change (Codex and PostHog Review), on the owner's driver's list.
- An `offered` rule keeps every row whose edge resolves to nothing, whichever side it keeps: the offer is unknown, not absent, and a filter that dropped the row left `on_unresolved` nothing to judge (principle 2). Verdict change: `facade-bypass` reports an unresolved end too, beside `public-surface` or `core-internals`.
- A base commit's config is read with removed sections left out (`load_config(historical=True)`): `compare` against a 0.3.0 base and `check --write-ledger --record-growth` work while the base still has `[locks]`. The config being checked still fails on it.
- A base coupling went away only when no head row of the rule uses it by the covering rule comebacks use (the object or a module above it). An offered row must still be the very object: comebacks never read offered rows, and a module import `facade-bypass` owns would otherwise swallow a record a removed direct import owes.
- `[roles] group` on a symbol field is a config error; the group's column is read whenever a rule has `offered`.

**D143 (architect, Dec 2). `facade-bypass` and `core-internals` judge no dotted path in a test.**
- The November replay of the rebuilt rules found 12 false `facade-bypass` hits and 5 false `core-internals` hits, all dotted-path strings in tests: patch targets held in a module constant and passed to `patch` later, patch calls the producer does not see as one, and a guard test's data (serializer paths as dict keys).
- Decided: both rules leave out a `dotted-path` edge whose source context is test (`not (edge.kind == 'dotted-path' and 'test' in edge.context)`), as 0.3.0 did. A test's `import` and `reference` edges stay judged (owner, Dec 1: core tests are covered).
- Why: a patch target names the module where the name is looked up, so it can never use a facade; and the producer cannot tell a target in a constant, or a test's data, from a loader's path.
- Verdict change, named: D139's narrowing to `edge.role == 'patch-target'` (attack D4) is undone, so a test's `import_module` or `import_string` of a product internal is no row of either rule. Model repository case `PS28`.

## Facts in the root config, policy in a preset (Dec 2)

**D144 (owner, Dec 2; the check's shape by the architect). A repo's root config says what the repo is; a preset says what is enforced. The config check refuses a section in the wrong file.**
- The owner's direction: facts (discovery, framework settings such as `[django]` with its hooks, registries, loaders, providers, the ledger) belong in the root `hoglint.toml`; policy (vocabulary, fields, kinds, shapes, assignments, zones, levels, exports, identities, conditions, roles, rules and their report modes) in a preset. "The leftover copy stops looking like a second source of policy": this repo's `presets/posthog.toml` is no longer PostHog's policy, which PostHog keeps in its own `tools/hoglint/presets/posthog.toml`. The check should refuse a section in the wrong file, flexibly.
- Built: the schema tags every top-level section `fact` or `policy` in one table (`SECTION_PLACES`). `[engine]` (how the base pin is installed) and `[outputs]` (which files the repo generates) were not named by the owner; the architect tagged them facts, as neither enforces anything. A pack's own section (`[django]`, `[posthog]`, named by `[vocabulary] sections`) is a fact.
- A fact section in any file reached through `extends`, a preset or a pack's file, is a config error that names the section and the file and says to move it to the root config.
- One home per policy key in the repo's own files: a rule, field, kind, shape, export, identity, zone (or zone setting), level, condition or role key that two of them define is an error, `replace = true` and list patches included. A whole-table `replace = true` in a plain table (`[roles]`, `[conditions]`) that would erase a key an earlier repo file sets is the same error, not a silent deletion; only there is `replace` the merge directive, so a named entry called `replace` (`[rules.replace]`) gets the check too (review fix). Over a file a pack ships (any file under the packs directory, such as `hoglint:<pack>`), `replace = true` and list patches stay allowed. `[[assign]]` and `[vocabulary]` merge by design and are exempt: assignments have no name and apply in order, and vocabulary lists are unions, where a repeated name changes nothing.
- A base commit's config is history and is read as it was, with no placement check, as `[locks]` is.
- The leftover preset is the model repository's test data, at `tests/model_repo/repo/tools/hoglint/presets/posthog.toml`, where a PostHog checkout keeps its preset; its `[discovery]` keys and registries moved into the model repository's root config. `presets/` is gone, and so is its line in `engine-sources.txt`.
- `bin/prove --real` reads each snapshot's own root config and preset, and `--replay` each tree's own; neither lays this repo's preset any more. `--lay PATH=FILE` lays files over every snapshot copy and replay tree, for both engines: the way to judge trees whose own preset still holds facts.
- Breaking for a config with facts in a preset: move each fact section into the root config. A key the root already sets in the same section is one list then (`{ add = [...] }` over the preset's list becomes the whole list).
- Considered and rejected: overrides (`replace = true`, list patches) between the root config and a repo preset, kept as before (two homes for one key, so a reader of the preset is misled about what is enforced); a warning instead of an error (the owner asked the check to refuse); a duplicate rule for `[[assign]]` on equal `match` (the order of assignments is the design, and the model repository's root plants one); the preset as a fixture outside the model tree, copied in by the harness (two places for one file; the tree mimics the monorepo's layout).

## The stamp of the evidence document (Dec 2)

**D150 (the architect, Dec 2, for the PostMono consumer). `hoglint watched` adds `head`, `dirty` and `inputs` to its header; the format stays 2.**
- A consumer holding the document must tell which checkout it came from. `head` is `git rev-parse HEAD` of the scanned checkout (the merge commit in a CI pull request run), null without git.
- `dirty` covers tracked scanned files only (modified, staged or deleted against `head`). Untracked files never set it, because CI writes caches and generated files before the scan. A consumer that wants those reads `inputs`.
- `inputs` digests (path, git blob id) of the scanned files sorted by path, plus the policy digest. Blob ids come from the index for clean files and from `git hash-object` for files git reports as changed, so the digest follows content, not history.
- Considered: counting untracked files in `dirty` (rejected: CI would always read dirty); a new format number (rejected: the fields are additive).

## Move admission of package cycles (Dec 2)

**D151 (the owner, Dec 2; built by the architect). A move never admits a package cycle that the base did not report.**
- The owner's words: "ok I decide for (c)": `no-new-package-cycles` never admits a cycle between two packages that had no reported edge at the base.
  This answers the question D135 left open, for the package-cycle rule only. D135 stands for every other rule (the owner reaffirmed it, Dec 2).
- What prompted it: PostHog/posthog#146456 moved core temporal code into a product. Two other products imported the moved core modules, and those modules imported one of the two products' internals. Before the move these were core edges, which no package-cycle row reports. After it, `compare` passed four new cycle rows as "admitted moves (review)", 0 -> 1, because move admission counted every edge the rule's kinds and contexts read at the base.
- Decided by the rule's primitive, not by its name: a rule with the `cycle` primitive counts as its couplings only the edges it sees to a destination whose pair of groups is the pair of one of its rows (`hoglint/ledger/couplings.py`). A new cycle row passes as a move only when each of its witnesses, mapped back through git's module renames, was such an edge at the base, at least as often. Otherwise it is code growth: `compare` lists it under "code growth (fails)" and exits 1.
  Such a coupling carries the rule's `edge.*` identity values, as an edge rule's does, so it matches the couplings `compare` reads off a row's witnesses (review fix: with `()` there, a cycle identity holding `edge.kind` matched nothing on either side and every witness passed as existed).
- A product renamed whole keeps its reported cycle: its edges were reported under the old names, so the new rows land under "admitted moves (review)".
- The architect's reading, confirmed by the owner (Dec 3: "yes The edge-by-edge reading of (c)"): "the same pair after the rename mapping" is read edge by edge. A module that leaves a package on a reported cycle with a third package, and lands in another package, carries reported edges with it. The new pair is admitted, listed for review.
- No config key, switch or level. The summary format is unchanged; a cycle rule's couplings only hold fewer entries.
- Where it applies: `check` at once. `compare` reads the couplings from the base engine's scans, so against a base that pins an engine it applies once that pin holds this change (or with `--base-engine current`).
- Considered and rejected: rows instead of edges for every rule (D135's considered option; the owner keeps D135 for the other rules); matching the pair by name only, which never admits a renamed product's cycle; a note per rule in `compare`'s output, which would need each rule's primitive in the summary.
- Model repository cases `CY05` (the move above, in small) and `CY06` (a renamed product on a reported cycle).

## Patch targets in tests (Dec 3)

**D152 (the owner, Dec 3; built by the architect). `public-surface`, `facade-bypass` and `core-internals` judge a test's patch target; every other dotted path in a test stays out. It supersedes D143 for patch targets.**
- The owner's words: "yes Judge test patch targets again". His reasons, Dec 2: "if tests wrestle in some internals, they are badly written" and "if we patch product internals.. isnt that also bad? aren't facades ideally what is mocked/patched?"
- Decided: the three rules leave out a `dotted-path` edge in a test only when its role is not a patch target (`not (edge.kind == 'dotted-path' and 'test' in edge.context and edge.role != 'patch-target')`). A patch target into another product's internals is a finding of the rule that owns the coupling: `facade-bypass` when the product's export hands the object out, `core-internals` for core otherwise, `public-surface` for another product otherwise. All three, not the two locks only: `facade-bypass` and `public-surface` split one coupling by the offer, so covering one would judge a patch of an offered object and not of a hidden one.
- Still out: a target held in a module constant and passed to `patch` later (the producer gives the string the role `literal`, not `patch-target`), a guard test's data, and an `import_module` or `import_string` string. D143's reason stands for those: the producer cannot tell them from a loader's path.
- Clean: a patch through the product's export (the facade's re-export, or a function the facade defines), by the existing `allow`. In `facade-bypass` and `core-internals`, also a patch target that names a module of the test's own package (`edge.role == 'patch-target' and 'test' in edge.context and surface.package == src.package`). Mine (driver): the allowance over leaving `OR11` a finding, because the two rules judge at the origin, so a product test that patches a name its own module took from another product's facade (`OR11`) would otherwise be a bypass, and patching the facade would not reach the name the module looks up.
- Review fix (Codex and PostHog Review, PR #15): the producer gives a string the role `patch-target` from the call it sits in, not from where the code runs, so production code that patches can carry it too. The own-package allowance first had no context check, so a core production module that patched a product function through a core module (`posthog.api.shelf_labels.label_for`) passed `core-internals`, and `facade-bypass` the same way. The allowance now holds in tests only. Model repository case `PS29`, the production neighbour, keeps its `core-internals` finding.
- Verdict change, named: `PS28`'s literal patches of `send_restock_alert` and `widget_total` become a `facade-bypass` and a `core-internals` finding; `PS10`'s patches become a `core-internals` finding (core test) and a `public-surface` finding (product test); `OR03`'s core test that patches a name in a product view becomes a `facade-bypass` finding. `wiring-watched` keeps its patch-target rows.
- The fix text, decided (driver, Dec 3, on the owner's Dec 2 words): the three rules get one more way, `care`: "For a patch target in a test: patch the name in the module of your own package that looks it up, or test through the product's facade instead of patching its internals." Importing from the export does not fix a patch of a name another module already looked up (`OR03`); a test that patches another product's internal module rewrites its seam instead.
- The model repository's hook goldens move by their ledger counts only (the new rows are old findings there); `explained.txt` shows the new `select` and `allow`.
- Model repository cases `PS28`, `PS29`, `PS10`, `OR03`, `OR11`.
- Measured on the PostHog snapshot of Dec 3 (hoglint 0.3.1, the same engine on both sides; the pin branch with D143's select against the same tree with D152's): 679 finding rows added and none removed, every one a `dotted-path` edge in a test. `public-surface` 391 (advisory), `facade-bypass` 145 rows in 53 ledger lines, `core-internals` 143 rows in 60 ledger lines: 113 ledger lines in all. The incomplete items do not move. Sampled lines are real patches of another product's internals (a core test patching `products.approvals.backend.decorators._is_approvals_enabled`, a signals test patching `products.tasks.backend.temporal.client.execute_task_processing_workflow`). Five lines are unknowns, not crossings: a test that patches a builtin (`open`, `list`, `isinstance`) in a module of its own package, which no binding in that module resolves. They are ledgered as unknowns; resolving a patched builtin is left to the producer.

## Growth under the change's own policy (Dec 3)

**D153 (driver, Dec 3, on the owner's D133). Growth that the change's own policy change drops passes, listed for a person's review.**
- What prompted it: PostHog/posthog#146339 added a dev-only management command that imports its product's logic and, in the same change, named the command in the preset's dev tooling `[[assign]]` (`testcode = true`), which `thin-commands`' `from` leaves out. `compare` still failed: "code growth (fails)", `thin-commands ... tasks: 0 -> 1`, beside the relax of that assign. Growth by attribution counted only head code under the base policy, so a relax in the same change could never cover new code. That judges a change that loosens policy under the base branch's policy, which D133 rejected; D133's note that growth "is unchanged" missed this.
- Decided: a growth key that grew from code, and that no move, exception or export admits, passes when the change's policy differs from the base's and the head scan (head code, head policy) holds no more debt on the key than the base. `compare` lists it under "code growth the change's own policy change allows (needs a person's review)" with its counts, like the exception bucket. It never fails. Every other growth keeps failing under "code growth (fails)".
- The condition: the policy digest of the envelope differs between head_base (head code, base engine, base policy) and head (head code, head engine, head policy), and the engine and the environment (`framework`) digests are equal. Otherwise an engine change could hide growth (a pin bump), so the growth fails as before. `check`'s ledger write passes the same scan as both, so it never takes this path.
- The head lines are keyed the way head_base's are: the base policy's growth columns and head_base's module labels, with the head's label only for a module head_base has no line from. So a head policy that only relabels a line (moves a module to another package, say) keeps the line on its key, and the growth still fails; the key's debt goes away only when the head policy no longer reports the line. Keying by the head's labels would move relabelled debt off the key and let a relabel pass code growth.
- A per-rule count backs the per-key check (review fix, PostHog Review on PR #17): with labels inside the identity columns (`identity = "package-pair"`), a change that adds a cycle and relabels one of its packages left both grown keys absent from the head's sums, though the head still reported the cycle under the new names. The label merge cannot reach identity columns. So a grown key passes only when the head also reports fewer rows of its rule than head_base, by at least the rule's growth summed over every such key of the rule: `head_rule_total <= head_base_rule_total - growth`. A relabel or an identity change keeps the rule's total and fails; a relax that drops the new finding lowers it and passes. Summing per rule stops two grown keys from both counting one dropped row. Model: `test_growth_a_head_policy_that_only_relabels_still_fails`.
- Limit, named: the check is a sum per growth key, like growth itself, so a relax in the same change that drops an old line on the same key pays for a new one there (a consumer swap under the head policy). It needs a policy change, which the code-owner review of the policy files gates (D133).
- Limit, named (Codex, PR #17): the per-rule count does not match the dropped rows to the grown ones, so a change that relabels a package inside a new cycle's identity and also drops as many unrelated old rows of the rule passes as policy-allowed. Mine (driver): named, not closed, over matching rows across a relabel, which the summary cannot do without the label map. It needs a policy change that relabels packages and drops findings in one change; the item still lists under "needs a person's review", and the code-owner review of the policy files gates it (D133).
- The same key also shows under "debt the new scanner, policy or environment no longer sees" (shrink, by the head growth columns): that section is unchanged.
- Considered and rejected: judging the head under the base policy (D133); a per-line check, which would judge growth differently from the per-key sums it is built on; leaving out the engine check, which a pin bump in the same change could use.

## A hook that names a model by its label (Dec 4)

**D154 (builder, Dec 4, on the architect's brief that follows the owner's D100). A hook table can name the arguments that hold a model's Django label; a call with a literal label registers that model, and one Hoglint cannot read is unresolved.**
- What prompted it: the PostHog hook `register_file_system_type(type_string, app_label, model_name, ...)` names its model by two strings, and core then calls `apps.get_model` with variables. So D100's class reading makes no edge, and `get-model` reads no literal there. The owner's D100 says a model registered into another package is a crossing; this form escaped it.
- Decided: a `[django] hooks` table takes `app_label` and `model_name`, each a list of one keyword name, one position or both, in the style of `callables`. Both or neither; the two name different arguments. `section_problems` refuses any other form.
- Mine (builder): two keys over one `model_label = ["app_label", 1, "model_name", 2]` list, because a flat list makes the order carry which item is the app label and which the model name, and a list of four items cannot say "keyword only" for one of them. Two keys keep each list the shape `callables` already has.
- A call with two string literals there resolves the label through the model registry's `resolve_label`, the reading `get-model` uses, and makes the D100 edge: `reference`, shape `registered`, from the hook's module and def to the model, at the call. Its surface is the model's qualified name, since the rules read a surface as a dotted path and core reaches the class through the app registry, not an export; a `label` attr keeps the label. A first try with the label as the surface made every label call an unknown in the model repository.
- Fail closed: an argument that is no literal, or that the call does not pass by its keyword or position (also behind a `*` or in a `**` argument), or a label that names no model, is an unresolved `registered` edge from the hook (surface: the callee, or the label when it was read), as `get-model` makes an unresolved `model-label` edge.
- Hooks without the keys are unchanged. D100's rejected `models` key stands: a class argument still needs no declaration.
- A decorator of such a hook reads its label the same way; a bare decorator passes no label, so its edge is unresolved (blind review fix).
- Its surface is where the model is defined, so a model re-exported from `models/__init__.py` has another surface than the class form of the same registration. Named, not changed: the label names no import path, and core reaches the class through the app registry.
- Model repository case `IN07`.

## The hook's line scope (Dec 4)

**D155 (the owner, Dec 4; built by a build agent for the architect). `check --index --lines` scopes the hook to the commit's staged lines; there is no hook command.**
- The owner's pick: shape 3b of the blind hook-shape review. Hoglint gets a line scope on `check`; PostHog's hook calls Hoglint and reads its exit code. The rules about committing ledger lines or exceptions alone are dropped.
- Correction (Dec 8): the owner chose the line scope ("only problems on lines you staged"). "No hook command" came from the hook-shape review (Codex and a blind reviewer), after the owner had asked for a hook mode to be scrutinized; the owner did not rule one out.
- Decided by the owner: a finding of a blocking rule blocks only when one of its places (any witness) sits on a staged added or edited line, or in a new file; the rest is counted in one line for CI. A stale ledger line the commit causes blocks, with `hoglint ledger shrink`. A config error the commit stages blocks (exit 2); one it does not stage exits 3. Advisory rows on staged lines get one line each. Accepted debt on changed lines is listed, capped and never blocks. Every row in scope prints. Exit codes stay 0, 1, 2 and 3.
- Mine (build agent): "caused" is a drop in the count against HEAD's scan under the run's policy, over a witness on a removed line, because a facade export that clears old findings also leaves stale lines the commit caused; lines whose HEAD witnesses sit in a renamed file stay counted, because a move needs `--write-ledger`, not `ledger shrink`.
- Mine (build agent): ledger growth, the removal records the commit owes, and exception problems when the exceptions file is staged block, over counting them, because the commit stages the lines or removes the couplings that make them. Moved findings, lost or new level lines and failed claims count only.
- Mine (build agent): an owned unknown whose cause is the extractor exits 3, over 2, because the fault is in Hoglint (`CAUSE_WHY`); the hook lets such a commit continue, as PostHog's filter did.
- Mine (build agent): a config error counts as staged when the commit stages the config or a repo file of its `extends` chain. A label conflict that code causes is a config error the commit does not stage, so it exits 3.
- Considered and rejected: a dedicated hook command, JSON for a PostHog adapter, `check --index` with no scope (see `docs/design/08-fast-hook.md`).
- Measured on the model repository (wall clock, same-minute pairs, a warm store): PostHog's hook today (`check --index --all` piped to its filter) against `check --index --lines`: 0.58-0.61 s against 0.49-0.53 s for a new staged tree; 0.45-0.46 s against 0.37 s for a tree the store holds. Not measured at real size.

## JSON output for CI (Dec 4)

**D156 (the owner, Dec 4; built by a build agent for the architect). `check --json` and `compare --json` print the report as one versioned JSON object, so PostHog's CI step renders it without parsing the text.**
- What prompted it: PostHog's CI step read `compare --all` and `check --all` by section headings and message wording to write GitHub annotations and a step summary. A wording change in Hoglint broke a second repo. The owner approved JSON for CI after the hook moved to the exit code (D155).
- Decided: `--json` on `check` (with `--index` and `--index --lines` too) and on `compare`. One object on stdout, every row, none cut; the exit code does not change. `"format": 1`, separate from `watched`'s format 2. `hoglint help json` is the contract's page.
- Mine (build agent): a rule's why, ways and `explain` hint sit once under `rules`, keyed by rule, over a copy in every finding row, because a real-size advisory list repeats a few rules' words hundreds of times.
- Mine (build agent): a moved finding gets the status `moved`, over `new`, because it asks for `--write-ledger` and blocks as a problem, not as a finding. The other status words are `query --json`'s.
- Mine (build agent): `--json` refuses `--rule`, `--write-ledger` and `--changed`, over a filtered or advisory object, because the contract promises every row and the verdict of a judging run.
- Mine (build agent): the attribution names the commit (`HEAD`, `the base`) without where its scan came from, over the text's provenance, so a live run and a stored summary print the same bytes.
- Drift: a problem holds its kind, rows, data, cause and ways once, and the text prints from them; compare's sections are one keyed list that its short view, its full view and the JSON read. A test holds each top-level line of the text views to its JSON counterpart, or to a reason in `UNMIRRORED`.
- Considered and rejected: JSON for the hook (D155 keeps the exit code); a text parser in PostHog (the thing this replaces).

## The Python twin of labels and entity selectors (Dec 7)

**D157 (the architect, Dec 7). The Python twin of labels and entity selectors stays.** Replaced by D168 (the owner, Dec 7).
- Rule judgment and edge values are written once, in Rust. Module and symbol labels, entity-selector evaluation and the label glob dialect have a Python twin, which serves wording, `explain`'s sources, owners at report time and entity selection. The twin tests hold the two sides equal, and a change to these is written on both sides.
- What prompted it: principle 5 said "a rule, label or selector change is written once, in Rust", while the Python labeler (`hoglint/labels.py`) and entity-selector evaluation (`hoglint/selectors.py` `evaluate`) still run beside their Rust twins.
- Why: since the rule-half batch (Nov 13), 2 of 13 logic changes on the Rust side needed the Python twin (69ad047, `door`; 1c15415, `instance_write`). Finishing the retirement would cost an estimated 400 to 800 Rust lines, and it would delete the labeler twin test, the only differential check on label values that is not stored output.
- Reopen when twin edits become frequent, or when owners at report time get a native path that needs no link.
- Considered and rejected: finish the retirement now, for the reasons above.
- The record is in principle 5 of `AGENTS.md` and in `docs/design/05-engine.md`.

## The hook's gaps and words, and telemetry from the same run (Dec 7)

From a blind test of 36 cases of the PostHog hook (`check --index --lines`) on a copy of the model repository. The owner agreed to ship 0.3.5 before PostHog pins a new Hoglint version; the driver wrote the brief, a build agent built it.

**D158 (the driver's brief, Dec 7; built by a build agent). A staged ledger that removes or lowers a line while the staged code still has the finding blocks the line scope.**
- What prompted it: `hoglint ledger shrink` reads the working tree, not the index. With `git add -p`, a commit stages the shrunk ledger and leaves the code fix unstaged, and the hook passed with "1 finding outside your staged lines will fail CI". The commit's own ledger change uncovered the finding, as a stale line it causes or a ledger line it adds.
- Decided: one `ledger-dropped` problem, owned by the commit; its rows name the line, HEAD's and the staged count, and the staged code's count. The words name the cause and the two fixes: stage the code fix too, or `git restore --staged` the ledger.
- Mine (builder): the problem blocks and the finding rows keep `blocking: false`, over marking the rows blocking, because the finding sits off the staged lines and the ledger change is what the commit owns, as with a stale line.
- Mine (builder): HEAD's ledger is read (one `git show`) only when the commit stages the ledger, so a commit that does not costs nothing.

**D159 (the driver's call, Dec 7; built by a build agent). An exception the commit adds or widens that allows a finding gets one line in the line scope; it does not block.**
- What prompted it: a new finding with a new complete exception committed with "no new problems on your staged lines". For an agent that reads as "all good", the opposite of "never add exceptions to silence a finding".
- Decided (driver): do not block. Exceptions are reviewed by their owners in CI (CODEOWNERS), as decided for D155. One line: "This commit adds 1 exception in hoglint.exceptions.toml: exception #0 (core-internals) allows 1 finding. It does not block: its owners review it in CI. An agent must not add exceptions to silence a finding; tell the person instead."
- Mine (builder): an entry is added when HEAD's file holds no entry with the same rule, match and scope, over comparing whole entries, because reason, owners and review date do not change what an entry allows. It widens when it drops a match column of a HEAD entry of the same rule and scope. It counts when it allows a finding of the run (by rule and identity). HEAD's file is read only when the commit stages it.
- The JSON carries it for telemetry: `lines.allowing_exceptions` and `lines.exception_notice`.

**D160 (the driver's brief, Dec 7; built by a build agent). The words of the line scope match each case.**
- "N problems", not "N other problems", when no finding blocks. The guard line says "Do what each problem below says" then, and "Do not hand-edit hoglint.ledger, ...", since a problem's fix can be a Hoglint command that writes the ledger. This changes the full check view too, which prints the same verdict and guard.
- A config error in a file the commit stages prints the frame of every other block: the verdict, the error, the ways (correct it and stage it; if you did not change the file, stop and tell the person) and the `hoglint help hook` pointer. The text stays on stderr, so stdout holds only the JSON of `--json`.
- A staged file Hoglint cannot read (a link that leads nowhere) says the fault is in the file and how to fix the link, over "a part of hoglint failed". Mine (builder): it stays exit 2, over 3, because D155 lets only the extractor cause of a part that failed through, `hoglint help hook` already said exit 2 for a file Hoglint cannot read, and the file is the commit's.
- The line that counts what CI judges: when all of it is findings that moved (the ledger-moved problem and stale lines whose code a rename moved), it names `hoglint check --write-ledger`; when an unknown off the staged lines is attributed as new against HEAD, or HEAD's scan counts less of a finding off the staged lines, it says the commit may have caused it. Mine (builder): HEAD's scan is read for that only when a finding sits off the staged lines, and only its findings section (also for the stale-line check, which read the whole summary before). Measured on the model repository: the whole summary cost about 0.02 s wall and 0.016 s CPU in same-minute pairs; the findings section alone is inside the spread. Not measured at real size.
- Debt on a changed line whose ledger line the commit adds itself is listed apart as debt the commit records, not existing debt. The cap line names `hoglint check --index --lines --json`, which lists every row. `hoglint help hook` no longer says both "at most 10 rows" and "nothing is cut".
- `ledger shrink` and `check --write-ledger` count in the singular for one line.
- Named, not fixed (known limits on the 08 page): `--amend` compares with the commit it replaces; debt in a renamed file is never nudged; exit 3 on an unstaged config error lets a staged new finding through.

**D161 (the driver's brief, Dec 7; built by a build agent). `hoglint watched` names the files a run analyzes, as `covers`.**
- What prompted it: PostMono's replacement of Turbo reads `hoglint watched`. A change to a file Hoglint never reads must not count as "unwatched, so skippable".
- Decided: a top-level key `covers`, gitignore-style patterns read in order: every include first (`**/*.py`, `**/*.pyi`), then every exclusion with `!`: hidden paths unless `include_hidden`, then each `[discovery] exclude`. Never empty. Derived from the config by `Discovery.covers`, next to the code it describes; it names no repo. The format stays 2 (additive, as the stamp of D150).
- Mine (builder): an exclude is written as discovery matches it, without its outer slashes, so an entry with no slash matches at any depth and one that matches a directory covers what is under it, over glob pairs (`**/P`, `P/**`), because that is gitignore's reading, the one the brief asked for, and PostHog's answer then equals the expected list. No source root narrows the includes: discovery reads the whole snapshot. Git lists no file inside a submodule, so a submodule needs no exclusion.
- PostHog's `hoglint.toml` gives `["**/*.py", "**/*.pyi", "!**/.*/**", "!**/.*", "!docs/**", "!products/*/evals/**", "!products/posthog_ai/eval_harness/**", "!products/signals/eval/**", "!tools/infra-scripts/**", "!tools/runtime_test_map_plugin.py"]`.

**D162 (the driver's brief, Dec 7; built by a build agent). `check --json-out <path>` and `compare --json-out <path>` write the JSON report next to the text.**
- What prompted it: PostHog's hook prints Hoglint's text, and its `hoglint_run` telemetry needs the run's data as JSON from the same run, with no second scan.
- Decided: the text goes to stdout as before and the object `--json` prints goes to the file, with the same exit code, whatever the verdict. A file that cannot be written costs one line on stderr and never changes the exit code. `--json` with `--json-out` is a usage error; `--json-out` refuses what `--json` refuses.
- Mine (builder): when Hoglint could not run at all, the file gets an object with one `could-not-run` problem (exit 3), over writing nothing as `--json` does, so a file an earlier run left is never read as this run's.
- The line scope's `lines` object gains what the telemetry counts, additive in format 1: `blocking`, `by_rule`, `staged` (ledger lines and exception entries added and removed), `allowing_exceptions`, `exception_notice`, `recorded_debt` and `recorded_debt_advice`. New problem kinds: `ledger-dropped`, `could-not-run`.

**D163 (the driver's call, Dec 7; built by a build agent). A run with an extractor failure is never stored in the summary store.**
- What prompted it: the hook speed study's timing wrapper made the `django` and `posthog` packs fail; the HEAD summary of that run (63k findings, 61k new) was stored under the key of a healthy run, and plain `check` on that cache exited 2 with +0.6 GB until the cache was dropped. The key holds the bytes read, not whether a producer failed.
- Decided: `SummaryStore.put` refuses a summary with any extractor-cause item; `get` reads one as a miss (stores of older engines). A healthy PostHog run has none, so the hook stores as before.
- Mine (builder): the guard sits in the store, over one check in each reader (`prepare`, `head_scan`, `head_findings`, `RunMemo`), so a new reader cannot miss it; `get` always reads the small incompletes section for it.
- Mine (builder): `summary import` of a CI summary with an extractor failure imports nothing and says so on stderr; `compare` then scans the base itself, over blocking on CI's failure. A local base scan with a producer failure the head lacks still blocks (`drop_incomplete_base`).

**D164 (the driver's call, Dec 7; built by a build agent). A ledger git cannot read is an error, not an absent ledger.**
- What prompted it: `ledger_at` read any `git show` failure as "the commit holds no ledger", so a git failure while a baseline was computed would store every ledgered finding as new under the key of the real ledger.
- Decided: absent only when the path is not in the commit's tree; any other failure ends the run as "could not judge" (exit 3).
- Mine (builder): the check sits in `Snapshots.text_at`, so the exceptions file read at a ref gets it too; a ref with no commit (an unborn HEAD) still reads as absent, as before.
- Mine (builder, review fix): `Snapshots.tree_of` read any `rev-parse` failure as "no such commit", so a commit git could not read still gave an absent ledger. Now only exit 1 with an empty stderr is "no commit"; the check sits in `tree_of`, so every caller gets it.

**D165 (the driver's call, Dec 7; built by a build agent). A pack that fails as a whole makes incomplete every rule that reads a kind it refines.**
- What prompted it: in the hook speed study the `django` pack failed outside its steps, and `request-path` (kinds `import` and `dotted-path`) still ran: its selection reads `edge.setting`, which the pack writes on core `dotted-path` edges, so with no settings keys it reached through every setting and gave 61k rows instead of 1.6k.
- Decided: a whole-pack failure marks the kinds the pack refines as well as those it makes, in the general mechanism (`failed_producers` matches a rule by the kinds it reads).
- Mine (builder): a pack declares `refined_kinds` next to `edge_kinds` (Django: `dotted-path`, `import`), over deriving them from the plan, because a pack can fail before its plan exists (a missing policy file, a raise in `produce`); a test holds the declaration to cover every step's kinds.
- The "labels a pack sets" of the brief are, for these rules, edge fields that refinements set: no pack sets module labels (providers and assigns do, and a failed provider already reads as unknown).

**D166 (the driver's call, Dec 7; built by a build agent). A config error the staged code causes blocks the commit.**
- What prompted it: a staged class that subclasses a Manager and a QuerySet makes the code match two kinds, a config error; `--lines` reported it as "an error that this commit does not stage" and let the commit through, though the commit caused it.
- Decided: with `--lines`, a config error that no staged config file explains blocks (exit 2) when HEAD's tree under the same policy does not give it; the problems HEAD gives too keep exit 3.
- Mine (builder): HEAD's answer is the baseline the check stored before its own run (`head_findings`), so the error path costs a lookup, and a run of HEAD's tree only when nothing is stored. The block lists only the problems HEAD lacks, under its own headline and ways ("the staged code gives the config an error that HEAD does not have"; change the code, or tell the person that the config must change).
- Mine (builder, review fix): a run that fails is never stored, so when HEAD's tree has the error too, the baseline's run of HEAD failed and the error path ran HEAD a second time, with the first graph still held by the first error's traceback. `Baselines.evaluate` now keeps the problems of a config error per policy root and tree and raises them again, outside its handler, so HEAD runs once and its graph is not chained.

**D167 (the driver's brief, Dec 7; built by a build agent). The line scope defers HEAD's summary on a store miss.**
- What prompted it: after a pull, `Baselines.prepare` misses HEAD's summary and runs HEAD's whole tree before the staged run: 2x a warm hook on PostHog (hook speed study, Dec 7).
- Decided (driver): a `--lines` run computes HEAD's summary only when something that can block needs it. Every reader of the baseline gets a right answer or says less: never a wrong block, never a wrong pass. Plain `check --index` keeps its behaviour.
- Mine (builder): the questions that need HEAD are an unknown the commit owns (new or inherited), a new finding it owns (moved or not), a stale ledger line, and a staged ledger file (growth against HEAD's moves). Without them, attribution labels the unknowns `unattributed` and move admission is skipped. Off the staged lines that only changes counts and words; the JSON says so with `lines.head_skipped` and `lines.outside.unattributed_unknowns`, and `counts.old_unknowns` leaves the unattributed ones out.
- Mine (builder): a config with a `removals = true` rule computes HEAD before the run, as before, because the removal check reads HEAD's removal rows in every check and an owed record blocks. So is `--write-ledger`, which writes what moved. PostHog has such a rule, so its hook measured the same, warm and after a pull. The model repository has none: its `exception-complete.lines` JSON, whose staged exceptions change the policy key, now shows the skipped path (122 old unknowns `unattributed`, same verdict and text). The other line-scope goldens only gain the two keys.

## Labels written once (Dec 7)

**D168 (the owner, Dec 7; built by a build agent). Labels, label globs and entity selectors are written once, in Rust. Replaces D157.**
- What prompted it: principle 5 said "a rule, label or selector change is written once, in Rust", while the Python labeler, entity-selector evaluation and the label glob dialect ran beside their Rust twins, and every label change was written on both sides.
- Decided: every label, label-glob and entity-selector answer comes from Rust. Deleted: the Python labeler (`hoglint/labels.py` keeps the provider runner, `label_text` and `render`), the evaluation part of `hoglint/selectors.py`, the label dialect of `hoglint/globs.py`, and the twin tests. Python keeps config parsing, validation, rendering, wording, `ProviderRunner` and the layout of `explain`'s table.
- Callers moved: conflict messages and `explain`'s sources (Rust gives each candidate's parts and source; Python words them, the same text as before); owners at report time through a link-free labeler of paths (`PathLabels`), so D12 holds; entity truths and identities for layout, coverage, levels (set groups included) and the watched covers; provider values settled in Rust, which drops the conflict cross-check in `native/rules.py`.
- Mine (build agent): `explain` and conflict sources are computed when asked from each candidate's origin, over a stored source per cell, because memory then scales with fields times modules.
- Mine (build agent): the `repr` of a text value stays in Python; Rust tags each part by kind, so the words stay exact.
- Mine (build agent): every provider field is sent once any is read, over the fields a rule reads, so the conflict check spans every provider field as before.
- Mine (build agent): owners read one module at a time, memoized, over a batch, because a batch runs providers for findings never printed.
- Mine (build agent): entity reads use plain evaluation, over the staged one, to keep the short-circuit of the Python evaluation they replace.
- Verified with zero delta at real size against the base and the model repository's stored tables and `explained.txt`; hand-written label tests replace the twin tests.

## The Django shapes written once (Dec 7)

**D169 (the owner, Dec 7, under D168; built by a build agent). The Django use shape and `instance_write` live in Rust only.**
- What prompted it: the owner's D168 replaces D157: finish the Rust ports and delete the Python copies. This entry is the Django shapes' part; labels, globs and selectors are D168's.
- Before: `hoglint/packs/django/shapes.py` (`OrmShapes`) twinned `src/link/packs/django/shapes.rs`, and its only reader re-read a file the link could not read to word its failure (`native_uses.py`). Twice since Nov 13 a change was written in both (1c15415, `instance_write`).
- Decided: the link words the failure itself. `Staged.failed()` returns (file id, failure text), the text in Python's form (`ExceptionClass: message`), and `native_uses.py` prints it on the file's failure edge. `shapes.py` keeps only the names the link reads (`VOCABULARY`). The Python shape tests moved to the Rust tests of `shapes.rs`.
- The failure text stays the same for every file the extractor can write: a call step without its callee, a scope that is not a def of the file, and a derived row too short to sort or of the wrong length (Python 3.14's unpacking words). Named delta, only for derived JSON no extractor writes: a field of the wrong type or a list that is not rows names serde's error after `TypeError:` or `JSONDecodeError:`, where Python named its own.

## The last twins: module index, path globs, mirrored constants, and the parity tool (Dec 7)

Under the owner's D168 (finish every ongoing Rust port, delete Python copies that are stale or a maintenance burden). The architect wrote the brief from the twin inventory; a build agent built it.

**D170 (the architect, Dec 7, under the owner's D168). `bin/parity`, its package, the facade facts producer and the legacy ledger script are deleted.**
- What prompted it: PostHog master has no `tach.toml` and no `.importlinter` any more (checked Dec 7), so `bin/parity` cannot run against a current tree. Its tree (`hoglint/packs/posthog/parity/`, about 2,350 lines and 360 test lines) had no change but lint since Nov 17.
- `hoglint/packs/posthog/facade.py` (539 lines) was a Python copy of what `src/link/surface.rs` and `src/link/rules/export.rs` compute, three weeks behind them. Its only caller was `legacy_ledger.py`, the crossings parity run, "no part of a check". Both go, with their tests and the layout helpers only they used.
- The parity tables of `hoglint/native/parity.py` (the head against a base) stay: they are the change gate, not a comparison with the old tools.
- Considered and rejected: keep the facade producer frozen as an oracle. Nothing runs it, and an oracle three weeks behind the engine proves nothing.

**D171 (the architect's brief, Dec 7, under the owner's D168; built by a build agent). The module index and module naming have one copy, in Rust.**
- What prompted it: `hoglint/core/modules.py` (`ModuleNamer`, `ModuleIndex`) and `src/link/paths.rs` built the same index twice on every run, with no test holding them equal. Python's copy served every pack read through `TracedModuleIndex`.
- Decided: the binding hands out the link's index in one call (`Link.module_index`) and answers `module_exists` and `module_is_package`; `module_names` names paths where Python has no link (the first-party heads of a config that names none, the renames of a compare). `TracedModuleIndex` wraps these and holds no logic. The traced reads keep their kinds, keys and answers, so the pack memo checks the same reads.
- Checked: the deleted Python index and the link's index answer the same on the PostHog snapshot (every module, path, stub and head, and `exists` and `is_package` for every module, directory and a made-up child of each) and on the model repository; pack memo counts on PostHog are the same before and after.
- Mine (builder): `is_external` and `longest_module` are not exposed, over exposing every Rust method, because with the facade producer gone (D170) no pack asks them.
- Mine (builder): `module_of` lists files in fact order, over the old sorted order, because no pack reads the whole map; `path_of` keeps the index order, which `django.apps` reads whole.

**D172 (the architect's brief, Dec 7, under the owner's D168; built by a build agent). The statement flags, the context bits and the callee fields are read from the binding.**
- What prompted it: they were written in both languages (`src/facts.rs` and `hoglint/core/symbols.py`, `src/link/scope.rs` and `hoglint/model.py`, `binding/src/queries.rs` and `hoglint/native/queries.py`), and only the flags had a test that parsed the Rust file.
- Decided: the binding exports `STATEMENT_FLAGS`, `CONTEXT_NAMES` (bit i is context i) and `CALLEE_FIELDS`; `hoglint/constants.py` reads each on first use (outside `hoglint.native`, so the rule classes still import no native shell). `model.py` keeps the `Context` names and no bits.
- Mine (builder): read on first use over at import, because `model.py` and `core/sites.py` load before any run can stop with exit 3; reading at import would turn a missing native module into a traceback.
- Mine (builder): the names list sits in `src/facts.rs` next to the flags, over writing it in the binding, so a new flag is listed where it is defined. This moves the facts id once: the next run extracts again.
- Mine (builder): tests that write fact rows by hand read the flags at module level, so without a built engine those three test modules fail at collection instead of skipping; CI and gates set `HOGLINT_REQUIRE_NATIVE=1`, where a missing engine fails anyway.


## The blocking pre-push step (Dec 7)

From the timing job of Dec 7 on a pre-commit and pre-push split for PostHog. The owner decided the split; the driver wrote the brief, a build agent built it.

**D173 (the owner, Dec 7). PostHog gets a blocking pre-push Hoglint step with 0.3.5 and its pin, and the removal-record check moves into it.**
- Decided: the pre-push step runs `hoglint compare --base <merge base with origin/master> --head <pushed commit>`. The pre-commit hook (`check --index --lines`) no longer judges removal records: under `--lines` an owed record does not block, and a rule with `removals = true` no longer computes HEAD's summary. `check` without `--lines`, `check --write-ledger` and `compare` keep the check.
- What prompted it: after a pull, the hook ran HEAD's whole tree only for the removal check (D167 left it in). Measured on PostHog: 43.9 s CPU after a pull with the check, 24.0 s with a scratch switch that skipped it, with byte-identical text and exit in all pairs; nothing measurable when warm.
- Measured after the build, same-minute pairs against 7197b52 on PostHog: after a pull 42.6 s CPU before and 24.0 s after (wall 45.2 s and 26.6 s); warm 20.2 s and 20.0 s, inside the spread; same text and exit in all pairs.

**D174 (the build agent, Dec 7). The line scope drops the removal hits with the owed records.**
- Mine: comebacks and clean-package hits on a staged line leave the line scope too, over keeping them, because they read HEAD's removal rows as the owed records do; keeping them keeps HEAD's run after a pull. `compare` judges all three.
- What it costs: a comeback of a `public-surface` coupling on a staged line now passes the hook and blocks at the push. `public-surface` has no ledger, so its rows never blocked a commit on their own.

**D175 (the build agent, Dec 7). `compare --head <rev>` judges the commit's tree, code and policy.**
- What prompted it: the pre-push step of D173 must judge the pushed commit. `compare` judged the working tree, so an unstaged import blocked a clean commit (timing job, case d).
- Decided (driver): `--head <rev>` judges that commit's tree, the way `--index` judges the index's tree; without it `compare` is unchanged.
- Mine: the policy is the commit's too (written alone into a scratch directory, as for `--index`), over the working tree's, so no uncommitted file changes the verdict. The merge base is taken against the commit, and the touched paths and renames are the commit's against the base, over HEAD's and the working tree's.
- Tested: the case d shape passes with `--head` and fails without it; a committed violation blocks with `--head` while the working tree hides it.

**D176 (the build agent, Dec 7). `compare` reuses the summaries `check` stores.**
- What prompted it: `check` stored summaries without the group edges `compare` lists, so every `compare` scanned the base again and ran the head again, even right after a pre-commit of the same tree (66 s CPU on PostHog, timing job).
- Decided (driver): make the summary `check` stores serve `compare` exactly, and prove that `compare`'s output is the same with and without reuse.
- Mine: every stored summary lists its group edges, over a `compare` that reads around them, because `compare` lists new group edges and a base or head without them cannot answer that. The link walks the edges (`Link.group_edges`) with the labeler's groups of the graph modules and of the modules edges sit in (the Django pack sites one in a third-party model module): 0.29 s CPU on PostHog against 15.9 s for the Python walk (which made an object per edge), the same 9,428 edges, about 34 KB per summary. The Python walk was first kept as a twin, then deleted under D168 (no Python copy of Rust logic): no caller needs it, since every run's graph is native and a summary from another engine carries its own triples; a hand-written test on the model repository replaces the twin test.
- Mine: `compare` takes the head from the store under the run memo's conditions (key, ledger source, no extractor failure) and when its couplings serve the renames; a level a group claims makes the head run, since its unwatched files need the run's result. The exit code reads the summary in both cases. One line says where a stored head came from, as for the base.
- Proven on a small repo: after a pre-commit, `compare --head` runs nothing, and its text, JSON and exit equal a run in an empty store apart from the two provenance lines.
- Measured on PostHog, the commit judged by the pre-commit hook first: `compare --head` 6.2 s CPU right after it (also for a second push and a 3-commit branch) and 25.9 s after a pull with the base not stored, against 64 s CPU for `compare` before in both states.

**D177 (the build agent, Dec 7, from the record). `compare`'s head check reports the lines growth admits as moved ledger lines.**
- What prompted it: in the timing job a `facade-bypass` row on an untouched file was an admitted export (passes, for review) in `compare`'s sections and a new finding (blocks) in `compare`'s head check; `check --index --lines` called it `ledger-moved`.
- The record settles it: D134 admits the growth and has `check --write-ledger` record the lines without `--record-growth`; `check` judges its moved lines as `compare` judges growth and reports them as `ledger-moved` with the status `moved`, because they ask for `--write-ledger`, not a fix (D156). So the row is admitted, and the ledger must record it; it is not a new finding.
- Decided: `compare` passes the lines its growth check admits (head lines above the base whose growth key is not code growth) to its head check. The exit code is unchanged, since the ledger still differs from the scan until `--write-ledger` runs; the head check's words and the JSON status of those rows change. Admitted moves had the same split and are fixed with it.

**D178 (the build agent, Dec 7). A `compare` that reuses both summaries checks out no commit.**
- What prompted it: the driver's brief asked to remove the 6.2 s CPU floor of a reuse `compare` on PostHog. A cProfile put it in the base checkout: 6.1 s wall in `git worktree add` and 2.5 s in its removal.
- Mine: the base's policy files and engine lock are written alone into a scratch directory, as for `--head`, and the checkout is made only when the base's code or an engine package inside the repo is read. Runs read the same checkout as before, so no row moves.
- Measured on PostHog, warm push case, 2 runs each: 6.3 and 6.5 s CPU before, 1.2 and 1.1 s after. An empty store gives the same text, JSON and exit; the oracle test now also checks that the reuse path checks out no commit.

## The link's `sequences` step (Dec 7)

From measurement M1 (`sequences` resolves 96,355 keys a run; coverage, its only reader, asks for 1,399) and the phase A brief, which asked for zero delta.

**D179 (builder, Dec 7, on the phase A brief). The `sequences` step reads each file's touches once.**
- What prompted it: M1 found that `binding_items` reads a whole file's rows (`touches`) again for each name it follows, 0.83 s on the devbox. A probe counted 2,836 such reads (nested ones and `registrable`'s included) in 2,250 distinct files, almost all of files whose own pass had already run, so a memo of those reads alone saved 0.21 s.
- Decided: one memo per file serves the file's own pass and `binding_items`. `touches` reads every class; the pass keeps the keys `stored_key` names, the filter `touches` applied before. A file's rows sit in one vector, the memo is dropped when the step ends, and a traced run skips it so each owner's trace keeps its reads.
- Measured on PostHog (warm `check --index --lines`, 3 same-minute pairs, CPU from the thread's schedstat): the step takes 2.18 to 2.21 s against 2.93 to 2.96 s. Peak RSS is 37 to 74 MB higher (3.10 to 3.14 GB against 3.06 GB). The whole check's CPU moves inside its spread.
- Considered and rejected: a memo of `binding_items`' reads only (0.21 s saved, 17 MB more); a pass that takes its file's entry out of the memo (0.1 to 0.24 s saved); a vector per key, shrunk to fit (0.5 s saved, 77 to 110 MB more).

**D180 (builder, Dec 7, on the phase A brief). Each reader of a kept `bound_name` answer records the binding read.**
- What prompted it: `bound_name` reads what a name holds where it is bound once and keeps it (`declared`, `attributes`). Only the first owner recorded `alias` for it; a later owner that got the kept answer recorded nothing, though its item depends on the binding as much. The trace's own rule is that a file's trace never depends on which file asked first.
- Decided: a kept answer records `alias` for the name in the reader's trace. A traced run only; test `test_every_registry_file_that_declares_a_shared_list_traces_its_binding`.

**Not built: `sequences` on demand.** As planned it cannot be zero delta: rules run after `release_facts`, so the demand would have to be known before the release, and every list's walk adds `limit-12` sites and their wrapper files (on PostHog, 229 of 1,219 sites come only from walks of lists no registry declares). Mine (the architect): the step stays eager; reading sequences on demand comes back with the goal-directed hook's demand model, which needs the demand before the release anyway.

- M1's two hazards still hold for any form of it: a key that is a root and is also reached through `bound_name` gets its items twice at the merge, and a kept answer must be traced for each reader (D180). The test that a key recomputed alone equals the eager answer needs a hook into the step; it belongs with that change and is not added.

## Phase A: one shared pass over the edges (Dec 7)

From the measurements M2, M4 and M6 of Dec 7. The brief asked for zero delta, measured first; a build agent built it.

**D181 (the build agent, Dec 7, from M2). The judged rules share one pass over the edges.**
- What prompted it: each of the 34 judged rules of PostHog's preset collected and sorted its own candidates and read `src_endpoint`, `dst_endpoints` and `Env::new` per edge, though none of it depends on the rule: 1.79 s of the 4.12 s native loop (M2).
- Decided: `Rules::prepare` takes the rules a run is about to run (Python calls it once before the rule loop, with the rules that have no failed producer). It reads each edge of the union of their candidates once, its source and per role its environments, and runs each rule's `decide` and row work on it. `judge` hands back the held rows; with nothing held (`explain`, tests) it runs the same pass on one rule.
- Why it is exact: a rule's rows still come grouped by edge in id order, so `uses_at_import`, rule order and an inventory's first identity run per rule on the same input. The conflicts a read meets go to a set, so the order of reads does not matter.
- Mine: rules with the same kinds and contexts share one candidate list, over one copy per rule, which cost 85 MB of peak RSS on PostHog; the held rows and shared lists cost about 33 MB.
- Measured: warm `check --index --lines` on PostHog, 3 same-minute pairs against 858df1a: rule loop 8.57 s to 7.29 s CPU, run 19.8 s to 18.5 s user CPU.

**D182 (the build agent, Dec 7, from M4). A coverage rule's edge covers are read in the shared pass.**
- What prompted it: each edge cover scanned the whole graph on its own, one edge after the other: 7 more whole-graph scans in the hook, about 2.3 s (M4).
- Decided: the pass reads each edge cover's edges with the judged rules' and keeps only the destinations the cover goes on with (`Kept`: kept or unknown by the selection, or for `: items` dropped at a source the selection keeps). `required` keeps its ordered part and walks the kept destinations in the cover's own order, so the first cover still names each path and incomplete rows keep their order.
- Mine: covers with the same kinds share one sorted edge list, and the cover order is built again only to sort the kept destinations, over holding two lists per cover (another 32 MB on PostHog).
- Measured, same pairs: rule loop 8.57 s to 6.30 s CPU, run 19.8 s to 17.5 s user CPU, peak RSS 1.644 GB to 1.701 GB.

**D183 (the build agent, Dec 7, from M6). The pack steps the memo does not store run outside the tracer.**
- What prompted it: apps, relations and get-model are not stored, yet ran inside their step's tracer frame, so each read digested its answer for nothing: 0.26 s a run with stats on (M6).
- Decided: such a step runs in no frame, unless stats count its reads. No check reads those notes: the steps keep no items, and an edge query's key names its own step.
- Mine: a `TracedMemo` entry made outside any frame is computed again when a frame asks for it, over handing it out with no reads, so the memo hides no read if an unstored step ever fills a shared memo.
- Measured: 3 same-minute triples, run 17.64 s to 17.44 s user CPU (spreads 17.52 to 17.81 and 17.42 to 17.48).

**D184 (the build agent, Dec 7). `compare` stores its scan of base code under the head's engine and policy.**
- What prompted it: the driver's brief for 0.3.6. On PostHog, every push of a branch that changes the policy or the engine pin took about 30 s warm: `compare` checked out the base and ran base code under the head's engine and policy, and never stored the result.
- Decided (driver): store it under a key of everything it reads, with the store's rules, and prove the output equal to a run with an empty store and that the reuse path checks out no commit.
- Mine: the key is the base tree's inputs digest under the head's patterns, marked as a run with no ledger and no exceptions, plus the head's engine id, policy digest and framework digest. Unmarked, a policy edit on the base commit gives the head's summary the same key, and `compare` read it as base code under the head's policy.
- Measured on PostHog, a branch that adds one preset rule, `--base-engine current`, 2 runs each: the second push 35.0 and 33.5 s CPU before, 1.6 and 1.7 s after (3.1 s with `--json-out`); a code-only branch 1.3 to 1.4 s in both builds. Same text, JSON and exit in all pairs.

**D185 (the build agent, Dec 7). `--json-out` costs about 1.5 s on PostHog, and is not repeated work; nothing changes.**
- What prompted it: the brief reported 58 s for `compare --json-out` against 33 s without, on a policy change.
- Found: the 25 s is the first push against the second, not the flag. The first `compare` of a policy change also runs head code under the base's policy (`head_base`) and stores it, so it takes 58 to 61 s wall with or without `--json-out`; the second takes 32 to 33 s in 0.3.5. Measured in alternating pairs: `--json-out` adds 1.0 to 1.8 s CPU on the policy branch and 1.4 s on a code-only branch.
- Where it goes: the JSON holds every row, here 4,902 advisory `public-surface` rows the text does not print, and each row names its owners. Owners are read when shown (D12), once per module: 1,224 modules through PostHog's owners provider (`owners_yaml`, glob matching), about 4.5 s under cProfile, about 1.5 s without it. No module is resolved twice.

## The Dec 8 review: inputs, pins and small gaps

From the review of Dec 8 (finding 7, 6a, S1, S2, S4, S5 and the levels gap). A builder built them, one commit each.

**D186 (builder, Dec 8, on the Dec 8 review). A module and a package with one name resolve to the package.**
- What prompted it: with `pb/dup.py` and `pb/dup/__init__.py`, the link's module index took `pb/dup.py`, the first path in sort order; CPython imports the package.
- Decided: the index keeps the package when both sit in one directory with the same suffix. Python reads the link's index, so no second resolver changes; `tach_map` already tried the package first.

**D187 (builder, Dec 8, on the Dec 8 review). `summary import` refuses an envelope that names a path.**
- What prompted it: the store joins the envelope's fields into a path, and an envelope with `engine = "../../../traversal-proof"` wrote outside the cache root.
- Decided: `Envelope.from_json` accepts only an empty field or one name of letters, digits, `.`, `_` and `-` that starts with a letter or digit, so no `/` and no `..`. Anything else is a summary that does not read: `summary import` prints "summary not imported" and exits 0, as for any other unreadable file.

**D188 (builder, Dec 8, on the Dec 8 review). An exception never makes a level pass.**
- What prompted it: `levels.py` skipped every allowed finding before it asked whether the rule is strict, so an exception on `wiring-watched` or `reached-watched` granted PostHog's Isolated skip (code read; no such exception exists today).
- Decided: an allowed finding of a strict rule, or an unknown one, fails the level, with the reason "an exception does not excuse it for a level". A known finding of a rule that is not strict still passes when an exception allows it. See `03-levels-and-isolated.md`.

**D189 (builder, Dec 8, on the Dec 8 review). Policy data files are run inputs, read from the snapshot.**
- What prompted it: with the policy root equal to the code root, `PolicyFiles.anchored` left a `classify` path relative, and `EdgeInventory` read it under the run's root, an empty scratch directory: every edge was unclassified. `check --index` read the file from its policy copy. Both runs had one summary key, so whichever ran first stored the answer the other read (review repro: exit 1 or 0 by order). An uncommitted edit to a pack's policy file also left the run on HEAD's tree, since the file was in the policy digest but not in the inputs.
- Decided: the run's input patterns hold the policy's data files (each rule's `classify`, each pack's policy files), so an edit to one makes a working-tree run, never a stored one; a `classify` file is read from the run's snapshot through `PLUGIN_ROOTS.file`, as packs read theirs; a `classify` file the snapshot lacks is a config error (exit 2), not an empty table.
- Mine: the same-root shortcut of `PolicyFiles.anchored` stays. With the file read from the snapshot, both roots read the same bytes, and the shortcut saves the digests of every data file on each run.
- Keys: summaries of a config with policy data files get new input digests once (a miss, principle 3).

**D190 (builder, Dec 8, on the Dec 8 review). A declared external the interpreter lacks is an unknown that names it.**
- What prompted it: the run reads third-party sources only from the interpreter's site-packages; in a venv without `rest_framework` a PostHog check differed by two findings, and nothing said why.
- Decided: each `[discovery] external` package with no directory in that site-packages is an incomplete item of the run-level rule `config:missing-external` (kind `producer-failed`), naming the package. It is attributed like a stale name: a change that adds it is its author's, one HEAD has too is inherited and shown.
- Considered and rejected: an extractor failure (cause `extractor`). It blocks every run and keeps every summary out of the store, so a machine that lacks one optional package could judge nothing; the docs read an unread external as a narrower reading (04, 09), not a failed one.
- Measured on PostHog (origin/chore/devex-hoglint-035-pin, `check --all`, a fresh cache each): in a venv with only Hoglint and Django, as `.github/scripts/hoglint_run.py` installs, 22 new findings (13 DRF imports under `facade-no-drf` and `aio-logic-no-drf`, 9 `export-shape`), 16 fewer ledger lines matched, exit 1, and seven `config:missing-external` items; with all eight externals installed, no new finding and exit 0. The levels and `watched --level isolated` answer the same in both, so the script's test selection is unaffected today; a `check` or `compare` in such a venv is not.

**D191 (builder, Dec 8, on the Dec 8 review). A base with a config that pins no Hoglint makes `compare` undecided.**
- What prompted it: `LockPin.read` gave None for such a base, and `compare` skipped the growth check with exit 0, as for a base that predates Hoglint.
- Decided: exit 2, "base scan failed", with the way out: pin Hoglint in the lock, or pass `--base-engine current`. Only a base with no config predates Hoglint. See `11-repo-and-packaging.md`.
- Considered and rejected: scanning such a base with the current engine unasked. It decides where the base's own engine is unknown; `--base-engine current` does it when a person asks, as for a pin a source checkout cannot find (Dec 3).

**D192 (builder, Dec 8, on the Dec 8 review). An installed engine refuses a tree that pins another version.**
- What prompted it: only the base's pin was read. A repo pinning 9.9.9 judged by 0.3.6 passed with no notice, and 0.3.5 passed commits that pin 0.3.6.
- Decided: an installed engine reads the `[engine] lock` of the tree it judges (the index's for `check --index`, the head commit's for `compare --head`, else the working tree's) and, when it pins another Hoglint version, exits 3 with one line: "hoglint X is installed, this tree pins Y; run `uv sync`". A tree that pins no Hoglint, and a source checkout, run as before. CI installs exactly the pin, and `compare`'s base engine runs `scan`, which does not ask.
- Considered and rejected: HEAD's lock for a plain `check` that judges HEAD's tree. The lock is no run input, so after a bump and `uv sync` HEAD's lock would name the old version while the working tree's names the installed one.

**D205 (builder, Dec 8, on the PR #37 review). A run of a git tree reads its policy's data files from the policy root.**
- What prompted it: D189 kept the same-root shortcut of `PolicyFiles.anchored`, so a plain `check` read a `classify` file from the tree it judged. Its HEAD baseline judges HEAD's tree under the working tree's policy (D40), so on a cold cache a classify file new in the working tree was read from HEAD, where it is missing, and the check exited 2.
- Decided: with `always` (a run of a git tree) every data file is anchored to the policy root, even when that root is the code root. A plain check reads the working tree's files, which the policy digest hashes; `check --index` and `compare --head` read their policy copy, as before; a run of the working tree reads its snapshot, as D189 says. A summary key still holds one answer: what a run reads is what the policy digest hashed. A config error names the file as the config does, not by its absolute path.
- Amends D189's "Mine": the shortcut stays for a run of the working tree only.

## A rule or watched cover can never go silently empty (Dec 8)

From finding 4 of the Dec 8 review. A typo in policy fails loudly.

**D193 (builder, Dec 8, on the Dec 8 review). An `edge.<name>` a selector reads is a declared attribute.**
- What prompted it: the `edge` root of a selector accepted any name, and the engine reads a name no edge carries as none. The cover `edge.kind == 'import' and src.package != dst.package and edge.resolutoin == 'resolved': dst` watched nothing with the run complete and exit 0; `edge.kindd == 'import'` in an edge rule gave no finding.
- Decided: core declares the attributes the link and core's producers emit; each `pack.toml` declares its producers' in `[vocabulary] edge_attributes`; the catalog is closed, so any other `edge.<name>`, in a selector, an identity column or a rule cover's column, is a config error with the closest name. `edge.producer`, a field the engine always read, is now in the catalog by name. A model-repository test fails when an edge carries an attribute nothing declares.
- Mine: names only, no types or values; and the drift test reads the attributes the model repository's edges carry, over parsing the emit sites in Rust and Python. It catches an attribute only where the model repository exercises its producer; the rest are declared by reading the emit sites once.
- Found while reading: a relation's `kind` attribute and a registered hook's `label` attribute are shadowed by the edge's own `kind` and `label`, so no selector can read them. Not changed.

**D194 (builder, Dec 8, on the Dec 8 review). A policy glob that matches no file is a stale name; `expected = false` opts an entry out.**
- What prompted it: `config:stale-name` checked literal paths only. A renamed folder left an `[[assign]] match = "app/sources/{vendor}/**"` matching nothing, the rules on its field selected nothing, and the run passed.
- Decided: every glob of `[[assign]]` (`match`, `except_paths`), of an export's `paths` and of a zone's `paths` that matches no graph module's path is a `config:stale-name` item. Rust answers which (`Rules::unmatched_globs`), so the glob dialect stays in one place; Python words the items. `expected = false` on an `[[assign]]`, `[exports.<name>]` or `[zones.<name>]` turns the check off for that entry.
- Mine: extend `config:stale-name` rather than give `[[assign]]` the `[kinds]` guard (`expected = true`, opt-in, making the reading rules incomplete). The literal-path check already lived there for the same entries, and a guard nobody asks for catches nothing; the word `expected` keeps its meaning across sections with the default flipped. Export and zone globs are in because they select files for rules the same way.
- Not checked: an `except`/`only` capture filter that leaves an assignment with no file, and `[fields] required_on` globs.

## A file the engine cannot read is never clean (Dec 8)

From findings 1 and 6c of the Dec 8 review.

**D199 (builder, Dec 8, on the Dec 8 review). Every source the engine has no facts of is `source:unreadable`, not only one it cannot read.**
- What prompted it: finding 1 of the Dec 8 review. A file with a syntax error, or one that is not UTF-8, got empty facts and one `unparsed` edge that no rule read: `check` and `compare` exited 0, `watched` said complete, and a product passed with that file's imports unseen.
- Decided: every `unparsed` edge is a `source:unreadable` item, whatever its status (`read_error`, `decode_error`, `syntax_error`). The record carries the parser's words in an `error` key (`line L, column C: ...`), the edge carries them as its `error` attr, and the item's reason prints them. A file kept broken on purpose goes in `[discovery] exclude`: an excluded file starts no edge.
- `watched`: the item has no subject, so `complete` goes false for the whole answer, every group. The file's imports are unknown, so no group can be told apart as one it could not reach; a narrower scope would have to read the file it cannot read.
- The hook: as for a read error, a broken file is the commit's when the commit adds it or changes its bytes, and then blocks with exit 2 and the parser's line and column. One the commit leaves alone is counted under "outside your staged lines will fail CI".
- Kept: a summary that holds such an item is still never stored (D32 amended). A syntax error is a function of the bytes, so storing would be exact, but a repo with such a file fails `check` until it excludes it, so the cost is only time and only until then.

**D200 (builder, Dec 8, on the Dec 8 review). The extractor parses with the newest grammar the pinned parser knows, Python 3.15.**
- What prompted it: finding 1. The parser was pinned to the 3.14 grammar on purpose, so a PEP 810 `lazy import` was a syntax error, and with the change above an unreadable file: safe, but a monorepo on 3.15 would fail every run.
- Decided: `ruff_python_parser` 0.0.20 already knows 3.15; parse with it. A lazy import gives the same import row as an eager one: the module runs at the name's first use, so the edge is a runtime edge. 3.15 removes nothing that 3.14 accepts (the one removal ruff gates on went in 3.8), so no file that parsed before stops parsing.
- Syntax newer than the parser stays a syntax error, so such a file is unreadable, never clean. A newer grammar needs a parser bump, which moves no row it does not name only if the stored rows say so.

**D201 (builder, Dec 8, on the Dec 8 review). A file nested deeper than 1,000 syntax levels is `too_deep`, an unreadable file; the walk gets a stack of its own.**
- What prompted it: finding 6c. `x = app` and 20,000 `.b` steps, which CPython compiles, overflowed the stack and killed `check --index --lines` with a signal and no output, so the pre-commit hook let the commit through. On Linux the same file aborts the extractor at 20,000 steps, not at 5,000.
- Found: both overflow. The parser recurses on right-nested forms (brackets, calls, `**`, `not`, unary minus, lambdas, conditionals, indented blocks) and died at 5,000 levels on a 2 MB worker stack; left-nested chains (`.b`, `+`) it builds in a loop. The extractor's walkers recurse on every form and died between 2,000 and 5,000 levels in release.
- Decided: ruff's `stacker` feature grows the parser's stack on the heap. After the parse, a visitor that stops going down at `MAX_DEPTH` (1,000 nodes) finds a deeper tree. Such a file gets status `too_deep`, with the line where it goes past the cap, and becomes a `source:unreadable` item. Dropping recurses too, so its tree is dropped on a thread whose stack is 512 bytes per token, at most 256 MB; a tree that needs more, or whose thread cannot start, is leaked instead. `extract` runs on a stack of its own (`stacker::maybe_grow`, 32 MB, `WALK_STACK`), whatever thread calls it: a rayon worker's 2 MB, a macOS thread's 512 KB. So the cap holds the same on every platform.
- Why 1,000 and 32 MB: the deepest file in the PostHog monorepo nests 165 `ast` levels (p99.9 is 24), and CPython refuses 200 nested brackets and 100 indents. A test walks the deepest tree of each of 13 shapes that the cap lets through, from a 2 MB thread in a debug build: it needs between 8 and 16 MB there, and release fits in 4 MB.
- Considered: a depth guard in each recursive walker. There are many walkers, and the parser would still overflow. A cap with no stack of our own holds on Linux but not on a 512 KB macOS thread. A thread per file would hold too; `maybe_grow` is one call that maps a stack only when less than 32 MB is left (on a worker thread, for every file).
- Measured on PostHog (`check --all`, 32k files, cold cache, 2 alternating pairs against 0.3.6 built from b10691f, same Python): wall 48.6 to 49.4 s and 52.0 to 52.6 s, inside the spread, so not resolved; about 1 s more user and 0.85 s more sys CPU in both pairs, an estimate of the per-file stack mapping. Warm runs, which reuse the facts, show no difference. No file is `too_deep` or unreadable, and the JSON report equals 0.3.6's.
- Found on the way: nested conditionals were exponential in the walker's kind reading (22 levels 1.8 s); fixed in its own commit.
- Amended (round 1 of PR #40): the drop stack was 512 bytes per source byte, grown with `stacker::grow`. A 4 MB comment after 1,100 `.b` steps asked for over 2 GB; under a 1 GB address-space limit the mmap failed, `stacker` panicked and the extractor exited 101 with no record. Comments and blank lines add bytes but no depth, so the stack now counts the other tokens: dropping took at most 140 bytes per token in a debug build over the 13 shapes at 100,000 levels. The thread start is fallible, unlike `stacker::grow`, so a failed allocation leaks the tree, memory held until the process ends, and the file stays `too_deep`. Rejected: an iterative drop, which would take every child out of every node kind by hand and break on each parser bump.

## Import channels that leave a trace (Dec 8)

From finding 2 of the Dec 8 review.

**D195 (builder, Dec 8, on the Dec 8 review). A computed path or patch target the link cannot read is an unresolved `dynamic-import` edge, under three conditions that keep it to real paths.**
- What prompted it: finding 2a. `hands_computed_path` counted only an f-string, a `+` or an unbound name; a subscript (`import_string(R[k])`), a call (`patch(fn())`), `.format`, `%`, an imported constant and `patch as p` left no edge and no unknown, and an f-string lost its literal head.
- Decided: every first argument but a string literal or a name bound to an object is computed; an imported string constant is read as its text, a sink; an aliased `unittest.mock.patch` / `mock.patch` is a patch callee (`CoreConfig.patch_aliases`, which the extractor also watches); the extractor keeps a computed argument's literal head (`{"o": ..., "h": ...}`), and its dotted part is a `dotted-path` edge with `literal = "head"`.
- Mine, against the review's proposal "emit an unresolved edge when no candidate": the unresolved edge needs (a) a value built at run time and no container (an argument vector's items are read one by one), or an imported name whose value the link cannot read, not a name of the file's own scope; (b) no candidate: no head that names a first-party module file or a third-party name (a head under a library, `os.path.` or `django.contrib.`, is one, checked before the head is read as a first-party path; PR #39 review), no string of the file that names a module; (c) a callee the module binds, imports or has as a builtin, not a method of a local value, and for a patch callee one that resolves to `unittest.mock.patch` or `mock.patch`. A head that names a package still leaves the leaf unknown, so it gets both edges.
- Why: on PostHog the last-name match of `patch` and `setattr` takes about 10,300 `patch(f"...")`, 3,800 `patch(name)`, 2,700 `setattr(name, ...)` and 420 `patch(call())` sites, most of them `self.client.patch(url)`, `setattr(self, ...)` or `patch(f"{MODULE}.x")` next to the module's string. An unresolved edge at each would add thousands of unledgerable `dynamic-imports` unknowns that name no path; (a) to (c) keep the ones where the file gives no answer at all.
- The constant is read in the call's own scope (PR #39 review): only a name that reads a `from m import X` there is read as its text. A parameter, an assignment or a loop variable of the same name is a local, read as today; a function-local import is read where it imports from. Which reads are imports comes from the extractor's `refs` and `uses` rows, which follow Python scoping.
- The written limit that stays: a path a function takes as a parameter (`def load(p): import_string(p)`) is read as today, through the strings of the file.

**D196 (builder, Dec 8, on the Dec 8 review). A name bound in more than one runtime branch follows every binding, one edge each.**
- What prompted it: finding 2b. A module table keeps the later binding, so `try: from pb.target import X as pick` / `except ImportError: from pb.facade.api import plain as pick` resolved `pick` to the fallback only, and an Isolated product passed with `pb.target` unwatched; swapping the branches made it fail. The same for `if settings.DEBUG: ... else: ...`.
- Decided: follow every runtime binding, over marking the reference ambiguous. `Core::branch_hits` walks a resolved name's chain; at each module-level name with more than one binding it takes the other imports and aliases that run (not under `if TYPE_CHECKING:`, and not replaced by a later binding in no branch, as `from a import X` then `X = X.copy()`), resolves each as far as it goes, and `push` adds one edge per hit for the kinds the covers read (`import`, `reference`, `dotted-path`).
- Why: it is one place (`push`) and needs no rule to learn a new state. An ambiguous mark would make coverage fail closed on every `try`/`except ImportError` fallback in reach, and the covers already know how to ask for a chain's files; with an edge per binding the product passes when both files are watched. Nothing deletes an edge: the kept binding's edge stays as it was.
- Bounds: at most 16 other hits per name; past that, the edge gets one more row, unresolved, so the rules that read it go incomplete (an exhausted budget is unknown, never clean; PR #39 review). The table's own answer (`names`) does not change, so every other reader of a binding reads as before.

**D197 (builder, Dec 8, on the Dec 8 review). The closure and the group graph read the run's import pairs; `map` stays tach's.**
- What prompted it: finding 2d. `watched` built the closure from the tach-compatible map, which leaves out both branches of `if TYPE_CHECKING:` as tach does, while `Context.TYPE_CHECKING_ELSE` marks the else branch as code that runs. A file only that branch imports was in no closure.
- Decided: `TachMap.runtime_pairs` counts every import but a type-only one, and a computed path's literal head (`literal = "head"`, D195), each at the module the link resolved it to (its `module` attr), with tach's file resolution only for an edge that has none; `watched` reads it for the closure and the group graph. `map` and `--map` print tach's pairs, unchanged.
- Why the link's module: tach strips one name at most, so a patch target into a nested attribute (`f"a.mod.Class.inner.method_{x}"`) found no file, and the module the link resolved stayed out of the closure while the target counted as read (PR #39 review).
- Why the map stays: it is tach's map for readers that expect tach's answer, and for tach the else branch is skipped too, so it is not wrong for tach. Only the closure promises what runs.
- Live exposure on PostHog when found: three else-branch imports, all in eval scripts.

**D198 (builder, Dec 8, on the Dec 8 review). An unresolved dynamic import in a product's own code costs the skip through the preset, not the engine.**
- What prompted it: finding 2c. `dynamic-imports` is not in PostHog's `[levels.isolated].requires`, so an inherited unresolved dynamic import inside a passing product left `watched` complete and the product passing, with the loaded files in no closure (`products/warehouse_sources/backend/temporal/data_imports/sources/generated_configs/__init__.py:28`; `fileupload.py` is in no closure).
- Weighed on PostHog (`chore/devex-hoglint-035-pin`, with 2a, 2b and 2d): 118 `dynamic-imports` unknowns, 44 in passing products. (a) engine, an unknown in the group's closure fails the group: 8 products. (b) preset, `requires` adds `dynamic-imports`: 11, the 8 plus `stamphog`, `tasks` and `workflows`, whose only unknowns sit in their own tests. (b') preset, `requires` adds a second edge rule over `dynamic-import` with `contexts = { exclude = ["test"] }`: the same 8 as (a).
- Decided: no engine change; the proposal for the architect is (b'). (a) is not clearly better: on PostHog it selects the same products as (b'), and it would put a second verdict in `watched` that `check`, its reasons and the level lines of the ledger do not show. A product's own tests run on every change to it, so their unknowns cost no skip.
- The proposed rule, as `tests/model_repo/test_import_channels.py` applies it to a copy: `[rules.isolated-dynamic-imports]` with `primitive = "edge"`, `kinds = ["dynamic-import"]`, `contexts = { exclude = ["test"] }`, `from = "src.registry_loader == none"`, `deny = "false"`, `on_unresolved = "incomplete"`, `ledger = false`, and its id in the level's `requires`. A registry loader the root config declares is the way out for a product that loads by pattern (warehouse_sources, autoresearch).

## The Dec 8 review: retargets, the ledger header, review rows

**D202 (builder, Dec 8, on the Dec 8 review). A target renamed or split on the target side is a retarget, admitted for review (finding 5a).**
- What prompted it: renaming `charge` to `charge_card` and fixing its importers failed `compare` with "public-surface products.billing.logic.charge_card: 0 -> 1"; move admission maps whole-file git renames only.
- Decided: see `02-policy-exceptions-ledger.md`. A grown line is admitted when its target is a core symbol new in the head code, the same source module lost at least as many lines of the same rule and other identity columns on core symbols gone from the head code, and old and new target share a package directory. Listed under `admitted_retargets`; `check --write-ledger` records them as moves.
- Mine: the review proposed a match on (rule, source module, kind, count) with no anchor on the target. That lets a source swap a deleted symbol in one package for a new one in another, so the anchor is the target's package directory. Counts are pooled per group, which admits splits whose importers use one half, and fails an importer that now uses both halves of a symbol it used once.
- Mine: constants and other names that are no core symbol are never retargets on either side: the graph cannot tell that one was absent from the base.
- Mine (PR #41 review round 1): only a rule whose identity holds `src.module` is read. With `["dst.symbol"]` every line's other columns are empty, so a deleted target another module used paid for this module's new one. Recovering the source from the witnesses was the other way, and it fails for some identity a preset can write: the summary keeps witnesses only for the modules a git rename touches, so a lost line usually has none. Such a rule's renamed target stays code growth for a person to record.
- Attacks tested (`tests/rules/test_retargets.py`): an unrelated deletion paying for a new import, an existing target, another package directory, more uses, both halves from one use, an old target kept, a constant on either side, another edge kind, an identity with no source module, a top-level module, defs of two package initializers under one parent, an excepted half of a split leaving the other half unpaid, a file renamed elsewhere, and a real new crossing beside a rename on a real repo.

**D203 (builder, Dec 8, on the Dec 8 review). The ledger names no policy; a conflicted ledger is written again from HEAD's ledger (finding 5b).**
- What prompted it: two branches that each edit the policy conflicted in the ledger on its hash, and the right hash is a third value. A conflicted ledger said "stop and tell the person".
- Decided: the header is `# schema=<n>`; `check` reads a policy change from HEAD's config. Every reader of the hash was checked: equality (line equality already proves the ledger is the scan) and `head_ledger` (HEAD's config gives the same answer, or a stricter one). `compare` never read it.
- Decided: a ledger with conflict markers is the one problem `ledger-conflict`: take master's ledger, then run `hoglint check --write-ledger`.
- Mine: `--write-ledger` on a conflicted file starts from HEAD's ledger, not from the text: it keeps no line of either side that the scan does not write, except the level lines and removal records HEAD's ledger holds. In a rebase HEAD's ledger is master's. In a merge of master into a branch it is the branch's, so debt master added is refused until a person records it, which is what the hook says of those lines against HEAD anyway.
- Not built: a git merge driver (the architect is asking the owner).

**D204 (builder, Dec 8, on the Dec 8 review). `compare --json` lists the rows a person reviews, and says when there are any (finding 8, the JSON part).**
- What prompted it: admitted moves and the other review sections pass with exit 0, and PostHog's CI report writes them only to the step summary of a green job, so nobody reads them.
- Decided: two top-level keys, added in format 1 (a new key does not move the format): `review_required`, true when any section with `review` true has a row, whatever the exit code; and `review`, one row per growth key that passed only for a person's review, `rule`, `key`, `from`, `to` and `why` (`move`, `retarget`, `export`, `exception`, `policy` or `shrink`). `from` is the base scan's debt on the key (base code, base policy), `to` the head scan's (head code, head policy); PR #41 review round 1 found `to` read the head code under the base policy, which said 0 -> 1 where the head reports 0.
- Mine: `policy_changes` and `new_limit_sites` count for `review_required` but are not in `review`: they are not growth, and the policy files' code owners already gate them. Where the rows go (a PR comment, an acknowledgement check for the target's owners) is the consumer's choice in PostHog's CI report; Hoglint only makes them findable.

## The Dec 8 review, wave 2: smaller items

From the Dec 8 review (S3, S6, S8 and three smaller findings). A builder built them, one commit each.

**D206 (builder, Dec 8, on the Dec 8 review). A base engine that cannot run leaves `compare` not judged: exit 3, not 2.**
- What prompted it: every base-engine failure (`EngineInstalls.install`, `BaseEngines.pinned`, the scan's `EngineError` paths) made `compare` exit 2. PostHog's pre-push hook blocks on exit 2 and continues on exit 3, and its CI told the two apart only by grepping "the base engine".
- Decided: a base engine that cannot install, start or answer exits 3 with its message and the full report. That covers every `EngineError` of the base scans, a lock this run cannot read, a pin a source checkout cannot find in the base (`unscanned` now raises), a base scan with a producer failure the head lacks (`drop_incomplete_base`), and a base scan of the head that cannot judge moves. The line reads `base engine could not run (not judged): <reason>`; JSON keeps the reason in `base.failure` with `verdict = "not-judged"`.
- Kept at exit 2: a blocking unknown of the head's own run, which is an answer about the code and wins over the base; an unknown the head adds to base code under the head's engine (introduced, ambiguous), which the base engine is not needed to see (exit 2; a failing head check alone exits 1, with the base failure beside it); and a base with a config that pins no Hoglint (D191), which is the base's config, not an engine that failed.
- Considered and rejected: exit 3 for every base failure, D191's included. A base that pins nothing is fixed in the repo, not in the environment, so a push should stop on it.
- PostHog: `.github/scripts/hoglint_shadow.py` lists problems by the prefix `base scan failed (blocks): `; it needs the new prefix `base engine could not run (not judged): ` too, or it reads the exit code. Not edited here.

**D207 (builder, Dec 8, on the Dec 8 review). A provider reads only inside the scanned tree.**
- What prompted it: a commit's config could point `[providers.<name>] file` of `codeowners` at `/etc/passwd` or `../x`; a working-tree run read it, and its text reached the `owners` of the JSON report.
- Decided: a provider or coverage adapter declares `path_options`, the options that name a file it reads (`file` of `codeowners`, `provenance` and `yaml-key`; `files` of `owners-yaml`). A value that is absolute (POSIX or Windows) or whose normalized form starts with `..` is a config error naming the key, such as `providers.owners.file`. So is a value of the wrong type (`file = 7`, `file = true`, a bare string for `files`): `file` takes a string, `files` a list of strings (`path_lists`), checked before any path is read from it. A plugin that declares none is checked by its declared inputs, under its own key. A `..` that stays inside (`docs/../CODEOWNERS`) is allowed.
- Not covered: a symlink inside the tree that points out of it, read by a working-tree run. A run of a git tree reads blobs, so a link there is its text.

**D208 (builder, Dec 8, on the Dec 8 review). A shadowed edge attribute is renamed at its producer: `field_kind` and `target_label`.**
- What prompted it: D193 found a relation's `kind` attribute and a registered hook's `label` attribute shadowed by `edge.kind` and `edge.label`, the edge's own fields, so no selector could read them.
- Decided: rename them where the Django pack emits them. A relation's kind (`fk`, `o2o`, `m2m`, `generic`) is `field_kind`; the label a registered hook's arguments name is `target_label`, the name a relation already uses for its target model's label. `[vocabulary] edge_attributes` refuses a name that is an edge field (`kind`, `shape`, `use`, `label`, `context`, `resolution`, `surface`, `producer`, `ordinal`), and the drift test fails on an emitted one.
- Considered and rejected: a way for a selector to reach a shadowed attribute (`edge.attrs.kind`). It is a second syntax in the Rust and the Python selector dialects and in identity columns, for two names; renaming moves no rule.
- Presets: no preset line changes. Neither PostHog's preset (`tools/hoglint/presets/posthog.toml`) nor the model repository's copy reads `target_label` or `field_kind`, and every `edge.kind` / `edge.label` there means the edge's kind and label (identities, growth keys, `edge.kind == 'dotted-path'`, the `wiring-watched` covers), which do not change.
- Named delta on the model repository: 16 edge rows (14 `relation`, 2 registered `reference`) and one `public-surface` finding's evidence edge, each the base row with the attribute renamed (checked by mapping the base rows, as multisets). Summary keys change with the engine id, so a stored summary is a miss once.

**D209 (builder, Dec 8, on the Dec 8 review). The cache prune keeps engine installs and extractors whole (S3).**
- What prompted it: `CacheRoot.prune` unlinked loose files by time, so `engines/<version>` lost files one by one (a real cache had `engines/0.2.4` with 106 of about 240 files), and an install's files keep the old times uv gives them from the wheel, so a fresh install looked 30 days old at once.
- Decided: each entry of `engines/` and `extractors/` is a unit (`Unit` in `hoglint/ledger/store.py`). Its last use is the newer of its directory's time and its `.last-used` mark, which `EngineInstalls.target`/`keep` and `ExtractorStore.find`/`keep` touch on each use; its size is all its files. Units and loose files share the age bound and the 1 GB budget, least recently used first. A unit goes by one rename to `.removing-<name>-...` and then a delete, so its path holds a whole unit or none; a leftover `.removing-` entry goes at the next prune. A unit whose rename fails, or whose delete leaves part of it, keeps counting toward the budget, so the prune goes on to the next entry. `EngineInstalls.whole` still reads a partial install as missing.
- A unit with no mark, from an older engine, counts as used when its directory was made, which is about its install time.

**D210 (builder, Dec 8, on the Dec 8 review). One table holds the capture glob dialect, and both implementations answer it (S8).**
- What prompted it: `hoglint/globs.py` (coverage globs, inputs) and `src/link/rules/glob.rs` (every label glob, D168) implement one dialect with captures, with no test that they agree.
- Decided: `tests/rules/glob_dialect.txt` lists 52 pattern, path and answer rows: `**/` and `**` at the start, middle and end, `*` and `?` at segment edges, captures (repeated, adjacent, greedy splits, empty segments, non-ASCII, a newline), regex characters that must stay literal, and patterns that are refused. `tests/rules/test_glob_dialect.py` and a test in `glob.rs` read it.
- Found and fixed: a brace that is no capture name (`{a,b}`, `{9x}`, `{}`, `{a-b}`) was a capture under that name in Rust, so a label glob `products/{a,b}/**` matched every product and a run passed, while Python refuses it. Direction: the docs define a capture as `{name}` with a name `[A-Za-z_][A-Za-z0-9_]*` (`CAPTURE_RE`, and the names `fill` replaces), and alternation as turbo's dialect only, so Rust now refuses such a glob as it refuses an unclosed brace. No preset holds one in a label glob; PostHog's `{contracts.py,contracts}` is a required-file entry, which Python expands.
- Not changed: a malformed label glob stops the run with exit 3 ("the native evaluator failed: glob ..."), not a config error naming the key. Worth a schema check of every label glob later.

**D211 (builder, Dec 8, on the hook warm). git's hook environment never reaches a checkout.**
- What prompted it: PostHog's hooks start `hoglint compare` after a checkout, merge, rebase or commit, and git hands its hooks GIT_INDEX_FILE (and GIT_DIR, GIT_PREFIX and others). `git worktree add` for the base checkout then wrote the base's files into the developer's index: in a linked worktree a file the branch added showed as a staged deletion; in the main clone, where git gives a relative path, the checkout failed.
- Decided: every git call hoglint makes runs with git's `local_repo_env` removed (`REPO_ENV` and `git_env` in `hoglint/ledger/listing.py`), the repository given by `-C`. That covers making, populating and removing a checkout, every read of a commit, tree or blob, `check_root`, the stamp's `rev-parse HEAD`, the install command and the environment of a base engine that runs in its own process. `GIT_CONFIG_PARAMETERS` and `GIT_CONFIG_COUNT` stay: they carry `git -c` settings and name no repository.
- Kept GIT_INDEX_FILE, on purpose: the readers of the index and the working tree of the repo hoglint runs on. They are `write-tree`'s `rev-parse --git-path index` (`check --index` judges the index git hands the pre-commit hook, which `git commit -a` or a commit of named paths makes a temporary one), `ls-files -s` (the index snapshot and the working tree's listing), `git status`, the working-tree diffs of `changed_paths`, and turbo's `ls-files`. GIT_DIR and the rest are removed there too; `-C` names the repository.

**D212 (builder, Dec 8, on the hook warm). SIGTERM unwinds the run and exits 3.**
- What prompted it: a hook's watchdog sends TERM at its deadline. Python's own SIGTERM handling ends the process on the spot, so `Snapshots.close()` and the work directory's exit never ran, and every timeout left a base checkout (a full copy of the repo) and its `.git/worktrees` entry behind.
- Decided: `main` installs a SIGTERM handler that raises `Terminated` (a BaseException, so no `except Exception` swallows it) in the main thread and ignores a second TERM, so the cleanup finishes. A first TERM that lands while the run removes its checkouts (`Snapshots.close()`) or its work directory is held back by `SigtermDeferred`: it is recorded, the removal finishes, the previous handler comes back and the TERM is sent again through it, so the run still ends as stopped by SIGTERM. Raised inside `git worktree remove`, it left the `.git/worktrees` entry registered and skipped the checkouts after it. Outside the main thread nothing changes. The run unwinds through `Snapshots.close()` and the `TemporaryDirectory`, then reports `hoglint could not run: stopped by SIGTERM.` and exits 3, with the `--json-out` object every run that could not run writes. `Snapshots.commit` lists a checkout before `git worktree add` runs, so a TERM during the add removes it too: git dies before it drops the worktree's `initializing` lock, so the run removes its own checkouts with `worktree remove -f -f`, and when that fails deletes the directory and runs `git worktree prune`. A base engine that runs in its own process gets the TERM passed on and 3 seconds to unwind through its own handler (a hook's watchdog KILLs this run soon after its TERM, and this run still removes its own checkout) and remove its work directory and checkouts; then it is killed. `subprocess.run` alone would kill it at once. The previous handler comes back when `main` returns.
- Exit 3, not 143: `hoglint help hook` gives exit 3 as "hoglint could not run; the commit continues; CI runs the full check", which is what a run stopped at a deadline is. A hook that wants to tell a timeout apart knows it sent the TERM.
- Not covered: a TERM that lands inside a long native (Rust) call takes effect when the call returns to Python; a KILL still leaves the checkout, which `git worktree prune` clears, or `git worktree remove -f -f` when the KILL landed during the add and left it locked. A base engine that does not exit within its 3 seconds is killed and leaves its work directory.

**D213 (builder, Dec 8, on the hook warm). compare's JSON says in a boolean when a stored summary stood in.**
- What prompted it: `base.source` and `head.source` said it only in words ("the stored summary ...", "... so the full base scan ran"), and PostHog's telemetry matched those words to tell whether the hook's warm-up worked.
- Decided: `base.from_store` and `head.from_store`. `true` when a stored summary stood in for the scan of that side, `false` when the scan ran, `null` when there is no base scan (the base predates hoglint, pins no engine, or its engine could not run, which `fail_base_engine` resets). The base's is about the base scan `source` describes (base code under the base engine and policy), not the other base-side scans. A compare that judged nothing has `null` in both. The words stay as they are.

**D214 (builder, Dec 9, on the CI commands). `hoglint ci report` shows a check's JSON in a GitHub Actions step; an advisory row's advice is its rule's `ways`.**
- What prompted it: PostHog's `.github/scripts/hoglint_ci_report.py` (558 lines) read the JSON's field names and section keys, so an engine change needed a coordinated PostHog change, and every adopter on GitHub would copy it.
- Decided: `hoglint ci report <json file> --stderr <file> --status <exit> [--base <rev>] [--format github]`, in `hoglint/ci/report.py`, its parser in `hoglint/ci/cli.py` (one `add_ci_parser` call in `hoglint/cli.py`). The port keeps the script's classes and output: annotations, the step summary, the log behind `::stop-commands::`, the first stderr line when there is no JSON, and exit 0 always. It runs before a repo is read, like `help`: it needs no config and no engine. The diff against `--base` runs in `--repo` (default the current directory). `--stderr` and `--status` are required; the script defaulted them. `github` is the only format.
- Decided: the advice under an advisory row comes from the policy field that already carries it, the rule's `ways` (the JSON's `rules` map holds them for every rule a row names): each way with its safety label, under the rule's first advisory row in the summary and in each notice, after "Does not block.". A rule with no `ways` gets "CI records it. `hoglint explain <rule>` says what it reports." The script's `public-surface` text was the rule's first way plus "it does not block", with the target product cut out of the message; the engine does not parse its own messages, so that name goes. A preset that wants other CI words for its advisory rows changes the rule's `ways`, which `explain` prints too.
- Decided (PR #44 review): an advisory row is also an entry of `advisory_unknowns`, the unknowns of advisory rules. On a changed line it is a notice and a row under "reports only", like an advisory finding; the closing count and the log's count add `counts.advisory_unknowns` when it is not 0. Before, they showed nowhere.
- Decided (PR #44 review): each row's own `blocking` decides where it goes, not its status. A blocking row on a changed line is a warning and sits under "blocks"; one on other lines sits under "Not on lines this PR changes" ("These rows block as well"). A new row with `blocking` false (`check --lines` off the staged lines, an extractor unknown, exit 3) is a notice on a changed line and sits in its own section, "New rows that do not block in this run", shown only when it has rows. Before, `check --lines --json` gave "nothing blocks" followed by "These rows block as well".
- Words: "comes from master" in the summary's last section is now "comes from the base": core names no branch.
- Considered and rejected: a rule key for CI advice (`ci_advice`): a second text for the same rows next to `ways`, with a schema key, a JSON key and a page line, for one rule's wording.

**D215 (builder, Dec 9, on the CI commands). `hoglint ci facts stage` and `install` carry the fact databases; the workflow keeps transfer and provenance.**
- What prompted it: PostHog's `.github/scripts/hoglint_fact_cache.py` (298 lines) knew the store layout, `<cache root>/facts/<facts id>-l<layout>.sqlite`, and its sidecar files, so a layout change needed a coordinated PostHog change.
- Decided: `hoglint ci facts stage <dir>` and `hoglint ci facts install <archive> <staging dir>`, in `hoglint/ci/facts.py`, with the script's checks unchanged: every member a regular file named `facts/<database name>`, each name once, 4 GiB unpacked at most, all checked before any is written; unpacked into the staging directory only; each database copied to a temporary name in the root, `PRAGMA quick_check`, then renamed; a database whose file or `-wal`/`-shm` the root already has is never replaced. The name pattern moves next to the name's maker (`DATABASE_NAME` in `hoglint/native/factdb.py`); the root comes from `cache_root()`.
- Decided: `install` always exits 0 (the script exited 1 on a refused archive), so a failed install can never fail the step; it says so in one line, a `::warning::` with `--format github`. `stage` exits 1 when the root holds no database, as the script did, so a workflow can skip the upload.
- Decided (PR #44 review): every workflow command the `ci` commands print goes through one helper, `hoglint/ci/github.py`, which escapes the message the way GitHub's toolkit escapes data (`%`, CR, LF) and a property also `:` and `,`. An install warning can quote an archive's text (`quick_check` names a table of a damaged database), and a line break in it ran the rest as another command.
- Decided (PR #44 review): the checked copy is published with `os.link(partial, target)`, then the partial is removed, instead of `os.replace`. Another process can create the database while the copy is checked, and a rename replaced it under an open writer; a link fails when the name exists, and that database counts as taken, like one the root had before. A filesystem without hard links costs a cold scan with a warning.
- Left in the workflow: downloading and uploading, credentials, which run may write the archive and which may read it (the script's mirror selection), timeouts. A checksum finds damage, not a forged database.



**D216 (builder, Dec 9, on the hook mode). `hoglint hook warm` and `hoglint hook pre-push` carry the engine's side of a repository's hooks.**
- What prompted it: PostHog's hooks carry the engine's semantics in about 400 lines of POSIX shell (the merge base, a watchdog, the exit policy, and a background warm with a mkdir lock, stale-lock rules, a done marker that cannot see store eviction and pid checks). The owner approved an engine hook mode; the architect's brief named the commands, flags, outcomes and exit codes. What stays in the repository's hooks: which engine runs for which commit, whether and when to warm, the upstream, telemetry delivery.
- Decided (architect): the commands, `--upstream`, `--background`, `--deadline` (300 s for a warm, 120 s for a pre-push), `--wait` (60 s), `--json-out`, the outcomes and the exit codes (a warm exits 0 or 3, never 1 or 2; a pre-push passes compare's 0, 1 and 2 through and gives 3 when hoglint did not judge the commit), and one `flock` per merge base and engine under `<cache>/warm/<merge base>-<engine id>.lock`, opened with O_NOFOLLOW.
- Decided (builder, changed in round 1 of the review): the warm runs one child, `hoglint warm-base --base <merge base>` (`Commands.warm_base`), under the deadline. It computes the key `base_scans` reads (`Commands.base_key`, shared by both): the merge base's code under the engine the merge base pins and its policy, with the merge base config's framework. It checks the store with the same coverage check for the empty rename scope, reading the envelope section (scope, triples) and the incompletes only: one of the sections compare reads besides that went bad costs the push a scan, never a wrong answer. On a miss it scans the merge base the way `base_scans` does (`Commands.scan_base`, shared by both), through the pinned engine when that is another version, and checks the store again: `warmed` only when the summary is stored then, so a scan the store refuses (an unread file, an extractor failure) is `could-not-run`. A branch that renames modules still scans the base at push. Before, the warm ran `compare --base <mb> --head <mb>`: across a pin bump that compare refused the head's pin (the merge base pins another version) and stored nothing, and the lookup ran in the parent, outside the deadline, while it held the lock, where resolving the pinned engine may install it and ask it for its id with no timeout.
- Decided (builder, round 1 of the review): any other failure of a hook command itself (git missing from PATH, a temporary file that cannot be made, a child that cannot start) is the outcome `could-not-run`, exit 3, with the outcome object written; escaped, it exited 1, which a pre-push hook reads as a blocking finding. Ctrl-C (130 for a pre-push) and SIGTERM stay as they were.
- Decided (builder): a lookup whose store fails is a miss (a cache problem is never a failed run); the scan then decides. A lock file that does not open is `could-not-run` for a warm and no wait for a pre-push.
- Decided (builder): the lock file opens with O_CLOEXEC, so the child a warm starts never holds it: a warm killed with SIGKILL frees the lock at once, even while its child runs on. That orphan is not stopped (no deadline holds it any more); it ends on its own and stores its summary, and a next warm may scan the same base once more. The lock files stay: each is empty, and removing one that a process may hold or open races. The cache root's prune skips `warm/` (round 1 of the review: it unlinked a lock older than 30 days while a warm held it, and the next warm locked a new inode).
- Decided (builder): a pre-push probes the lock (takes it and lets go) every 0.2 s while it waits, and does not hold it while its compare runs: a warm that starts then scans the same base a second time, which only costs time, and two pushes never wait on each other. A warm that starts in the instant of a probe reports `running-elsewhere`; the next trigger warms.
- Decided (builder): `hoglint`'s entry is now `hoglint.launch:entry`. It sends `hoglint hook ...` to `hoglint.hook`, which imports no engine code at its top; `--background` runs no git call and validates its arguments only, so git, which waits for its hooks, waits for one Python start. Every child is `python -P -m hoglint`, so a `hoglint` directory at the repo root never shadows the engine. The warm sets its own CPU priority to the lowest (`os.nice(19)`) before its child, which inherits it.
- Decided (builder, round 1 of the review): the child runs in a process group of its own (a new session), and the deadline, a TERM to the hook command and Ctrl-C signal that group: TERM, then KILL to what is left `KILL_AFTER` (5 s) later, also when the child exits first. `terminate()` reached only compare, so a pinned base engine or an installer it started outlived the deadline. The child no longer gets the terminal's Ctrl-C; the hook command forwards it as that TERM, which compare unwinds through D212's handler (it passes the TERM on to its base engine with 3 s of grace).
- Decided (builder): the outcome objects have their own `format` (1), documented in `hoglint help json`, with `warm_exit` (the child's exit status; negative: the signal), `base_engine` (the engine the summary is stored under) and `duration_seconds` for a warm, `waited_seconds`, `total_seconds` and compare's whole object for a pre-push. Round 1 of the review replaced the warm's `compare_exit`, `base_from_store` and `head_from_store` with `warm_exit` and `base_engine`; the format was never released, so it stays 1.
- Found: a compare of the merge base against itself stored the head's summary first, under the key the base scan then reads (same tree, engine, policy and framework), so the first warm cost one scan and no base checkout. `warm-base` checks out the merge base on a miss, as `base_scans` does; the checkout costs a few seconds of a background warm and makes the stored summary the one compare's own base scan writes.
- Measured on PostHog before round 1 of the review, when the lookup ran in the warm's own process and a miss ran `compare --base <mb> --head <mb>` (the lookup now runs in `warm-base`, which adds one Python start with the engine's imports; not measured again) (a detached worktree of origin/master 0a07de22, PostHog's own venv Python 3.14 with this branch on PYTHONPATH as a source checkout, a private cache, load 3 to 4): the stored lookup, `hook warm` in the foreground with the summary stored, 0.64 s wall median of 7 (0.45 s user; reading every section instead of the envelope made it 0.77 s); of it about 0.13 s imports, 0.27 s the base tree's listing and 0.19 s two config loads, which `CompareBase` makes. `--background` returns in 0.05 s (5 of 5). A cold warm takes 39.9 s wall (70 s CPU, 2.3 GB max RSS) with an empty cache, 14.8 to 17.5 s when the fact cache is warm and only the summary is missing.
- Measured on PostHog, the same setup, a branch tip one commit past origin/master that edits one module, the fact cache warm, both summaries cold at the start of each run, 2 pairs alternating: `hook pre-push` after a warm 14.9 and 14.9 s wall (18.4 s CPU, 1.75 GB max RSS; base `from_store` true, the head scanned); plain `compare --base origin/master --head <tip>` 67.6 and 40.8 s wall (102 and 40 s CPU, 3.25 GB). Both exit 1 there: origin/master's ledger was written under hoglint 0.3.3's policy hash, which this engine does not share.

## Computed paths whose head the link can read (Dec 9)

From pinning 0.3.7 in PostHog: compare blocked the pin on 45 exposed `dynamic-imports` unknowns in code master already had, and about 24 of them were values the link could know statically.

**D217 (builder, Dec 9, on the 0.3.7 pin). An f-string that starts with a module's or a class's name is read, not unknown.**
- What prompted it: D195 meant `patch(f"{MODULE}.x")` next to the module's own string not to become an unresolved edge, but the link read only a literal head. `patch(f"{formbricks.__name__}._is_host_safe")`, `MODULE = google_play_console.__name__` then `mock.patch(f"{MODULE}._today")`, `patch(f"{InsightCorrespondence.__module__}.ALERTS_PER_QUERY")` and `pytest.register_assert_rewrite(f"{__name__}.conformance_suite")` were 22 unknowns on PostHog master, each with its target named in the file.
- Decided: the extractor keeps an f-string first argument that starts with a field as pieces (`p`): each literal text, each plain field whose root a load at the call reads at module level, null for any other field. The link reads a field as `X.__name__` of a first-party module, `C.__module__` of a first-party class, `__name__` of the file itself, or a constant the file binds once to one of those. All pieces read: a `dotted-path` sink edge to the whole text, as D195's imported constant gives, and no unknown. Some read: that text is the head, judged as D195 judges a literal head (a module file: the leaf is a name in it; a package: still unknown).
- The edge keeps `literal = "head"`: the closure counts it (`runs`), the tach map does not, since tach reads no f-string (D197).
- Scoping is the extractor's, which sees parameters, local bindings, loops and `global`: a root a function around the call, the class body around it or a loop or comprehension binds is unread; a bare name must be bound once in the whole file (the counter `Sequences` already keeps). The link adds that the chain's root has at most one module-level binding, so a name bound in two branches (D196) is not read as one of them.
- Left unread, on purpose: a conversion or format spec (`{m.__name__!s}`), a function's or a class's `__name__` (a bare name, no path), a module's `__module__`, a third-party class's `__module__` (set by the library), a function's `__module__` (on PostHog only a loader's argument has one), and a loader's argument, which keeps the loader's own reading.
- From the PR #48 review (Dec 9): a value the link cannot be sure of stays unread. A field whose root any scope of the file declares `global` is unread (the extractor), and the link counts a function's `global` assignment as a module-level binding of the root and of a constant. Every module along the import chain must bind its step once, not only the reader: `from facade import Thing`, where `facade` binds `Thing` in two branches, leaves `Thing.__module__` unread. `X.__name__` is unread when the module binds `__name__` itself (at module level or through `global`), and `C.__module__` when the class body binds `__module__`, as for the file's own `__name__`.
- Kept: `hands_computed_path` still counts such a call, so the file's strings stay path places; a change there would move rows of files no unknown is in.
- Measured on PostHog private/master 2167751a with the next entry (`hoglint check --all --json`, 0.3.7 against the build of both): these shapes are 22 of the 24 `dynamic-imports` unknowns that go; none is new.

**D218 (builder, Dec 9, on the 0.3.7 pin). An imported container and a conditional of object reads are objects, not paths.**
- What prompted it: `patch.dict(auth_types._KIND_AUTH_TYPES)` with `_KIND_AUTH_TYPES: dict[str, KindSpec] = dict(KINDS)`, and `setattr(config.aws_auth if hasattr(config.aws_auth, field_name) else config, field_name, value)`, each an unknown though neither hands a path.
- Decided: an imported name bound once to a call of `dict`, `list`, `set`, `frozenset` or `tuple`, in a module that does not bind that name, is an object, like a display is (D195). The extractor keeps a conditional first argument's two branches (`b`), each a chain or null; the argument is read when each branch is a local value or an imported object, and stays unknown when a branch is anything else (a call, a literal, an imported constant).
- From the PR #48 review (Dec 9): the callee is the builtin only when the module binds no such name (through `global` either) and no star import of the module can bind it: each star source's names are read and none is the callee's. A source whose names cannot be read leaves the value unknown.
- Rejected: reading the annotation (`dict[str, KindSpec]`): Python does not enforce it. A copy (`BASE.copy()`) stays unknown: the method is the value's own.
- Measured on PostHog private/master 2167751a (`hoglint check --all --json`, 0.3.7 against this build): 24 `dynamic-imports` unknowns gone, none new, findings and problems unchanged; 118 to 94. Of the 45 exposed, 21 remain: 11 literal-head f-string patches with a loop or parameter tail, 1 `import_string(table[key])` and 9 computed subprocess argument vectors. Measured again after the PR #48 review (the same snapshot, 0.3.7, the head before the review and this build, Django 6.1.4 in each environment): the same 24 go, none comes back, and the review's fixes move no row against the head before them. Blocking findings and problems are unchanged; 25 advisory `public-surface` rows are new against 0.3.7, all in one test file whose `patch(f"{batch_consumer_module.__name__}.capture_exception")` D217 now reads as an edge to a name the module does not export.

## Lazy facade loads and relative loads by the file's own name (Dec 10)

From the proposed Isolated rule "no unresolved dynamic import in a product's own code" (`REACHED_DYNAMIC_IMPORTS`, D198): on PostHog private/master d2fdb77a it flags 14 places, and 10 of them name their modules in the file.

**D219 (builder, Dec 10, on the Isolated dynamic-import rule). A loader call in a module `__getattr__` that loads a value of a module-level dict is read, one edge per module.**
- What prompted it: 9 lazy facades (data_modeling, data_warehouse, endpoints, product_analytics, four in warehouse_sources) look a name up in `_LAZY` and call `importlib.import_module(_B + module)`, an f-string of it, the value itself, or a `startswith` pick between an absolute value and a prefixed one (`pipelines.py`). The link already reads the map into lazy edges (Nov 12), yet the call stayed an unresolved `dynamic-import` edge.
- Decided: the extractor keeps the argument's shape on the loader's `calls` row (a new last column, `{"l": {"m": map, "a": choices}}`): each choice of pieces it can be (a literal, a module-level name, the looked-up value, from one lookup written in the argument or in a local bound once to it), a choice guarded by `value.startswith(text)` when a conditional picks it. The link reads the dict's values and the constants and writes one resolved `dynamic-import` edge per text, `argument = "lookup"`, and no unknown or computed load. A lookup that finds nothing gives `None`, and no module loads by it, so the key does not matter. The pick is evaluated per value, so `pipelines.py`'s absolute branch only takes the values that start with `products.`. A relative text (`.create_form`, with `import_module(value, __name__)` in `ee/hogai/tools/__init__.py`) is anchored as D220 anchors a relative literal, and keeps the call unread under any other package.
- Kept unread, with the unresolved edge: a `.get` default, the key or another parameter in the path, a local bound twice (an `if`/`else` that builds the path another way), a pick on anything but the value, a map or prefix bound twice, through `global`, stored into from another file, reached from another file (an import of the map's name under any alias, a read through a module alias, a star import that may bind it, the module used as a value: `M["k"] = v` or `M.update(...)` there changes what the loader loads, and the file never shows it), written into or handed to anything but a read, a map value that is no string literal, a star import, code that may bind a module-level name with no assignment (`globals()`, `exec`), a call in a lambda, a comprehension or any other function, an f-string whose `None` spelling names a module of the snapshot (a relative one anchored at the package first, so `.{value}` with a `pkg/None.py` stays unread), a second lookup, even in the same map (two locals, or `_MAP[a]` next to `_MAP[b]`: their values are independent, and the reading would only pair a value with itself), and an argument past its budget (256 expressions walked, or 256 pieces over all choices), so aliases repeated in many fields cannot blow up.
- From the PR #50 review (Dec 10): a constant read through an import is checked in the module that binds it as strictly as one the file binds itself, since the loader reads what that module holds when the import runs. Each module along the import chain, the origin too, must bind its step at most once (any branch, augmented, a `global` write of any form in a function: an assignment, an unpacking, a loop, an import, `del`), bind it by no other module-level form (a loop, a `with`, a walrus), take no write from another file (`prefixes._B = "x"`), have no change through a module value that may replace its names, and no star import that may bind it. The same check (`binding_fixed`) guards D195's imported string constant, D218's imported container, D217's file constant and each module along D217's import chain.
- Rejected: requiring the `if module is None: raise` guard. It changes nothing a load can reach, only the error raised, and the endpoints facade raises from `except KeyError` instead.
- The calls row grows a trailing column only where the walk reads something, as `refs` rows carry `origin`; the Python packs that unpack calls rows take `*_`. The fact store layout moves to `HLFACTS6`.

**D220 (builder, Dec 10, on the Isolated dynamic-import rule). A relative literal with the file's own `__name__` as the package is read.**
- What prompted it: the experiments facade `__init__.py` calls `importlib.import_module(".api", __name__)`; the link did not read `package=`, so the relative literal was unresolved.
- Decided: the extractor marks a loader call whose second argument or `package=` keyword is `__name__` that no scope around the call binds and no scope declares `global` (`"n": true`). The link reads it in a package's `__init__` whose `__name__` is its path (D217's `name_is_path`: no binding, augmented write, `global` write or star import of it), and anchors the literal as Python's `resolve_name` does, at the package itself: the module `from . import api` names. One resolved `dynamic-import` edge, `argument = "literal"`.
- Kept unread: any other package argument (`__package__`, a literal, a name), a module that binds its own `__name__`, a package whose `__name__` another file writes (`pkg.__name__ = "x"`) or whose names a change through a module value may replace (`setattr(pkg, key, value)`), and a plain module, where Python anchors at the module itself, which is no package, so the load cannot succeed.
- Measured with D220 on PostHog private/master d2fdb77a (0.3.8 against this build, the externals `hoglint_run.py` declares, Django 6.1.4 in each environment). Without the rule: findings and problems are unchanged, 12 `dynamic-imports` unknowns go and none is new (the 10 named sites, `cdp` and `revenue_analytics` facades of the same shape, and `ee/hogai/tools/__init__.py:62`), and `watched --level isolated` gives the same verdicts, watched sets, closures and group graph. With `isolated-dynamic-imports` added to the preset and the level's `requires`: 0.3.8 flags 14 sites in passing products and the level passes 45 of 103 products; this build flags 5 and passes 50 (52 without the rule). The 5 left are values the file does not name: `autoresearch`'s model class from a recipe (`scoring.py:1635`) and `warehouse_sources`' source registry (`sources/__init__.py:45` and `:121`, `common/config.py:485`, `generated_configs/__init__.py:28`), the registry loader case D198 points at.

## Registry loaders that load one file by a caller's name (Dec 10)

**D221 (builder, Dec 10, on the Isolated dynamic-import rule). A declared registry loader that imports the name its caller passes loads one of its registries' files.**
- What prompted it: warehouse_sources' `_load_source(module_path)` and `get_config_for_source(source)` each import one module their caller names. Declared as a `[registries]` loader on 0.3.8, the loader's own import was left to the registry (`src.registry_loader`), but every call with a computed name became a `config:undeclared-registry` item, and a loader on two registries needed a literal registry name at each call. So the Isolated rule for unresolved dynamic imports (D198) could not pass warehouse_sources.
- Decided: the extractor keeps the shape of a watched call's one argument in a function's own body (`"r"` in the calls row's last column): each literal text, and a null for a value the function was handed, a parameter it binds nowhere else or a call whose positional arguments are all such parameters. The link reads a loader call in a function the config declares as a registry's loader: one resolved `dynamic-import` edge (`argument = "registry"`) to each file of the registries that name the function, the function's own module left out. A handed value alone is any file; a literal head, one handed piece and a literal rest must spell the glob's one wildcard segment, and no module of the snapshot with that head and that rest may lie outside the glob, so a piece with dots loads nothing else either. A call of such a loader then needs no registry name: a computed name is declared, a literal is declared when it names a registry or is one of the files. One loader may sit on several registries this way (`get_config_for_source` on the backend generated configs and the plugin `_config.py` files). The fact store layout moves to `HLFACTS7`.
- Why: the `[registries]` entry is the config's claim that the function loads a file of the registry, the way out D198 names for code that loads by pattern. What the reading can see of the path must agree with the glob; what it cannot see (the value the caller passes) is what the entry vouches for. The edges keep the files in the closure, so nothing deletes an edge and the closure stays a superset.
- Kept unread, with the unresolved edge: a head or rest that can leave the glob, two handed pieces, a module of the snapshot the shape spells outside the glob, a local (a path built in the function and handed on), a parameter the function binds again, a package argument or a keyword, a lambda, a comprehension or a nested def, an import in a function the declared loader calls, and a function no registry declares. A loader whose callers pass a registry's name (`load_product_modules("routes")`) builds the module's name from a loop variable the link cannot read, keeps its unresolved edge, and keeps the reading of Nov 24: a call needs a literal registry name.
- Considered and rejected: checking the callers' names against the glob. The callers build them at run time (a directory listing, a dict of the listing, an enum member), so the check would move the unknown back to them. A config key that marks a loader as one that takes a file's name: the loader's own body tells, and a loader that imports its parameter as it is cannot take a registry's name.
- The model repository's registry-call test loaded its argument as it is while its callers passed registry names; its loader now builds the name per product, as PostHog's does.
- The Django pack's `get_model` and settings-loader reads and the AppConfig read unpacked a calls row into exactly eight columns; a ninth (`r` on `apps.get_model(label)` in a function) failed them. They take `*_` now, as the other packs have since D219.
- Measured on PostHog PR #1497 (`private/fix/devex-warehouse-sources-registry-loaders` at 982671659e3, the externals of its root config, Django 6.1.4), base the branch before this change. With the PR's own config: zero delta (findings, unknowns, levels, verdicts, watched sets, closures and graph; only the engine id differs). Declaring `_load_source` on `warehouse_source_modules` and `get_config_for_source` on the backend generated configs and the plugin `_config.py` files, with `isolated-dynamic-imports` in the preset and the level's `requires`: Isolated passes 52 of 103 products (51 with the PR's config), warehouse_sources among them; the rule's sites `sources/__init__.py:121` and `generated_configs/__init__.py:28` go, with their two `dynamic-imports` unknowns, and nothing is new; findings are unchanged. The warehouse_sources closure gains six files that only `get_config_for_source` loads (`generated_configs/fileupload.py` and the `_config.py` of `aws_documentdb`, `neon`, `planetscale_mysql`, `planetscale_postgres` and `supabase`); its watched set grows by the files of the two new registries. The rule's product sites left are in `posthog_ai` and `signals`, which fail the level for other reasons too.

## Guidance for agents: one numbering, a check per principle (Dec 14)

**D222 (owner, Dec 14, on a comparison with PostMono's agent guidance). The fixed principles have one numbering, each says how it is checked, and a test holds principle 4.**
- What prompted it: PostMono's `AGENTS.md` is a short router whose rules each name their check, `[lint: <test>]` or `[review]`, and whose core-names rule is a test. Hoglint's guidance was richer (the topic pages, `traps.md`, the decision log) but had two numberings of its principles: `AGENTS.md` and its citations (this log, `06-fact-cache-and-summaries.md`, `tests/rules/test_attribution.py`) put "unknown is never clean" at 2 and "no framework names" at 4; `01-purpose-and-principles.md` put the test skip at 1 and shifted the rest, and had no seam rule. No principle said how it is checked, and principle 4 was checked only for pack imports, so about twenty comments, a Rust test fixture, the shipped `hook` help page and the `[locks]` removal message in core named PostHog, Django, Temporal, Celery or "facade".
- Decided:
  - `AGENTS.md`'s numbering is the one. `01-purpose-and-principles.md` keeps the test skip as the unnumbered root and numbers the rest as `AGENTS.md` does, the seam rule added as principle 7.
  - Each principle in `AGENTS.md` names its check: a test, the model repository, a `bin/prove` check, or `[review]`.
  - `tests/core/test_packs.py` holds principle 4: core (`hoglint/` outside `packs/`, `src/` outside `src/link/packs/`, in `.py`, `.rs`, `.md` and `.toml` files) names none of PostHog, Django, Celery, Temporal and "facade", comments and test data included, and the crate outside `src/link/packs/` uses no Rust pack by path. The binding crate is left out: it holds each Rust pack's entry by design. The names were worded neutrally; the `[locks]` message and the `hook` page now say "a repo" and "an export".
  - `AGENTS.md` opens with "Where to read", by question.
  - A working rule from PostMono: every addition names the caller that acts on its answer and the decision it replaces.
- Considered and rejected: a short router in place of the principles in `AGENTS.md`, as PostMono has. `AGENTS.md` is the one file an agent is sure to read, so the principles stay written out there, with the router in front of them.
- A blind review (an agent with only `AGENTS.md`, given five sample tasks) found the right principle for each, and left these refinements: principle 4's marker says the word list cannot see a framework's API names (`shared_task`, `get_model`), which stay `[review]`; principle 7 names its allowed form, a call per printed item such as owners at report time, against a call per graph row; "Where to read" routes where code lives and whether to add a flag or key.
- Delta: none in rows or tables. The `[locks]` removal message changes its wording after its first sentence; no stored message holds it. The Rust fixture renames (`Celery` to `Worker`, `django` to `webkit`, `temporal` to `workflow`) keep each name's length, so the stored columns stay.

**D223 (owner, Dec 14, on whether FCIS is followed where it counts). Principle 7 says the judging is a functional core in an imperative shell, and a test holds it.**
- What prompted it: the question whether functional core, imperative shell holds where it counts. A read of the code: the Rust link and rule judgment do no I/O but an opt-in trace file and stage timers; `compare.py`, `lines.py`, `watched.py`, `closure.py` and `selectors.py` do none. The rule engine read the clock (`today or datetime.date.today()`) to list exceptions past review, a list nothing but one test read, since the report decides expiry from the stored review dates (`ExceptionsRecord.expired`); and `ExceptionsFile.read` read a file inside `hoglint/rules/`. Nothing named the property or checked it.
- Decided:
  - Principle 7 says judging is a pure function of the snapshot, the config and the facts, and names the shell and the one known exception, the providers (D40's roots; the research's list of inputs that bypass the snapshot).
  - `tests/core/test_pure_core.py` fails when a judging module (`hoglint/rules/`, `compare.py`, `lines.py`, `watched.py`, `closure.py`, `selectors.py`) reads a file, runs a process, reads the environment or the clock, or prints, and when `src/link/` outside `trace.rs` uses `std::fs`, `std::env`, `std::process`, `std::net`, `std::io`, `SystemTime` or prints.
  - `Engine` and `apply_exceptions` take no date and `ExceptionReport` has no `expired`: expiry is the report's alone. `ExceptionsFile.read` moves to the shell as `cli.read_exceptions`.
- Considered and rejected: making `today` a required argument of `Engine`. Nothing in a run's result needs it, so passing it in would keep a dead input in the core.
- Delta: none in rows, tables or messages. One test that asserted the engine's own expired list now asserts the allow count; the expiry itself stays tested through the stored record (`tests/rules/test_attribution.py`).

**D224 (owner, Dec 15, 2026, hook costs). Reuse parsed policy data and project the hook file.**

- Even a stored summary hit paid for repeated parsing and building rows outside the staged scope.
- The shell caches syntax by content. A path alone cannot distinguish staged revisions. Cold reads remain the reference.
- The file written by `check --index --lines --json-out` carries the hook reader's fields when there is a line report. Narrowing `--json` would lose rows for other readers. Text, exit codes and full JSON stay the same.
- Repository-local hints only suggest paths to read from the current tree. Keep them outside content-keyed answers. Store proven equal input digests for successive commits and open immutable listings and report providers on demand. The cold switch disables hints, input caching, digest inheritance and HEAD ledger reuse together with answer caching.

## The project's environment, apart from Hoglint's own (Dec 11)

**D232 (the owner, Dec 11, on hook telemetry of Dec 9 to 11). Hoglint reads the project's environment, not its own interpreter's.**
- What prompted it: PostHog's commit hooks run Hoglint only when the worktree venv holds the exact version the branch's `uv.lock` pins, and since 0.3.7 the engine refuses another version itself (D192). From Dec 9 to 11, PostHog's hook telemetry showed commits and pushes going unchecked for this reason: the pin moved three times in three days, and agents do not run `uv sync` when the hook tells them to.
- Decided: when the worktree venv holds another version, the hooks run the pinned Hoglint from an environment of its own, so a stale venv stops mattering. PostHog fills that environment with `uv sync` of a `hoglint` dependency group, since `uvx` does not check `uv.lock`'s hashes. For that, the engine keeps "the Python that runs Hoglint" apart from "the environment it reads", as mypy (`python_executable`) and pyright (`venv`) do. The project's Python is `[discovery] python` (relative to the repo root, or absolute; one that does not exist is a config error), else the first of `$VIRTUAL_ENV` and `<repo>/.venv` that holds `bin/python`, else the running interpreter. Its site-packages, builtin names and `sys.path` describe the analyzed project: the third-party sources, the framework digest of the summary key, `config:missing-external` and its message, the link's builtins, the pack memo key, the distributions a provider imports, and the interpreter a pinned base engine is installed for and runs under. When it is the running interpreter, nothing extra runs; otherwise one subprocess asks it once per run.
- What `uv` sets (uv 0.13.10, Linux): `uvx` and `uv tool run` set no `VIRTUAL_ENV` of their own. They pass on the caller's value unchanged (none when the caller has none) and put the tool environment's `bin` first on `PATH`; they also set `UV`. `uv run --with` sets `VIRTUAL_ENV` to an ephemeral overlay under the uv cache (`builds-v0/.tmp*`) and `UV_RUN_RECURSION_DEPTH`; the overlay's `pyvenv.cfg` names the project venv as `extends-environment`, and its `_uv_ephemeral_overlay.pth` adds the tool and project site-packages. The lookup does not follow it: under `uv run --with` the run reads the overlay, finds no externals and exits 2, which fails loudly rather than wrongly.
- Kept with the running interpreter: the answer stores' and the Django migration summaries' keys (`sys.version`): they name the code that computed them. The pack memo key keeps it too, next to the project's builtins. A source checkout's base engine keeps the running interpreter, since its native module is built for it alone.
- Providers: a provider or coverage adapter that declares `distributions` (PostHog's `owners-yaml` imports `owners_yaml`) gets the project's `sys.path` entries appended after this process's own, so Hoglint's dependencies keep precedence over the project's copies, and an editable install through a `.pth` line is found. Only when both Pythons are the same minor version; otherwise the provider fails, as one whose distribution is missing does. The framework digest finds an editable install's sources through the project's `sys.path` too.
- `LockPin.refuse_another` is unchanged; `LockPin.running` now reads the distribution next to the running package, so the project venv's own, possibly stale, Hoglint is never read as the running one. `hook warm` and `hook pre-push` start the same interpreter and Hoglint with the same environment and repo, so the child finds the same project's Python.
- Considered and rejected: a hook that runs `uv sync` (it changes the developer's environment unasked, is slow, and can fail halfway); running whatever Hoglint version is installed (a stale or newer engine would judge a tree it was not made for, which D192 refuses); a Hoglint version field in `hoglint.toml` (`uv.lock` already pins it and `[engine] lock` points there, so two pins could disagree).
- Measured on PostHog private/master 9b8910e7593 (Django 6.1.4, Python 3.14.10), a build of this change as 0.3.11.dev0, with the worktree's `uv.lock` pinning it. Ten parity tables (`python -m hoglint.native.parity dump`), compared as row multisets by a script of its own: installed in the PostHog venv, and through `uvx --from <wheel>` (no Django in the tool environment) with the project found as `<repo>/.venv`, are equal on every table (1,848,181 edges, 17,569 findings, 93 unknowns, 32,440 modules), 92 s and 99 s wall. The same `uvx` run with no project environment to find reports all 8 `[discovery] external` packages missing, 8 producers failed, and `check` exits 2. `check --index --lines` and `compare --base d3c3c089c1b` (which pins 0.3.10, installed from PyPI for the project's Python) print byte-identical JSON and text both ways; both compares ran the full 0.3.10 base scan and exit 0.
- From the review (Dec 11): the first form added the project's builtin names to the framework part of the summary key. A base engine pinned to an older version stores its base summary under the part it computes itself, and the head looks it up under its own (`Commands.base_key`), so on PostHog `hook warm` with a 0.3.10 base exited 3 ("the base scan ran, but the store holds no summary") inside the venv and under `uvx` alike, and every push across a pin change would scan the base in full. main's build (as 0.3.11.dev0, inside the PostHog venv, a fresh cache) warmed in 44 s, found it stored on the next warm, and its `hook pre-push` read the stored base. The framework part keeps the formula of every published engine, held by a test with a value 0.3.10 computes; the builtin names key only the pack memo. With that, this change warms (43 s), finds it stored (2 s) and pre-push reads the stored base, under the same key as main, both inside the venv and through `uvx`.
- From the simplify review (the owner, Dec 11): the lookup drops `$UV_PROJECT_ENVIRONMENT` and the uv overlay's `extends-environment`. The hooks set `VIRTUAL_ENV` themselves, `uv run --with` fails loudly (missing externals, exit 2) rather than wrongly, and flox sets `VIRTUAL_ENV` wherever it sets `UV_PROJECT_ENVIRONMENT`. An engine hands the project's Python to the processes it starts in `HOGLINT_PROJECT_PYTHON`, which the lookup reads first: a base engine runs on a base checkout, a temp tree with no `.venv`, where a relative `[discovery] python` named a missing file and the base engine failed with a config error. `[discovery] python` is read from the config the command loads, when the lookup first runs, and checked in one place (a non-empty string naming an existing file). The project's Python is asked for the locations of all editable externals in one question.
- From the code review and the attack (the owner, Dec 11): a base engine ran under the project's Python but was installed `--no-deps`, so a project venv without Hoglint's dependencies (meteorjson, orjson) or below the engine's `requires-python` made every compare across a pin change exit 3; the tests hid it with a `.pth` that lent the test venv Hoglint's own site-packages. The default install now brings the dependencies into `engines/<version>-py<X.Y>` (an older `--no-deps` install sat in `engines/<version>`, never reused), and the project's Python runs it with the install as a site directory, since meteorjson provides `orjson` through a `.pth` file that `PYTHONPATH` alone never runs (checked with the 0.3.10 wheel on a 3.14 venv without the dependencies: `No module named 'orjson'` with `-m hoglint`, `hoglint 0.3.10` with the site directory). An install the project's Python cannot host fails with both versions named. With one cache, a run under a 3.12 venv stored a summary that a 3.14 run reused (exit 0) where a full run blocks on a name that is a builtin only from 3.13 (exit 1): a stored summary now records a digest of the project's builtin names, and another is a miss, while the key's framework part keeps the older engines' formula. A `.venv/bin/python` committed with `git add -f` ran on `hoglint check` with no config; a `.venv` that git tracks is now never run (a `pyvenv.cfg` and a `.pth` can be committed too, so checking where the interpreter's link leads is not enough); Codex on #54 found that git lists a tracked `.venv` link as `.venv` itself, which a check of paths under it missed, so the entry itself counts too, and so does an untracked `.venv` link into the repo's own tree, while a link to an environment outside the repo stays the developer's choice, and `[discovery] python` stays an explicit opt-in, trusted as `[engine] install` and plugin modules are. The project's Python writes its answer to a temp file, not stdout (a banner made the hook skip the commit with exit 3), within 10 s, not 60. A relative `VIRTUAL_ENV` is made absolute; a set one, or a `.venv` with `pyvenv.cfg`, whose interpreter is missing or a dangling link is an EngineError, not a silent fall-through. A provider's declared distribution is imported from the project's path even when Hoglint's environment holds it too, so the copy that runs is the one the framework digest hashes. From PostHog Review on #54: a `.venv` submodule counts as tracked (the listing keeps the index's gitlinks); `warm-base`, `scan` and `summary key`/`export`, which load only a commit's config, read the head config's `[discovery] python` first, so their key is the one `check` stores under; a declared provider distribution is loaded from where the project's own import system finds it, so an editable install through a PEP 660 meta-path finder imports; and an engine install lists its distributions in a file written last, so one that lost a dependency together with its dist-info is not reused; in a third round, a `VIRTUAL_ENV` that names the repo's `.venv` gets the same refusal, as an EngineError, and a list that is no UTF-8 text makes the install not whole.

## The commit check's thread count (Dec 12)

**D250 (architect, Dec 12). D6, fourth version: a staged run links on four threads.**
- What prompted it: the third version kept the staged run on one thread because four threads gained nothing in paired runs on a 5 s check (Nov 10). A full commit check on PostHog now takes about 20 s, and the parts that run on threads, the rules' shared preparation and the link's producers, grew with it.
- Measured on a Linux devbox: the hook's command (`check --index --lines`) as a full check of PostHog, 0.3.10 built from its tag, 6 ordinary commits, the lanes paired in the same minutes in rotating order, one check at a time at `nice -n 19`, load 1.1 to 1.6. One thread 20.44 s wall p50 (20.22 to 20.58), CPU 20.49 s; four threads 16.03 s (15.92 to 16.62), CPU 20.50 s. Paired per commit -4.32 s (-4.59 to -3.88). Max RSS 1.74 and 1.75 GB p50, 1.77 GB at most in either lane.
- Decided: `STAGED_THREADS` is 4. `HOGLINT_THREADS` still overrides, and a run that is not staged still takes every core. Output is the same at any thread count (the determinism gate runs threads 1, 2, 4 and 8).
- Why not every core: the staged run shares the machine with the other hooks and with other commits. Four is the count measured; more is not.
- D6's first reason, many commits at once on few cores, measured (Dec 12): three full checks of 0.3.10 started together on three of those commits, all pinned with `taskset` to the same 6 cores, the lanes paired, 3 rounds each. One thread: 21.73 s per check p50 (21.67 to 23.39), the last of the three done at 23.12 s. Four threads (12 threads on 6 cores): 19.82 s (18.14 to 20.01), the last done at 19.84 s. CPU per check 20.80 and 20.96 s, summed peak RSS 5.29 and 5.32 GB. So four threads stay faster when they oversubscribe the cores, at the same CPU and memory. One check alone on the same 6 cores took 23.18 s on one thread and 18.70 s on four; pinned runs are slower than the unpinned ones above, and why the pinned single check at one thread is slower than each of three at once is not known.

**D251 (driver, Dec 15, 2026). Verify files installed for a base engine against its commit's lock.**

- D232 installs dependencies alongside the base engine. A version pin alone permits files the locked project never selected.
- The implicit default supplies exact pins and SHA-256 archive hashes for the engine and its runtime dependency graph to uv. Constraints let uv choose packages for the project's Python. A partial set or hash mismatch fails the base run with exit 3. A lock with no hashes for this graph keeps the old behavior.
- The cache key includes the digest of those constraints. A previous unchecked install or a changed dependency cannot satisfy it.
- Rejected adding a configuration key or rewriting project commands. Explicit installers keep control of verification, even when their text matches the default.
- Review follow-up. Hash-checked installs disable source builds because a source archive can request an unchecked build backend. Keep wheel-only installs separate from any earlier install that allowed builds. Reject ambiguous pins and malformed extra lists before invoking uv.
- Project constraints and release cutoffs can reject a locked wheel. The default verified install uses `uv pip install --no-config --require-hashes --no-build --constraints -` and removes `UV_CONFIG_FILE`, `UV_EXCLUDE_NEWER`, `UV_EXCLUDE_NEWER_PACKAGE` and `UV_OVERRIDE`. Other environment settings, including TLS and credentials, still apply.
- Use the engine graph's first registry as `--default-index` unless PyPI is the only registry. Send each additional registry via `--index` with `--index-strategy=unsafe-best-match` because one index can list a package without its locked version. The pin and wheel hash determine which files are acceptable across indexes.

## The background warm stores the head too (Dec 21)

**D252 (owner, Dec 21, on P2). `hoglint hook warm` also stores HEAD's summary, so a push reads both sides from the store.**
- What prompted it: the quick pre-commit hook does not store the whole-repository summary of the commit that the full hook stores today, so every push would run its head (about 20 to 23 s on PostHog). The owner, Dec 21: "I want P2 at this point", after "measure then decide".
- Measured (the P2 study, `MODEL.md` "P2 measured", Dec 21; not published): on a box, the Dec 15 replay day (57 commits, 20 pushes, every process at nice 19), push wall mean 13.93 s without the job, 4.03 s with one head job (4.04 s with three); the head read from the store on 20 of 20 pushes (2 of 20 without); the same exits; quick checks beside one job unchanged (ratio 1.00), beside three +0.11 s on the mean and +0.46 s at p90. A model of the time from commit to push and of background scan times priced the push's wait: waiting for the rest of any running job is slower on the mean than scanning at once when more than a scan of its own is left.
- Decided (owner): after the merge base, the same warm stores the summary of HEAD. It widens D216's scope, which stored the merge base only, and departs from D35 and D39 (Nov 10: no background job; a missing baseline is a second run). The owner approved the background base warm on Dec 9 (D216); this is the same mechanism for the head. No flag: the default is safe, and the owner's rule is no flags for rollout.
- Decided (the P2 design): the child is `hoglint warm-head --head <sha> --out <file>` (`Commands.warm_head`). It computes the key `compare --head <sha>` looks up for its head (the commit's tree under the policy the commit holds and this engine, `envelope_at`), refuses another pin as compare does, and checks the store as `warm-base` does: the envelope section and the incompletes, with the ledger compare reads (`RunMemo.read`) and the empty rename scope. On a miss it runs the head through `compare_head`, which stores it, and checks the store again: `warmed` only when the summary is stored then, else `could-not-run`. A stored head and a run decide alike (D176), so no verdict can move. A branch that renames Python modules runs its head at push, as it scans its base.
- Decided (the P2 design, as D216 in every respect): base first, then head. One `flock` per head and engine, `<cache>/warm/head-<sha>-<engine>.lock`, opened with O_NOFOLLOW and O_CLOEXEC; a second warm of the same head is `running-elsewhere`. At most two head scans per machine, through two slot locks (`head-slot-0.lock`, `head-slot-1.lock`); a warm with no free slot tries every 0.2 s until its deadline (`timeout`). Before the lock, and again once a slot is held, the warm checks that HEAD still names its head; a newer commit makes it `superseded`, with nothing scanned, since that commit's warm stores it. A scan already running finishes. The child runs at the lowest priority (`os.nice(19)`, set once before both children), in a process group of its own, with TERM and then KILL at the deadline. A warm exits 3 when either part is `timeout` or `could-not-run`, else 0.
- Decided (driver, Dec 21, correcting point 7 of the design at the builder's question): the push's wait. The first wording estimated "a scan of its own" from the same record as the warm's rest, which makes the test `D - elapsed < D` true for any elapsed time: wait always, the slower policy above. Built: two records per machine under `<cache>/warm/`, so a push in one worktree uses what another measured. `warm-head-scan-seconds` (D) is the wall time of the last `warm-head` child that ran the head; `push-head-scan-seconds` (S) the wall time of the last pre-push compare that ran the head. The warm writes the wall time its child starts into the head lock file it holds, and empties it while it waits for a slot, so such a warm has run 0 s. A pre-push waits while the head's lock is held and D less the time the warm's scan has run is shorter than S, within what `--wait` leaves after the merge base's wait; without D or S it runs compare at once. Both records are written in one rename and read as untrusted: missing, no number, below 0 or above the default warm deadline (300 s) is no record.
- Mine: each part has its own deadline, and the head's covers its wait for a slot, over one deadline for the whole warm, because a slow merge base would leave the head, which the push needs as much, no time. A warm takes at most twice `--deadline`, plus the kills.
- Mine: the head is warmed whatever became of the merge base (`no-merge-base`, `running-elsewhere`, `timeout`), since the head's summary does not depend on it. A warm with no HEAD commit warms nothing and asks no engine id, as before.
- Mine: the head lock is named apart from a merge base's: right after a checkout of the upstream, one commit is both.
- Mine: S is recorded only when compare ran the head and read the base from the store (`head.from_store` false, `base.from_store` true), since a compare that also scanned the base would record far more than a head scan. D is measured by the warm around its child, from the instant it writes into the lock, so D and the time a running scan has taken share one clock.
- Mine: the pre-push reads the lock and the records, not the store: a warm holds the head's lock only while it looks the head up or scans it, and a lookup that finds the head stored ends within about a second.
- Mine (review round 1, Codex and PostHog Review): the warm looks the head up in a child of its own, `warm-head --lookup-only`, before it takes a scan slot, and takes a slot only on a miss. With the lookup inside the slot, a head the full pre-commit hook had stored waited behind two other warms' scans and held its head lock, which a pre-push reads as a running scan. The miss costs one more Python start in the background.
- Mine: a config with a level a group claims makes `warm-head` exit 3 without a scan: compare always runs such a head (D176), so a stored one would serve no push.
- Decided: the hook outcome objects move to format 2. The warm gains `head`, `head_outcome`, `head_reason`, `head_seconds` and `base_seconds` (the merge base's part, which `duration_seconds` alone measured before), and its `exit_code` and `duration_seconds` now cover the head; the pre-push gains `head_waited_seconds`. PostHog's hook telemetry forwards the warm fields it reads today; a PostHog follow-up adds the head fields.
- Proven (`tests/rules/test_compare_reuse.py`): a `warm-head` after a commit, with an unstaged edit in the working tree, makes the next `compare --head` run nothing and print the same text, JSON and exit as the same compare in an empty store, apart from the provenance lines. `tests/rules/test_hook_commands.py`: a push after a warm reads both summaries from the store; a commit during the warm's merge base makes the head `superseded`, with no head child and no stored head; a second warm of the same head is `running-elsewhere`; with two slots held a third warm waits until its deadline and starts no scan; the push waits or scans by the rule, including a wait that only the warm's elapsed time allows, and each side records the scan it ran; a record that is no time a scan can take is no record.
- Limits: the head lock files stay, one per warmed commit and engine, because removing one a warm may hold races (D216), and the cache's prune does not walk `warm/`. A warm killed with SIGKILL frees its head lock and its slot while its child runs on (O_CLOEXEC, as D216), so that orphan is outside the cap. Under the full pre-commit hook the head is stored already, so the head's warm ends at its lookup (about 0.6 s, D216's stored lookup) in the background.
