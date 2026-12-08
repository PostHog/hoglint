# 2. Policy, exceptions and the ledger

> Design record by topic, compiled Nov 11, 2026, from the decision log and the research.
> Current as of Dec 7, 2026. D177 (`compare`'s head check asks the ledger to record what growth admits) is the latest change.

## As it stands

- A repo keeps three files: `hoglint.toml` (config), `hoglint.exceptions.toml` (reviewed allowances) and `hoglint.ledger` (generated debt).
- Facts belong in the root config only, and a policy key has one home among the repo's files; the config check enforces both.
- Code-owner review gates every hand-written policy file; the ledger is generated, and its checks guard it.
- The ledger holds one line per rule and identity, with a count; a scan that differs from it, a stale line included, fails.
- Growth counts per growth key against the merge base; with the source package in the key, one product's fix pays for no other's.
- Code growth fails unless a move, a target renamed or split on the target side, an exception, a new export or the change's own policy change admits it, listed for review.
- A line growth admits still needs its ledger line: `check` and `compare`'s head check both call it `ledger-moved`, fixed by `check --write-ledger`, never a new finding.
- A move never admits a package cycle that the base did not report.
- A rule with `removals` and no ledger keeps removal records: a comeback of a removed coupling blocks, and a clean package stays clean.
- Removal records and clean packages judge base code and head code under the head's engine and policy.
- An exception names rule, match, reason, owners, scope and review date; one that matches nothing fails, and a passed date only shows.

## Decided

**Three files, split by the direction of a change** (owner, Nov 5).
- `hoglint.toml`: architecture and policy, hand-written, at the repo root.
- `hoglint.exceptions.toml`: reviewed allowances.
  An addition is always bad and a removal always good, so code-owner review can tell the direction.
- `hoglint.ledger`: generated debt.
  Growth from code fails.

**Facts in the root config, policy in a preset; one home per policy key** (owner, Dec 2; D144).
- The root `hoglint.toml` says what the repo is: `[discovery]`, a pack's section (`[django]` with its hooks, `[posthog]`), `[registries]`, `[providers]`, `[ledger]`, `[engine]` and `[outputs]`.
  A fact section in a preset or a pack's file is a config error that names the section and the file and says to move it to the root config.
- A preset says what is enforced: `[vocabulary]`, `[fields]`, `[kinds]`, `[shapes]`, `[exports]`, `[[assign]]`, `[zones]`, `[identities]`, `[conditions]`, `[roles]`, `[rules]` and `[levels]`.
  Policy may also sit in the root config, so a one-file config works.
- A policy key has one home in the repo's own files: the same rule, field, zone, level, condition or role key in the root config and a repo preset (or in two presets) is an error, `replace = true` and list patches included.
  A whole-table `replace = true` (`[roles]`, `[conditions]`) that would erase a key a repo file set before it is the same error; a named entry called `replace` (`[rules.replace]`) is a key like any other.
  Over a file a pack ships, `replace = true` and list patches stay allowed.
  `[[assign]]` (no names, applied in order) and `[vocabulary]` (unions) merge by design and are exempt.
- The schema holds the tag of each section in one table (`SECTION_PLACES` in `hoglint/config/schema.py`); a pack's section is a fact by being a pack's section.
- A base commit's config is read as it was, with no placement check.

**All hand-written policy goes through code-owner review.**
The generated ledger stays open, guarded by the growth check (agreed by exclusion, confirmed by the owner on Nov 9).
This replaced the Nov 5 idea that `hoglint.toml` edits are neutral.
An adversarial review showed that relabels in `hoglint.toml` can launder policy (review blocker 3).

**The ledger: one line per (rule, identity), generated, no prose** (architect defaults, Nov 4; none overridden).
- Two checks, kept apart:
  - **Equality.**
    The scan and the ledger match line by line, with counts.
    A stale line fails, so a fixed finding must leave the ledger.
  - **Growth.**
    Per growth key, against the merge base.
    Growth from code fails.
- **Identity:** module-level, with a count; the scope stays on the finding.
- Every ledgered rule declares its identity and its growth key, and the guide prints them (review blocker 4, agreed Nov 9).
- A growth key must be a subset of the identity (found while porting, Nov 9).
- **Attribution** replaces a gate by directory.
  The base scanner and policy run on head code.
  Growth there came from code and fails.
  Growth that appears only with the new scanner or policy came from the rule change (D9).
- **Move admission.**
  A move is admitted only when the same couplings existed before, with the same counts.
  New uses bundled into a move fail (review item 9; agreed Nov 9; shape-aware since phase 3).
- **Location-free growth keys** make a consumer move free without a relocation list (round 4, Nov 6).
- **Growth the change's own policy change allows** (D153, under the owner's D133).
  Code growth passes, listed under "code growth the change's own policy change allows (needs a person's review)", when the change's policy differs from the base's and the head scan (head code, head policy) holds no more debt on the growth key than the base did.
  Only when the engine and the environment are the same in both scans of the head code; a pin bump keeps such growth failing.
  The required code-owner review of the policy files is the gate.

**Exceptions** (owner, Nov 9): required fields and match keys; a stale exception (one that matches nothing) fails; the owners of the target package approve a boundary allowance; the tool's owners approve a relaxation; a passed `review_by` date shows without blocking unrelated PRs; a test-only scope exists.

**Owners.**
Findings and debt are attributed to owners through a pluggable provider.
Reason (owner, Nov 4): a linter can show who owns how much trouble and what is grandfathered.
Owners are computed at render time; no rule reads them (D12).
A provider, and a coverage adapter, reads only inside the scanned tree: a path option (`file` of `codeowners`, `provenance` and `yaml-key`, `files` of `owners-yaml`) or a declared input that is absolute or leaves the repo after normalizing is a config error naming the key, and so is a value of the wrong type: `file` takes a string, `files` a list of strings (Dec 8 review, wave 2; D207).

**No noise in the ledger** (owner, Nov 11, D66).
The ledger must not grandfather noise.
The architect's reading: this is met at the rules, before the first ledger write, not by weakening the ledger.
See `10-findings-triage-method.md`.

**Growth is judged per product** (owner, D67, Nov 11; built in 1215eb6, Nov 11).
A growth key may name a label of the line's source module that the identity does not hold, such as `src.package` beside `src.module` (`hoglint/ledger/growth.py`).
Most growth keys of the PostHog preset, and of the model repository's copy, hold the source package.
Both leave it out of five rules: `reverse-accessor` (`dst.symbol`), `request-path` (`dst.module`), `wiring-watched` (`subject`), `migration-database` (`edge.child`, `edge.parent`) and `temporal-placement` (`temporal_subtree`).
Three key on the source module instead, which is finer: `facade-bypass`, `contracts-no-django` and `leaves-stay-leaves`; `product-code-at-home` keys on `package`.
A coupling removed in one product no longer pays for a new one in another.
Moves inside a product stay free.
A move across products goes through move admission.
- Why: before D67, growth was `after <= before` per growth key, and most keys had no source package (`model-crossings`: `dst.symbol, edge.label`; `public-surface`: `dst.symbol, edge.kind`; `facade-signature`: `dst.symbol`).
  A second opinion from another model found this; the architect confirmed it in `hoglint/ledger/growth.py`.
  "No new coupling" and "no increase in a count of couplings" are different guarantees.
- The earlier form summed crossings growth over all consumers, so that moving or splitting a consumer module carried its lines.

**The count-based ledger is withdrawn; a rule gets an `off` state; the hook's messages never suggest regenerating the ledger** (architect, Nov 11).

**The locks are rules and a ledger feature; `[locks]` is gone** (owner, Dec 2; D132).
The owner's words: "A and D become blocking rules with the ledger; B and C a small ledger feature (removed: records)".
One mechanism: rules, exceptions, the ledger and growth. No switch, level or per-product setting; nobody waits on another team; blocking from the day it ships.
- Lock A is the PostHog preset's rule `facade-bypass` and lock D is `core-internals`, both blocking with a ledger (see `04-rules.md`).
  Their existing debt goes into the ledger; a new coupling is code growth.
- Locks B and C are a property of a rule with no ledger: `removals = true` (with `ledger = false`).
  PostHog's `public-surface` is such a rule: its rows never block, and the ledger keeps what it has won.
- A config that still has `[locks]` fails with a message that names what took its place.
  A base commit's config is history: `compare`, the removal check and `summary` read it with the section left out, so the upgrade itself passes (D142).

**Removal records** (lock C; architect, Dec 2; D136).
- A coupling of a rule with `removals` that the base had and the head does not leaves a record `removed:<rule><TAB><package><TAB><origin><TAB>1`: the source package and the object the code resolved to, never the spelling.
  An alias, a re-export inside the target, another edge kind or an import of the object's module is the same coupling (Dec 1 attack BC3).
- A head row whose origin is the recorded object, or a module or package above it, uses the record.
  The same rule decides that a base coupling went away: `from x.tools import helper` rewritten to `from x import tools` owes no record (D142).
  A comeback is a head row that uses a base record no base row uses; it blocks.
- A record the head ledger adds while a head row still uses it blocks: two changes that each pass alone, merged (BC6).
  An old record a landed row uses blocks nothing again (D129).
- Records follow verified renames: the origin through git's module renames, the package through whole-package renames.
  A record whose object is gone stays.
- Retention is judged against the base ledger, read at the path the base's own config names (BC2), never against the head ledger.
  This reads stored history; it judges no code under the base policy.
- A coupling that leaves the rule because an export now offers its object did not go away: it is a row of a rule with `offered = true`, and leaves no record.
- An exception of a rule with `removals` matches every identity column: it lets one coupling come back and no later one (D138).
- `check --write-ledger` writes the records `compare` expects and keeps every record the file holds; `ledger shrink` keeps every record; `--base <ref>` repairs a branch whose commit skipped one.
- The written limit: canonical resolution is no permanent object identity.
  An object deleted and later created again under the same name is the same coupling to the ledger; one that comes back under another name is a new one.

**Clean packages** (lock B; architect, Dec 2; D137).
- Per rule with `removals`: a source package with no row at the base has none at the head.
  Computed from the base scan and the head scan; nothing is stored.
- A row an exception allows at the base counts, and so does a row whose end the rule could not tell: neither is zero.
  At the head an allowed row is a reviewed exception and passes.
- A package new at the head starts at zero; only a verified whole-package rename keeps the old package's count.
  Moves are never admitted: a file with rows moved into a clean package blocks.
- Where it adds protection: only where the rule's own findings do not block. A ledgered blocking rule already fails any new row of a clean package as code growth.

**Both sides under the head's engine and policy** (architect, Dec 2, under the owner's D133).
Removal records and clean packages compare base code and head code under the head's engine and policy: `compare`'s base-code scan under the head policy, or the base scan when the base ran this engine and policy; `check` judges HEAD, or the merge base with `--base`, against the run.
No base-policy judging is built for them (owner, Dec 2).

**Export admission** (architect, Dec 2; D134).
An export added to a facade makes the old imports of the same object `facade-bypass` findings, though no importing file changed.
Growth of a rule with `offered = true` passes, listed for review, when no witness of a grown line sits in a file the change touches.
A new caller sits in a touched file, so it fails.
`check --write-ledger` records the admitted lines without `--record-growth`.

**An admitted line is a moved ledger line in both parts of `compare`** (the driver's brief, Dec 7; D177).
- What prompted it: in the timing job, a `facade-bypass` row in a file the change did not touch was "old couplings an export this change adds makes findings" (passes, for review) in `compare`'s sections, and a new finding that blocks in `compare`'s own head check. The pre-commit hook called it `ledger-moved`.
- The record: D134 admits that growth and has `check --write-ledger` record the lines without `--record-growth`; `check` judges its moves "as compare judges growth" and reports each such line as `ledger-moved`, whose status is `moved`, not `new`, because it asks for `--write-ledger`, not for a fix (D156).
- Decided: `compare` hands its head check the lines its growth check admits (every head line above the base whose growth key is not code growth), so the head check reports them as `check` does: a `ledger-moved` problem with the safe fix. The head check still fails until the ledger records them (the ledger then differs from the scan), so the exit code does not change; only the words and the JSON status of those rows do. Admitted moves had the same split and get the same fix.

**The ledger names no policy; a conflicted ledger is written again** (builder, Dec 8, on the Dec 8 review, finding 5b; D203).
- What prompted it: the ledger's second line was `# schema=1 policy=<hash>`. Two branches that each change the policy conflict on that line, and the right hash is a third value. A `git merge-file` simulation over PostHog's ledger history found 36 of about 100 ledger commits conflicting at a branch age of 24 h, 23 without the header line.
- Decided: the header is `# schema=<n>`. `check` asks whether the policy changed from HEAD's config (`Commands.head_ledger`), not from the ledger. A `policy=` token an older version wrote is read and ignored.
- Why no guarantee is lost: the hash had two readers. Equality failed a ledger whose hash differed from the config's, which forced a rewrite after every policy change; line equality already proves the ledger is the scan under the current policy. `head_ledger` skipped move judgment against HEAD after a policy change; HEAD's config gives the same answer whenever HEAD's ledger was written under HEAD's policy, which HEAD's own check enforces, and a stale HEAD ledger makes the judgment stricter, not looser. `compare` judges growth from scans and never read the hash.
- A ledger with git's conflict markers is one problem, `ledger-conflict`, whose way out is one line: take master's ledger, then run `hoglint check --write-ledger`. Equality judges nothing else of it.
- `check --write-ledger` on a conflicted file starts from HEAD's ledger, never from the conflicted text: it writes the scan, keeps the level lines and removal records HEAD's ledger holds and the records the change owes, and refuses debt HEAD's ledger does not hold. Neither side of a conflict is a state anyone reviewed, and a hunk can be edited.

**A target renamed or split on the target side is a retarget, admitted for review** (builder, Dec 8, on the Dec 8 review, finding 5a; D202).
- What prompted it: move admission maps whole-file git renames only. With `dst.symbol` in a growth key (about 20 PostHog rules), renaming `charge` to `charge_card` and fixing its importers failed `compare` for every importer, and `check --write-ledger` asked for a person.
- Decided: a grown line of a rule whose identity holds `dst.symbol` and `src.module` is a retarget when all of these hold:
  - its target is a core symbol (def, async def, class) of the head code, and the base code has no core symbol of that name (after git's module renames);
  - the same source module lost lines of the same rule, with the same other identity columns (edge kind, shape label and so on), on core symbols of the base code that the head code no longer has;
  - the old and the new target sit in one package directory, after git's module renames: a package initializer's own module (a def in `billing/__init__.py` lives in `billing`), else the module's parent;
  - the lines the source module gained on new targets, per rule, other columns and directory, are no more than the lines it lost there; a group passes whole or not at all. The gain counts every new-target line, also one an exception, a move or another allowance already passes.
- A rename, a rename that keeps the old name as an alias (`charge = charge_card` is no core symbol), a split whose importers use one half, a split whose importer used the old symbol at least as often as it uses the halves, a symbol moved to a sibling module, and a symbol moved out of its package initializer into a module of that package all pass, listed under `admitted_retargets`. `check --write-ledger` records them without `--record-growth`, as it does moves.
- Still code growth: a target that existed in the base code; a new target in another package directory; a gone target of another source module paying for this one's import (an unrelated deletion in the same change); more uses than before; an old target that is still there; a constant or other name that is no core symbol, on either side; any line of a rule whose identity has no `src.module`; another edge kind or shape; a target in a top-level plain module; defs of two package initializers under one parent (`billing/__init__.py` and `payments/__init__.py`); a rename together with a move to another directory.
- The core symbols come from this engine's core graph of the base tree and the head tree (`build_core`), built only when a grown line's source module lost a line beside it, so a plain new import costs no extra graph.
- Written limit: a package directory is the parent module, not a `package` label; a config that assigns two packages inside one directory lets a retarget cross between them, listed for review.

**Move admission stays as it is; a product file moved into core is an admitted move** (architect, Dec 2; D135).
0.3.0's lock D admitted a move only when the base row was core.
Ordinary move admission counts every edge a rule's kinds and contexts read, reported or not, so a product file moved into core is admitted for `core-internals` and listed under "admitted moves (review)".
Counting only a rule's rows would restore lock D's answer, and would also stop admitting a file moved into another product, which D67 and the existing tests admit: a change to move admission for every rule, left to the owner.

**A move never admits a package cycle that the base did not report** (owner, Dec 2; D151).
The owner's words: "ok I decide for (c)": `no-new-package-cycles` never admits a cycle between two packages that had no reported edge at the base.
- A rule with the `cycle` primitive counts as its couplings only the edges between two groups that one of its rows names as a pair. The rule's primitive decides this, not its name.
  A new cycle row is an admitted move only when its witnesses, mapped back through the renames, were such edges at the base; otherwise `compare` lists it under "code growth (fails)".
- A product renamed whole keeps its reported cycle, listed under "admitted moves (review)".
  A module that carries edges of a reported cycle into another package is admitted the same way (the architect's reading of "the same pair after the rename mapping").
- Every other rule keeps D135: its couplings are every edge its kinds and contexts read, reported or not.
- `compare` reads couplings from the base engine's scans, so against a base that pins an engine this applies once the pin holds it.
- Each witness of a row carries its own edge's couplings, made as the count makes them, so a lookup always hits a counted key; a witness coupling the scan did not count makes `compare` exit 2, never an admitted move (bug fix, Dec 2: reach and cycle witnesses took the row's `edge.*` values, so a witness of another kind matched nothing and passed as 0 >= 0).

**Summary protocol 8** (D132).
The summary drops the 0.3.0 lock rows and keeps the removal scan and the rules with `offered = true`.
A reader reads protocols 6 and 7 too, with no removal scan.

**A ledger or exceptions file git cannot read ends the run** (driver, D164).
A commit's ledger and exceptions file are read with `git show`; only a path the commit does not hold (`git ls-tree` lists nothing) reads as absent.
Any other git failure is an EngineError, exit 3: an absent ledger judges every ledgered finding new, and absent exceptions allow none.
The commit's tree id comes first, from `git rev-parse --verify --quiet`: only git's "no such ref" (exit 1, nothing on stderr, as for an unborn HEAD) reads as no commit; any other failure there is an EngineError too.

## Why

- Split by direction (owner, Nov 5): the policy file stays free of exception clutter, and a review can tell a good edit from a bad one.
- Equality: a list that is never compared against a scan is a copied list, not a ratchet.
  Two-way equality needs one generated file.
- Module identity: spike D measured scope identity at 1.17x the lines, with no gain in precision on 34 replayed commit pairs.
- Attribution: the spike D replay separated code growth from rule growth.
- Per-identity lines and equality: a count cannot see a swap, and it has no line that can go stale.
- Facts in the root config (owner, Dec 2): a preset is shared policy, so a fact in it describes a repo the preset does not know, and a copy of a preset that holds facts looks like a second source of policy.
  One home per policy key: a key overridden in another of the repo's files misleads a reader of the file that defines it.

## Considered and rejected

| Idea | Why rejected | Who, when | Source |
|---|---|---|---|
| Exceptions inside `hoglint.toml` | Clutters the config; review cannot tell direction | Owner, Nov 5 | not published |
| `hoglint.toml` edits are neutral | Relabels can launder policy | Review blocker 3, Nov 6; replaced Nov 9 | `docs/research/adversarial-reviews.md` |
| Receipts for relaxations | Judged a quick patch, not a design | Owner, Nov 9 | not published |
| A direction classifier as a required check; path-based code owners on mixed files | Same weakness, more machinery; cannot see direction | By exclusion, Nov 9 | not published |
| A `[[relocations]]` list | The owner did not like it; location-free growth keys make it unneeded | Owner, Nov 6 | `docs/research/exports-and-shapes.md` |
| No admission path for moves | Blocks real migrations | By exclusion, Nov 9 | not published |
| Scope identity for the ledger | 1.17x the lines, no gain | Architect, Nov 4 | `docs/research/data-model.md` |
| YAML for debt | A generated text ledger was chosen; no other reason recorded | Nov 5 | not published |
| A separate gate for shrink caused by a rule change | Policy and scanner changes already need code-owner review | By exclusion, Nov 9 | not published |
| A count per rule and product below a level | Loses swaps and staleness; a product can get worse | Owner, Nov 11 | `docs/history/decision-log-3.md` |
| Baseline today's whole output | Grandfathers noise | Owner, D66; the second opinion agrees | `docs/research/second-opinion-ledger.md` |
| Regenerate the ledger as the repair path | Erodes enforcement | Second opinion, Nov 11; architect decided | `docs/research/second-opinion-ledger.md` |
| A general `[ratchets.*]` table with modes | One fixed set of locks covers the owner's direction; a language invites switches | Codex review of the locks plan, Dec 1 | not published |
| A `[locks]` section beside the rules | Locks A and D are what a blocking rule with a ledger already does; one mechanism is simpler | Owner, Dec 2 (D132), after a blind design review | not published |
| Judge a change that loosens policy under the base branch's policy | "introduces unnecessary complexity and iirc I was against it earlier already": a same-change policy change is caught by the code-owner review of the policy files | Owner, Dec 2 (D133) | not published |
| Removal records keyed on the growth key (the spelling) | An alias, a re-export, another edge kind or a module import brought a removed coupling back unseen | Attackers, Dec 1; architect, Dec 2 (D136) | not published |
| Removal records keyed on the package pair | Bans every future coupling between the two packages, not the one that went away; needs an owner's decision | Codex, Dec 2; architect | not published |
| Clean packages counted across every crossings rule | Needs state across rules; per rule is simpler and stricter | Architect, Dec 2 (D137) | not published |
| Lock C judged on the head ledger's records | A change can drop a record and bring the crossing back | Codex review, Dec 1 | not published |
| Automatic deletion of stale records, or `--drop-removed` | A symbol deleted in one change and restored in the next would lose its protection | Codex review, Dec 1 | not published |
| A new package inherits through any renamed file | Move one crossing-free file out of a dirty product, then add crossings in the new package | Codex review, Dec 1 | not published |
| A shadow period before the locks block | The owner's direction: the gate is a full replay instead | Owner, Dec 1 | not published |
| Overrides (`replace = true`, list patches) between the root config and a repo preset | Two homes for one key; a reader of the preset is misled about what is enforced | Architect, under the owner's D144, Dec 2 | `docs/history/decision-log-3.md` |
| A warning for a fact section in a preset | The owner asked the config check to refuse it | Owner, Dec 2 (D144) | `docs/history/decision-log-3.md` |
| A duplicate rule for `[[assign]]` on an equal `match` | Assignments apply in order by design; a root config may add one over the preset's | Architect, Dec 2 (D144) | `docs/history/decision-log-3.md` |
| Block the change that adds an export until every old caller moves to it | Turns an export, a step forward, into work in other teams' files; the old couplings are not new | Architect, Dec 2 (D134) | not published |

## What would change the answer

- Move friction that proves too expensive.
  The second opinion says narrower count buckets are a compromise only if the guarantee is described honestly as "no net increase within these buckets".
- A measured churn per identity grain from replayed commits.
  The Nov 4 proposal said to measure before choosing.

## Open

- **Ledger shards per source product.**
  The second opinion: one logical ledger, stored in files per product, never per file or per team.
  The Nov 4 default was one central file.
  Not decided.
  Data (Dec 8 review): 104 master commits by 29 authors touched PostHog's ledger in 18 days; a `git merge-file` simulation at a branch age of 24 h found 36 of about 100 commits conflicting, 23 without the policy line, 0 when merged by line key. The policy line is gone (D203); a key-wise merge removes the rest, so shards are not needed for conflicts.
- **A key-wise `hoglint ledger merge <base> <ours> <theirs>`, or a git merge driver** that calls it: the architect is asking the owner.
- **An `experimental` rule state** (own report, no ledger, no blocking) is the second opinion's proposal.
  Only `off` is decided.
- **Ledger identity grain.**
  The question (Nov 4): is a finer grain more future-proof? It was left for deliberation.
  The module-level default stayed after spike D.
  No later decision.
- **The `public-surface` identity holds `edge.kind`** (architect, Nov 9, to restore the baseline's scan lines).
  The findings triage of Nov 11 named the double count as the largest single cause of noise: one row at the import, one more at every later use of the name.
  Since T3 the rule sets `uses_at_import`, so a later use of a name its module imports is judged once, at the import.
  A use with no import of its own, such as a name reached as an attribute of an imported module, keeps its own row.
  So does a use whose import the rule judges clean: the rule can tell the two apart (by `edge.kind`, `edge.context` or the source symbol), so the import's judgment does not cover the use.
  The identity still holds `edge.kind`.

## Sources

`docs/research/data-model.md` (sections 9, 13, 15 to 19); `docs/research/adversarial-reviews.md`; `docs/research/exports-and-shapes.md`; `docs/history/decision-log.md` (D9, D12); `docs/history/decision-log-3.md` (D66, D67, "How existing findings are carried"); `docs/research/second-opinion-ledger.md`; not published (the plan, the design page, the triage reports, the owner's messages).
