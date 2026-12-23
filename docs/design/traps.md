# Traps: ideas that look right and were turned down

> The list of traps, compiled Nov 11, 2026, from the decision log and the research.
> Current as of Dec 23, 2026.

Read this before you propose a change.
Each row gives the idea, why it tempts, and why it was turned down or under which condition it would be right.
"Owner" and "architect" are as in `README.md`.
The topic pages hold the detail.

## Design traps

| Idea | Why it tempts | Why turned down, or when it would be right | Who, when | Topic |
|---|---|---|---|---|
| Carry existing debt as a count per rule and product, strict only above a level | Small ledger, Ruff-like simplicity | A count cannot see a swap and has no line to go stale; a product below the level can get worse. Right only if the guarantee is stated as "no net increase in this bucket" | Owner, Nov 11 | 02 |
| Baseline today's whole output into the ledger | Fast adoption | Most of the findings were noise; that grandfathers noise | Owner, D66, Nov 11 | 10 |
| Sum growth over a whole growth key | Makes moves free | A coupling removed in product A pays for a new one in product B. Growth is now per product | Owner, D67, Nov 11 | 02 |
| A `[[relocations]]` list for moves | Explicit and reviewable | Location-free growth keys plus move admission cover moves | Owner, Nov 6 | 02 |
| Receipts so that relaxations are reviewed and tightenings are not | Matches "tighten freely, relax with review" | A quick patch; all hand-written policy goes through code-owner review instead | Owner, Nov 9 | 02 |
| `hoglint.toml` edits are neutral | Policy is not debt | Relabels launder policy; config changes need a semantic diff | Review, Nov 6; second opinion, Nov 11 | 02 |
| Keep a hand list of package edges (`depends_on`) | Familiar from tach | Never prevented cycles; no dependency owner signs it; nobody reviews 425-700 edges | Owner, Nov 5 and 9 | 04 |
| A rank field instead of direction rules | One number per package | Cannot express same-rank bans, audiences or cycles | Round 3, Nov 6 | 04 |
| Public by folder (the facade folder is public) | Simple; Packwerk does it | Becomes a catch-all drawer; publicness comes from shape | Owner's doctrine; by exclusion, Nov 9 | 09 |
| Start new rule families as advisory | Less friction at adoption | Advisory means batch burndown with a near-zero fix rate; all families block, with debt in the ledger | Owner, Nov 9 | 04 |
| Make a noisy rule advisory, or drop it | Removes noise fast | Fix the rule's setting first; a decided blocking rule stays blocking unless the owner decides otherwise | Architect withdrew it, Nov 11 | 10 |
| Auto-demote a noisy rule by a noise budget | Self-healing | Weakens explicit policy; turn a rule `off` by hand instead | Second opinion, Nov 9; architect, Nov 11 | 04 |
| Exclude tests or generated files from boundary rules wholesale | Removes noise | Tests are real coupling for test selection; generated code makes real imports. Scope by context, per rule | Round 3; second opinion, Nov 11 | 04 |
| Register product parts in a manifest file | One manifest per product | Manifests go stale; a file convention instead | Owner, Nov 9 | 03 |
| Treat every surface alike for unannotated parameters | A uniform rule | Presentation adapters are subclassed, not called; the shape says whether signatures are a contract | Architect, Nov 10 | 09 |
| Let any model that core owns cross a contract surface | An easy rule | Core models may move into a product later; the preset names a list of future-proof models | Owner, D65, Nov 11 | 09 |
| Let the place where a class or alias is defined change the verdict | Matches the old producer | A product chooses its module layout; verdicts must not depend on it | Owner, D63; architect | 09 |
| Report an alias as unknown even when its expansion is known | Strictness | Noise; reversed by D70 | Architect, Nov 11 | 09 |
| Judge a change that loosens policy under the base branch's policy | Catches a rule dropped and broken in one change | "Introduces unnecessary complexity"; the required code-owner review of the policy files is the gate (D133) | Owner, Dec 2 | 02 |
| A section of fixed checks (`[locks]`) beside the rules | Names the guarantees in one place | A blocking rule with a ledger already does locks A and D; B and C are a property of a rule with no ledger (`removals`) | Owner, Dec 2 (D132) | 02, 04 |
| Key a removal record on how the code spells the coupling | The growth key is at hand | An alias, a re-export, another edge kind or a module import brings it back unseen; key on the source package and the resolved object (D136) | Architect, Dec 2 | 02 |
| Disable rules below a level, or select rules by the level they compute | Fewer findings for immature products | Products below the level can get worse; "fails isolation" becomes "rules no longer apply" | Second opinion, Nov 11 | 03 |

## Engine and speed traps

| Idea | Why it tempts | Why turned down, or when it would be right | Who, when | Topic |
|---|---|---|---|---|
| A long-lived process or daemon for the hook | Warm memory, fast | Dozens of worktrees; about 1 GB idle; nothing for CI; needs the same invalidation as stored answers. Right later for an editor server | Owner, Nov 9; architect, Nov 10 | 08 |
| Salsa with persistence for reuse between processes | rust-analyzer and ty use salsa | A fresh process loads the whole database (0.41 s against 0.27 s to compute the reduced model). Right inside one live process | Architect, D59, D61 | 08 |
| Prewarm with a `post-index-change` hook | Hides latency | Helps one flow of five; storms to 20 checks and 17-20 GB | Architect, D59 | 08 |
| A fast hook mode on changed files with pack-free rules | Under 1 s | Sees 12.5 % of new findings. The quick check differs: it judges the changed files against a stored index, which serves the export and offer rules (D267) | Architect, Nov 10 | 08 |
| Skip `compare` at the push when the commit hook judged every commit | The hook already ran | The push judges removal records, clean packages, findings off the staged lines and the rules the quick check defers; "shallow and short sighted" (owner, Dec 21) | Owner, D173 and Dec 21 | 08 |
| Let a stale index entry block | The row is on a staged line | The entry describes a file the check did not judge at its staged blob; a wrong block is worse than a miss (D60), so the row warns and the push decides | Owner and driver, D267 | 08 |
| Hand a commit to the full check when the index's rows are old (a changed rule, a moved pack fact) | Gives the right verdict at once | The rows stay old, so every later commit that reads them pays a full check too; a first run gives the same verdict and builds the index again | Driver, D270, D271 | 08 |
| Patch the pack symbol facts in place from the commit's files | Saves a first run | Without the pack's outputs, a patch guesses at mixins, inherited `Meta`, proxies and settings. A patch takes only the reads and digests behind the facts again (D297) | Driver, D271 | 08 |
| Send every edit of a settings module, or of a file with a fact class, to a first run | A wide net looks safe | It was neither cheap nor safe: all five such first runs on the replays (17.9 to 36.7 s) came from edits that moved no fact, and seven kinds of edit that move one went unseen. Compare per-file digests of what the pack reads (D297) | Driver, D281, D297 | 08 |
| Recompute the pack symbol facts on the quick link | Exact by the pack's own code | It needs the same stored reads to know which files to read, and it puts a pack run on every quick check's path; compare digests instead (D297) | Driver, D297 | 08 |
| Take the symbol reads from the class chains the link resolved | They are at hand after the link | They leave out failed lookups, star lists and lazy maps, so a name that an earlier star import comes to bind moves a fact unseen; take the reads from the resolver's own trace (D297) | Driver, D297 | 08 |
| Drop the old settings rule once the digest covers what the symbol facts read | The rule was written for the facts | It also covered pack edges that are no fact: a loader call's edge to the value of the setting it names, and the edges that rest on settings the pack reads by name, such as `AUTH_USER_MODEL`. A settings-only commit that moves such a setting then passes the quick check. Right only because the settings part now digests every setting the pack reads by name: those of loader calls (D302, D313) and those that name a model (D314). List what an old rule covered by accident before you drop it | Reviews, Dec 22 | 08 |
| Add every setting the pack reads to the closure of `INSTALLED_APPS` | One digest covers them all | The pack reads only a setting's own string for a model, so the names in its value move nothing, and an edit that reads the setting from the environment would pay a first run. They have a row of strings of their own (D314) | Builder, D314 | 08 |
| Cover loader-call settings with a second core rule for settings modules | One rule, no pack change | Core would name settings again (principle 4), and the pack's digest already compares settings modules per file; the settings part digests them (D302) | Driver, D302 | 08 |
| Refuse a config, or name the limit in a docstring, when a served rule reads a symbol fact that no digest covers | Loud, or cheap | A refusal breaks a config the full check serves, and a docstring leaves a slip; every commit that changes a file goes to a first run instead (D304) | Driver, D304 | 08 |
| Digest a whole lazy map, or an app config's attributes on every model | Simpler, and never too narrow | Each sends edits that move no fact to a first run, up to 8 commits in two months of PostHog's master; digest the rows and classes the facts read (D306, D307) | Driver, D306, D307 | 08 |
| Read HEAD's count of a ledger line from the index whenever the index has one | It is there, and exact for the tree the index saw | The index may come from the commit's own staged tree (after its first run) or from another worktree's: the retry of a blocked commit then passed. It stands for HEAD's only while the index holds each commit file as HEAD has it and counts no less than the ledger (D317, D319) | Driver, D274, D317, D319 | 06, 08 |
| Remember which ledger lines a first run found stale, and block their retry | No false hand-off after a pull | It misses a commit that passed because it dropped the ledger line and then took that part back; compare the index with HEAD (D317) | Builder, D317 | 08 |
| Block on a stale line of any served rule from the quick link alone | The rule is served | A rule can also read edges that only a pack makes, and the quick link has none: a comment beside such a line blocked. The full check decides these lines (D318) | Driver, D318 | 08 |
| Keep every pack-made line of a refreshed file in the index | A count that is too high looks safe | It hides that a commit removed the last finding of a line that several files count, and it hides an over-recorded line that could pay for a block. Lines with no source module are not kept, and such a block goes to the full check (D319) | Builder, D319 | 06, 08 |
| Keep one index for every policy, with policy digests per rule and per section | One index, and a policy change rebuilds only what moved | Worktrees on different presets rebuilt it at every switch: five first runs in two days of replays, 17 to 36 s each. The key holds the policy, without the rules' words (D276) | Driver, D268, D276 | 06, 08 |
| Back off to the full check for an hour after a quick check raises | The crash may come again | One commit sent the 48 checks after it to the 11.4 s full check on a replay. A crash comes from what one commit holds, so only that commit pays the full check, about 2 s more | Driver, D275 | 08 |
| Record a change root on every full staged check | Every check feeds the store | Full checks 61% to 70% slower and 0.9 to 1.3 GB higher at peak on the replays; only a quick check's first run records | Driver, D273 | 06 |
| Give a run that reads a root, or a first run, the stored rule answers | Fewer candidates to decode, a faster second first run | Cache state would then choose between two codes that compute the same rows, and the oracle proves the link only. Rule images run only under the test seam | Driver, D273, D278 | 08 |
| Let the push read a head linked from a stored root | Saves the head's link at the push | A partial result stored for a head is read by every later push of it, and partial equals cold is proven on small selections only. The head links cold, and a hand-off from a root stores no summary | Driver, D277 | 06, 08 |
| Bound a partial link by the changed sources alone | Cheap to count before any link | A fan-out or a second round grows the selection, and each round links all of it: 30% slower than cold at 2,280 selected files on the replays. The bound counts the selection too | Driver, D280 | 08 |
| Serve pack subscriptions only to builds with a capture, and change nothing else | Saves plain checks the subscription writes, about 1.4 s | A first run then leaves no item frames, so the next build without a capture runs every pack item again. A subscription step stores frames too, then the narrowing holds | Driver, D273, D279 | 06 |
| Delete the change core's parts that the quick check does not call | Thousands of lines fewer | The owner kept them: the quick check moves onto the general mechanisms that do the same job (D269) | Owner, Dec 21 | 08 |
| Keep index roots under the same count bound as every other root, or a larger one | One rule for every root | Each live policy has its own index, so their roots evict each other at any bound: nine policies in one clone paid four "no root" first runs in a second round. An index's root goes with its index or under byte pressure (D282) | Driver, D282 | 06, 08 |
| Let a rebuild keep the roots it did not find damaged, or let the page writer adopt an orphan page | Saves the other indexes' roots after an `IntegrityError` | Both rebuilds on the replays came from orphan pages that one path left, and that path now queues them. A rebuild answers real damage, where the reference counts cannot be trusted (D283) | Driver and builder, D283 | 06, 08 |
| Back off for an hour after any failed first run | A failed first run costs about 30 s per try | A busy store is free again at the next commit; only a store with no room fails the same way on every try (D285) | Driver, D285 | 06, 08 |
| A build lock per index key | Two worktrees on two policies do not wait for each other | Two first runs at once peak at about 9 GB (estimate) and race for the change store's write lock; the other worktree runs the full check and builds later (D286) | Driver, D286 | 06, 08 |
| Free the quick link before a hand-off by dropping the runner's cache alone | Nothing else holds the graph | The judged graph sits in the rule context's reference cycles (the labeler and the context, each rule and the context) while a native run keeps the collector off; only a collection frees it (D287, D296) | Builder, D287 | 08 |
| Count the changed sources by name before the stored blob reads | One cheap count | Names over-count a change of mode alone and files outside the inventory, so a root inside the reach could go cold. Count blobs: a lower bound of the exact count (D289) | Builder, D289 | 08 |
| Keep pack subscriptions only for a capture that publishes | Hand-offs lose a reuse path main lacks | Hand-offs from the root were 3.16 s slower on the mean without them: the Django pack's models step then asks the link for every subclass (D291) | Driver, D291 | 06, 08 |
| Keep pack subscriptions for every build with a capture | One rule, and a hand-off's reader is a capture | A hand-off the bound sends cold links as a plain full check does, where the subscription steps cost more than frames: 1.3 to 2.8 s over cold with them, 0.03 to 0.23 s without. They stay for a capture that publishes or that linked from a root (D292) | Driver, D292 | 06, 08 |
| Drop the quick check's collections once memos hold their methods weakly | The memo cycles were named as what keeps the judged link | The judged link stays alive through the rule context's own cycles, none of them a memo; the tests that find the first link gone failed without either collection (D296) | Driver and builder, D296 | 08 |
| Collect on a hand-off only after the engine ran | Skips a collection with nothing to collect | It measured +0.02 s on a hand-off before the judgment, the only case it skips, and it adds a state to the hand-off (D296) | Driver, D296 | 08 |
| A margin that sends a selection near the bound cold before its first round | Spares the late `NoRoot`'s wasted round, +1.09 to +1.20 s over cold | The round is wasted only when round 1 lands within about 2% under the bound, and any margin moves the bound's measured crossover (D288) | Driver, D288 | 08 |
| Free each of `compare`'s graphs right after its step | Frees memory soonest | Head code under the base policy may read the head's graph by key, and only the link knows its key; free when the next link misses instead (D298) | Builder, D298 | 06 |
| Trim the allocator after `compare` frees a graph | glibc keeps freed pages; a trim after each free took a probe's peak 0.7 GB lower (one run) | glibc only, and its cost was not timed alone; the free alone meets the 1.5 GB rule (D298) | Driver, D298 | 06 |
| Serve `compare`'s retarget check from declaration names in its summaries | The staged check reads them there | Outside the test seam no summary carries them; every summary would grow by the whole symbol list, and a base that a pinned engine scanned gives no core names of this engine. Keep each freed graph's names and modules (D310) | Builder, D310 | 06 |
| Keep the retarget snapshots' graphs out of `compare`'s release | Nothing to link again | One or two whole graphs stay alive through the next links on every missed warm; keep their names and modules instead (D310) | Builder, D310 | 06 |
| Cache a stored reader's answers by key | Fewer decodes | It changes the read counters that the output reports (D312) | Driver, D312 | 08 |
| Hand the cycle rule's rows to the relations step | The run already computed them | Kept after the run, they stay alive through a first run's peak; handed inside the engine, core rules would call quick-check code (D312) | Driver and builder, D312 | 08 |
| Create a new store under the clone's build lock to end the setup race | One lock already orders the first runs | The race sits in SQLite's switch to WAL, which turns a second connection down at once; a lock would add an order between two locks. The setup tries again until the store's busy timeout (D294) | Driver, D294 | 06, 08 |
| Let the idle prune delete an idle key's roots by identity alone | An idle index's roots are all old | Another clone's first run may have written a fresh root under that identity a moment before, while the sidecar still held the idle index; delete only rows written before the idle cutoff (D293) | Driver and builder, D293 | 06, 08 |
| Memoize rule rows by a forward key while the full graph is in memory | 99.9 % of keys are unchanged | Computing the keys costs three times the judging it skips (D69). Right only when unchanged rows are not read at all | Architect, D69, Nov 11 | 08 |
| A background job on a baseline miss | Hides the second run | The target is Ruff-like speed (owner, Nov 10); compute inline. The push takes it up: `hook warm` stores the merge base (D216) and HEAD (D252) | Architect, D39 | 06 |
| One Rust binary, no Python | "Like ruff" | Python start is 0.06-0.10 s; the cost is per-row Python, not the shell | Architect withdrew D47 v1 | 05 |
| Port every pack to Rust, including `drives` | Speed | Company logic in Rust makes each change a release; coarse queries gave nothing | Architect, D49 | 05 |
| Group edges by label class to cut rows | 18x over plain Python | Three silent holes, found by reading; deleted in N1 | Architect, N1 | 04 |
| Compute only the edges rules select | 63 % of edges are unread | Building an edge costs as much as resolving it: 23.0 to 19.6 s only | Engine round, Nov 9 | 07 |
| Columnar or msgpack transport while Python iterates rows | Faster decode | The cost is one Python object per row | Engine round, Nov 9 | 05 |
| A mapped fact store | Less memory | 0.14 GB for +1 s CPU; about 3,000 lines for 0.24 GB at most | Architect, D56 | 06 |
| Store facts once (drop the JSON records) | Halves the cache | The binary body is a reduced projection, not a copy | Architect, Nov 10 | 06 |
| Compress the binary bodies | 96 MB less | +0.1 s per warm check. Right if a design reads bodies only for changed files | Architect, Nov 10 | 06 |
| List site-packages from RECORD | 0.1 s saved | A stale RECORD differs silently | Reverted, Nov 10 | 06 |
| Limit concurrent runs with lock slots (D36) | Protects memory | A hang, a broken bound, a crash | Architect withdrew it, Nov 10 | 07 |
| Adaptive thread count from the load average | Uses idle cores | No gain in pairs; many starts read the same low load | Architect, D6 third version | 07 |
| Cycle names resolve to `unresolved(cycle)` | Order independence | 340 correct resolutions lost; results were already deterministic per question | Architect, D21 revised | 05 |
| Never store a dirty file, or never store a working-tree run | Simplest safe fix | Hides the race; leaves two meanings of "working tree" | Architect, D28, D40 | 06 |
| Fetch main-branch summaries over the network locally | Saves a base run | Costs about the same as computing; needs auth. Revisit if a fresh baseline takes over about 5 s | Architect, D14 | 06 |
| Fork tach | A head start | Lacks a whole-program index; one maintainer | Owner, Nov 4 | 01 |

## Process traps

| Trap | Why it tempts | What happened, and the rule | Who, when |
|---|---|---|---|
| Propose a change to a decided design without reading the decision | Memory feels enough; time pressure | The count-ledger proposal repeated an idea weighed on Nov 4-9; an hour later the package-cycle rule was nearly dropped the same way. Rule: read the decision and its alternatives first, and say what was decided before | Owner, Nov 11 |
| Write a brief from a summary of a study | Saves reading | D48's summary dropped builtins; the N3b brief was wrong by 2,946 findings. Rule: measure the real effect first | Architect, Nov 11 |
| Trust an agent's report without an own check | Agents report with confidence | A vacuous "summary: equal"; a wrong memory cause; a test count from the wrong environment; a parity gate that missed plugin roots. Rule: independent rounds with own scripts | Architect, Nov 9-11 |
| A speed estimate from reading code or from a profile share | Looks precise | D29 (45-50 % against 10 %), N1 (0.7 s against 0), the lazy fetch (0.2-0.35 s against 5 ms), D69 (a saving that turned into a cost). Rule: pairs; say "estimate" | Architect, Nov 10-11 |
| Quote RSS as memory | One number | Peak RSS was the end of the run; the footprint is the memory the process owns | Architect, D56 |
| Compare timings across hours or power modes | Convenient | Load and power mode move times by 1.4x. Rule: same-minute pairs | Architect |
| A generator that varies only part of the config | Cheap fuzzing | Every review defect sat outside it. Rule: generate from the schema's key lists | Architect, Nov 10 |
| Let parallel agents share a git index | One worktree | Commits swept other agents' files. Rule: `git commit -- <paths>`; one worktree per stage | Architect |
| Leave scratch output and caches unbounded | Faster reruns | Work stopped on a full disk; the real cache grew past its bound. Rule: a disk rule, private cache roots | Architect, Nov 10 |
| Estimate the clock instead of reading it | Narrative flow | Log entries ran ahead by hours. Rule: times from `date` | Architect |
| Turn the collector on again after each test that left it off | Tests would then run alike | A trial of the whole suite gained nothing outside the noise; the cost was the configs each collection walked, which a fixture frees now (D320) | Driver, Dec 22 |
| Treat an owner's question or remark as a decision | Momentum | A remark about effort is not a choice of road; agreement to a proposal covers that proposal only | Record rule, Nov 11 |

## Sources

All topic pages; `docs/history/decision-log.md`, `decision-log-2.md`, `decision-log-3.md`; the spike and review files in `docs/research/` named on the topic pages.
