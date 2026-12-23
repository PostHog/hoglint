# Glossary

The words of Hoglint that plain English does not explain, as the code, the config and these pages use them.
Each entry says where the term lives: a config key, a file, or a module.
Some words have two meanings; the entry names both.
`README.md` has the short list of terms that the design pages use most.

## Facts and the graph

- **Fact, record** (`src/facts.rs`, `hoglint/facts.py`).
  A fact is one row that the extractor writes about a file: an import, a def, an assignment, a use of a name.
  A record holds all the facts of one file.
  The code calls this layer L1; L3 is the labels (`src/link/rules/labels.rs`).
- **Link** (`src/link/`).
  The Rust graph over the facts of a whole tree: module names, name resolution, class ancestry and the core edges.
  The Python side holds it as one opaque handle (`binding/src/link.rs`).
- **Edge** (`hoglint/model.py` `Edge`).
  One coupling from a site in a file to the code that the site names.
  Nothing deletes an edge: the ledger and exceptions only decide whether a finding blocks.
- **Edge kind** (rule key `kinds`; `CORE_EDGE_KINDS` in `hoglint/config/schema.py`).
  The family of an edge: `import`, `reference`, `inherit`, `exposes`, `dotted-path` and others; packs add their own, such as `signal`.
- **Surface** (edge field `surface`).
  The name as the code wrote it, never replaced.
  "Surface" also names a module of an export, as in "contract surface" and "surface file" (see **Slot**).
- **Endpoint: surface, origin, via** (rule key `endpoint`).
  Which end of an edge a rule reads as `dst`: the module the code named, the definition it resolves to after re-exports, or the modules in between.
  The default is `origin`.
  Whatever `dst` reads, `surface.*` reads the module the code named; in a coverage rule's edge cover, `via.*` reads a module in between, and the cover holds when its selection holds at any one of them.
- **Use** (edge field `use`; `CORE_USES`).
  How a reference uses the name: `call`, `attribute`, `subscript`, `annotation`, `base` and others.
  Core sets it with no framework meaning.
- **Chain** (edge attr `chain` of a reference edge).
  The attribute names, calls (`()`) and subscripts (`[]`) the code applies past the name the edge resolves to, as written: `.objects.unscoped().filter()` after a model.
- **Reference names** (`[discovery] reference_names`).
  Full dotted names whose every use is a reference edge, one per scope and attribute chain.
  Core makes none otherwise for a third-party name or a first-party function, except a name read through a module alias that lives in a module the file does not import itself (D131).
  An entry must name a definition, not a re-export; otherwise it is a `config:stale-name` item.
- **Flow shape, instance write** (edge attrs `flow_shape`, `instance_write`; the Django pack).
  The flow shape is the shape of a manager chain together with the later uses of the local it is assigned to (`qs = ...; qs.update()` is `write(update)`).
  The instance write names `save` or `asave` when the code calls it on the use's value, in its own chain or through such a local.
- **Listed** (edge attr `listed`; fact kind `listed`).
  `listed = "1"` on a reference edge whose name sits in a list, tuple, set or dict literal (past stars, `+` and the like), and on an import edge when every load of the name it binds in the file does.
  A name the file never loads, or loads in any other way, has no attr.
- **Context** (rule key `contexts = { include, exclude }`).
  Where the code of an edge runs: `prod`, `test`, `type_only`, `function_local` or `migration`.
- **Module context, excluded** (built-in endpoint attributes, as in `dst.module_context`, `dst.excluded`; D140, D141).
  The module context is where a module's own code runs, from its path and `[discovery] tests` and `migrations`: what `edge.context` starts from for the edges in that file.
  `excluded` is true when `[discovery] exclude` holds the module's file: names resolve through it, and no edge starts there.
  Both read the path and the config only; a third-party module reads `none`.
- **Resolution, unresolved** (edge field `resolution`).
  Whether an edge's name was found: `resolved`, `candidates`, `unresolved`, `external` or `not-applicable`.
  A rule reports an unresolved edge as its `on_unresolved` key says: `finding`, `block` or `incomplete`.
- **Scope, ordinal** (`edge.scope`, `edge.ordinal`).
  The scope is the qualified name of the def that holds a site, or the module itself: the part of a site that does not move with an edit.
  The ordinal is an edge's place among the edges with the same module, scope, kind and surface.
- **Producer** (edge field `producer`, written `name@version`).
  Code that writes edges or refines them.
  Core producers run in the link; pack producers run in Python or in the link.
  A producer that fails makes the rules that need its edges incomplete.
- **Pack** (a directory of `hoglint/packs/` with its `pack.toml`, and `src/link/packs/`; loaded only by `extends`, such as `"hoglint:django"` or `"hoglint:posthog"`; set up in a table such as `[django]`).
  A set of producers that add one framework's or one repo's meaning to the graph, such as Django models, signals and settings, or PostHog's `drives`.
- **Preset** (a repo-relative path in `extends`, such as `tools/hoglint/presets/posthog.toml` in the PostHog monorepo).
  A reusable policy file: it holds policy sections only.
  The code it needs is a pack, which the root config extends next to it.
- **Fact section, policy section** (`SECTION_PLACES` in `hoglint/config/schema.py`).
  A fact section says what the repo is (`[discovery]`, a pack's section such as `[django]`, `[registries]`, `[providers]`, `[ledger]`, `[engine]`, `[outputs]`) and lives in the root config alone.
  A policy section says what is enforced and lives in the root config or a preset, each key in one of the repo's files (D144).
- **Core** (two meanings).
  In Hoglint, core is the part that names no framework or company: core producers, core shapes, core edge kinds.
  In the PostHog preset, "core" is also a value of the `tier` field: the monorepo's shared packages, as in "a class core defines".
- **First party** (`[discovery] first_party`).
  The top-level modules that are the repo's own code; any other name is external.
- **Witness** (finding field).
  An edge that a finding names as its evidence.

## Labels

- **Field** (`[fields]`, keys `type`, `values`, `on`, `required_on`).
  A typed attribute that labels give each module, or each symbol with `on = "symbol"`.
  Types: `string`, `enum`, `bool`, `set`, `zone` and others.
- **Label** (`src/link/rules/labels.rs`; Python words them in `hoglint/native/labels.py`).
  The value of a field on one module or symbol, with the source that set it, so `hoglint explain` can name the config line.
- **Assignment** (`[[assign]]`, keys `match`, `set`, `override`, `except`, `only`, `except_paths`, `symbols`).
  Sets field values on the files that a glob matches, or on the symbols it names.
- **Zone** (`[zones]`, keys `within`, `parent`, `paths`, `override`).
  A named area inside each package, such as `facade` or `presentation`.
  Zones nest by `parent`; a zone field matches a zone and its ancestors.
  A file that no zone claims is in the default zone, `internal`.
- **Domain** (field key `required_on`).
  Where a field applies.
  Outside its domain a field reads `none`; inside it, a field that nothing sets reads unknown.
- **Unknown, `none`** (`hoglint/selectors.py` `State`, `Truth`).
  Unknown is the third truth value: Hoglint cannot tell.
  `none` is a known absence: the field does not apply.
  Unknown is never clean: a comparison that reads it is unknown, and an edge attr `unknown` lists the attrs its producer could not tell.
- **Set two ways** (`src/link/rules/conflicts.rs`, D44).
  Two sources give one field different values on one entity, and neither says `override = true`.
  It is a config error, met where something reads the label.
- **Kind** (`[kinds]`, keys `subclass_of`, `decorated_by`, `abstract`, `decl`, `expected`; read as `dst.kind`).
  A named class of symbols, such as `model` or `queryset`.
  Do not confuse it with an edge kind.
- **Provider** (`[providers.<name>]`, keys `use`, `sets`).
  A plugin that sets labels from an outside source, such as a CODEOWNERS file.
- **Registry** (`[registries.<name>]`, keys `loader`, `module`, `attribute`, `shape`, `lifecycle`).
  A file that a loader imports by its path in every package, and the attribute it reads there, such as each product's `routes.py` and its `register_routes`.
  A module reads it as the built-in attributes `registry` and `lifecycle`.
  An edge endpoint also reads `registry_loader`: the registry whose declared loader is the function or method the edge sits in, none in the registry's own files.
  A call of a declared loader with a name no entry of that loader declares is a `config:undeclared-registry` incomplete item.
  A loader that imports the name its caller passes loads one of its registries' files (D221): its import is an edge to each of them, and a call of it needs no registry name.
- **Roles: owner, group** (`[roles] owner`, `[roles] group`).
  The field that names who owns a finding, and the field whose value groups modules into packages for cycles and `compare`.
- **`handout_zones`** (built-in attribute, as in `src.handout_zones`).
  The zones, with their ancestors, of the modules whose names a module hands out by import or by a rebind.
  A rebind of a class's member (`Kind = Model.Kind`) hands out the member and adds no zone.
  It is unknown when one of those zones cannot be told.

## Selectors

- **Selector** (`hoglint/selectors.py`, `src/link/rules/selector.rs`).
  A small boolean expression over labels with three truth values (Kleene logic), and no joins, recursion or aggregation.
  An edge selector reads `src.*`, `dst.*` and `edge.*`; an entity selector reads one module or symbol (a domain, `allow_symbols`, a level's `select`).
- **`from`, `select`, `deny`, `allow`, `require`, `unless`** (rule keys).
  `from` and `select` choose what a rule looks at; `deny`, `allow` and `require` say what is a violation; `unless` excuses one.
  How these give a judgment is the table `tests/rules/judgment.txt`.
- **Condition** (`[conditions]`).
  A named piece of selector text; the config expands each name where a selector uses it.

## Rules and results

- **Primitive** (rule key `primitive`).
  The rule type, one of ten: `edge`, `entrypoint`, `export`, `signature`, `use-shape`, `reach`, `cycle`, `layout`, `coverage`, `inventory`.
  A level is declared apart, under `[levels.<name>]`.
- **View** (rule key `view`; `refs`, `file-imports`, `zones`, `packages`).
  A way to group edges that a rule or an output reads; `packages` folds many edges into one row per package pair.
- **Judgment** (`hoglint/rules/base.py` `Judgment`).
  What a rule decides for one destination: `clean`, `unresolved`, `unknown-selection`, `unknown-type`, `unknown-violation` or `violation`.
- **Rule order** (`Link::rule_order` in `src/link/rules/edges.rs`).
  The order in which a rule judges its edges: kind by kind as `kinds` lists them, then by source module, then graph order.
  Row order is part of the output, so the stored runs hold it.
- **Finding, subject** (`hoglint/rules/findings.py`).
  A finding is one violation that a rule reports.
  Its subject is the entity it is about.
- **Incomplete** (`IncompleteItem` in `hoglint/rules/base.py`; values of `on_unresolved` and `on_unknown`).
  Something a rule could not judge in full: a parse failure, an unresolved name, an unknown value, a failed producer.
  It is stored as an incomplete item, and an incomplete run exits 2, never 0.
- **Report: blocking, advisory** (rule key `report`).
  A blocking rule's new findings fail a check; an advisory rule's findings are a list that blocks nothing.
  `ledger = false` keeps no ledger lines for a rule.
  An advisory rule's unknowns never block; the report shows them as advisory unknowns.
  `compare` labels a policy change that stops findings blocking (a rule's `report`, `ledger` or `replace`) a relaxation.
- **Required file** (layout rule keys `within`, `files`).
  A path each root of `within` must hold.
  An entry may hold `{a,b}` alternatives, a file or a directory, and may end in `: function` or `: class`: the file must then also define a symbol with that declaration.
- **Cover** (coverage rule key `covers`).
  One thing a coverage rule needs covered: another rule's column (`rules.<rule>.<column>`), the paths of an edge selection at an endpoint (`<edge selector>: src`, `: dst` or `: surface`), or the files on a name's path (`: chain`: the module the code names, every module in between, and the origin), the files of the modules an entity selection keeps (`<entity selector>: module`), or the locations those modules stand in (`<entity selector>: location`).
  A location is the outermost package or directory without `__init__.py` that the selection keeps, at or above the module, else the module's own file.
  One covered file inside a location covers it.
- **Coverage adapter** (coverage rule key `inputs = { adapter = ... }`).
  A plugin that reads an outside list of covered paths, such as a build tool's task inputs, for a `coverage` rule, and for a level's `claimed_by`.

## Exports and contracts

- **Export** (`[exports.<name>]`, keys `within`, `paths`, `symbols`, `subclass_of`, `audience`, `shape`).
  A declared public surface of a package: the files, or the listed symbols, that other packages may use, with a shape policy.
  The design pages say an export is "a door plus a shape": the door is where other packages may come in, the shape is what may pass.
  The PostHog preset calls one export a "facade".
- **`door`** (built-in attribute, as in `dst.door`).
  True when an export's `within` holds the module's path, whatever its `paths` say: the module is in a package with a declared door.
  It reads the path and the config only, as a zone does; an export with an empty `within` holds every path.
- **Audience** (export key `audience`).
  A selector over the importer: who may use the export.
  It limits who uses an export, not what the export hands out.
- **Hand-out** (`src/link/surface.rs`; `HandOut` in `hoglint/model.py`).
  A name that an export module gives to its importers: its own public definitions, and the imports that the hand-out rule passes on (`__all__`, `import x as x`, lazy names, star imports, rebinds).
  An import the module keeps to itself is "kept".
  A kept name still reads as exported when the same export, under the same root, hands out its origin.
- **Slot** (edge kind `exposes`, attr `slot`).
  One typed place in a contract: a parameter, a return value, a field or an attribute of a callable or a class that an export hands out.
  Each type name in a slot is one `exposes` row.
  A surface file (a module of an export whose shape policy has `signatures = true`) gets a row for every type name, builtins included.
- **Copy** (of a slot).
  The rows of a slot that the producer also writes at a module that hands a name out, so a rule that reads that module judges them there.
- **Shape** (two meanings).
  Of a symbol: the core shape names `dataclass`, `frozen-dataclass`, `abc`, `enum`, `protocol`, `exception`, `function`, `constant`, `class`, plus the config's kinds.
  Of an edge: what a pack says a use means (edge fields `shape`, `shape_detail`), such as a Django `write` or `lock`, read by `use-shape` rules.
- **Shape policy** (`[shapes.<name>]`, keys `data`, `behavior`, `allow`, `deny`, `unknown`, `unknown_types`, `mappings`, `opaque_payload`, `signatures`, `allow_symbols`, `owned_elsewhere`).
  What an export may hand out: data shapes whose fields are walked, allowed and denied shapes, and what to do with a type it cannot tell.
  Each export names one with its `shape` key, and so may a signature rule: the config then writes the rule's selection, `deny`, `unless` and unknown types from the policy.
- **`allow_symbols`** (shape policy key).
  An entity selector: a symbol it holds for is allowed as it stands and is not walked.
  The PostHog preset uses it for the core models that may cross a contract (`may_cross == true`).
- **`owned_elsewhere`** (shape policy key).
  An entity selector: a class it holds for is its owner's contract, such as a class core defines.
  An allowed class that is no data shape is walked, so the types its members name are judged too, only where it does not hold or cannot be told; in a class it holds for, only a field of a denied kind is reported.
  With `behavior = "abc"`, a class whose lineage holds an abstract base it holds for is an allowed behavior class.
- **`slots_reported_by`** (export rule key).
  The signature rules that report the slots they read.
  In such a slot the export rule judges only the shape of a class, so one slot is reported by one rule.
- **`mappings`, `opaque_payload`** (shape policy keys, read by a signature rule that names the policy).
  The mapping types: one given type arguments is typed. With `opaque_payload = "except-return"`, an unknown type that is no mapping (`Any`) as a mapping's argument is an opaque payload: clean in a parameter or a field, unknown in a return value. The default, `"never"`, reads it as unknown everywhere.
- **`unknown_types`** (shape policy key; signature rule key).
  The types read as unknown in a slot, such as `typing.Any` and a bare `dict`.
  The export rule reads the list of the policy it walks under; a signature rule reads its own, or its policy's (`shape`).
- **Trail** (export finding).
  The chain of names from the exported symbol to the type that a finding reports, as in `OrderRejected -> Order`.

## Ledger and levels

- **Ledger** (`hoglint.ledger`; `[ledger] file`; `hoglint/ledger/`).
  The generated file of accepted existing findings, one line per (rule, identity), with a count.
  A fixed finding must leave the ledger, and growth from code fails.
- **Exceptions** (`hoglint.exceptions.toml`; `[ledger] exceptions`).
  Reviewed allowances that make a use allowed; a stale exception that matches nothing fails.
- **Identity** (rule key `identity`; `[identities]`; named identities in `NAMED_IDENTITIES`, such as `module-pair`).
  The selector refs whose rendered values key a ledger line.
- **Growth key** (rule key `growth_key`).
  The part of the identity that growth is judged on, against the merge base.
- **Attribution, move admission, export admission** (`hoglint/ledger/growth.py`).
  Attribution runs the base engine and policy on head code to tell growth from code from growth from a rule change.
  Move admission lets a move pass only when the same couplings existed before, with the same counts. A rule's couplings are the edges its kinds and contexts read, reported or not (D135); a cycle rule's are only the edges of the pairs its rows report, so a cycle the base did not report admits nothing (D151).
  Export admission lets growth of a rule with `offered = true` pass, for review, when none of the grown lines' witnesses sits in a file the change touches: an export the change adds made old couplings findings.
- **Offer** (`src/link/rules/offers.rs`; `Words.offer`; rule key `offered`).
  The export name that hands a row's origin object to the row's source: `products.billing.facade.charge` for an import of `products.billing.logic.charge`.
  An export offers only objects of its own package (`[roles] group`), wherever the file sits.
  An import of a whole module is offered what an export offers of that module's names.
  A rule with `offered = true` keeps only the rows an export offers; `offered = false` keeps only the rows none offers. In the PostHog preset `facade-bypass` is the first, `public-surface` and `core-internals` the second, so one rule owns each coupling. A use-shape rule has no `offered`, so exporting a model is no fix for a query on it.
- **Removal record** (ledger line `removed:<rule><TAB><package><TAB><origin><TAB>1`; rule key `removals`; `hoglint/ledger/removals.py`).
  A coupling of a rule with `removals = true` (and `ledger = false`) that went away: the source package and the object the code resolved to.
  A head row that resolves to the recorded object, or to a module or package above it, is a comeback when no base row used it, and blocks.
  It is no debt: equality, growth and `ledger shrink` skip it, and no tool drops it. Retention is judged against the base ledger.
- **Clean package** (`hoglint/ledger/removals.py`).
  A source package with no row of a rule with `removals = true` at the base, an allowed or unknown row included. Its first row at the head blocks; a package new at the head starts clean unless it is a whole-package rename.
- **Removal scan** (`ScanSummary.removals`; `hoglint/ledger/removals.py` `RemovalScan`).
  The summary section removal records and clean packages read: every row of each rule with `removals`, the couplings of the rules with `offered = true`, and every module by its source package.
  None in a summary of protocol 6 or 7.
- **Locks A to D** (0.3.0 only; `[locks]` is gone since the next release).
  A and D are the PostHog preset's rules `facade-bypass` and `core-internals`; B and C are clean packages and removal records.
- **Introduced, ambiguous, inherited, exposed** (`hoglint/ledger/obligations.py` `Attribution`).
  The labels of an unknown against a baseline, by obligation and fingerprint.
  Introduced: the change added it.
  Ambiguous: an old unknown was replaced or edited, and nothing tells which.
  Inherited: the baseline has it.
  Exposed, in `compare` only: base code has it too under the head's engine and policy, so a change to the engine or the policy made the reading reach it.
  Introduced, ambiguous and exposed block.
- **Level** (`[levels.<name>]`, keys `group_by`, `select`, `requires`, `strict`, `within_group`, `claimed_by`; `hoglint/rules/levels.py`).
  A named set of rules that each group, such as a product, passes or fails.
  A group passes when every required rule ran for it and none of its findings is new.
  The PostHog preset's level is `isolated`: a product on it may skip other products' test suites.
- **Unowned** (`LevelResult.unowned`; `hoglint/rules/levels.py`).
  An unknown of a rule a level requires whose subjects all sit outside the groups the level judges, such as in core.
  It blocks no group; `check` and `compare` count it as an unknown of a blocking rule, so a new one blocks its author.
- **`strict`** (level key).
  The rules whose findings block the level even when the ledger accepts them.
- **`within_group`** (level key).
  The required rules whose rows count only inside one group: a row whose subjects fall in two or more groups does not count for the level.
- **`claimed_by`, claim** (level key; adapter method `narrowed`).
  The outside input in which a group claims a level, as a coverage adapter and its options.
  A group claims the level when one of its module files sits where the adapter says the inputs are narrowed; a claiming group that fails the level fails `check`, and no ledger line or exception accepts that.
- **Narrowed** (coverage adapter).
  Inputs that leave files of their package out, so a change there does not run the task.
  For turbo: a package's own `turbo.json` lists the task's inputs without `$TURBO_DEFAULT$`.

## Engine and checks

- **Writer address** (`link/rules/delta/addresses.rs`). The producer, item or source and ordinal used to locate a candidate. Check its digest before reusing a witness.
- **Change root** (`native/answer_store.py`). The verified directory of answer pages for one snapshot and compatible engine and policy. A worktree keeps its eight newest; an index's root has no count bound and goes with its index (D282). A root that leaves queues its pages for reclaim; a page no root names and no queue holds is an orphan, which made a later root's insert fail until D283.
- **Line index** (`ledger/records.py`). Optional postings from staged evidence to positions in the complete finding list. Written only with rule images, under the test seam (D278).
- **Quick check** (`hoglint/focused/check.py`; D267).
  The commit hook's check, `check --index --lines`: it links and judges the commit's Python files against the index and patches the index after its verdict.
  It defers what it cannot judge from those files to the push, and stale evidence makes a row warn, never block.
  Called the focused check in the code (`FocusedCheck`, `lines.focused`).
- **Index** (`hoglint/focused/index.py`, `focused/v2.sqlite`; D268, D276, D290, D325).
  The quick check's stored result of one repository: the rolled tree, each file's judged rows, ledger counts and obligations, the pack symbol facts with their symbol inputs and the fact keys each pack wrote, and the stored relations, paired with a change root.
  Keyed by repository, engine, framework, analysis settings, Python and policy, never by commit. The policy is a digest of the expanded config without each rule's words, with the bytes of the policy's data files but the ledger and the exceptions file (`index_policy`), so each policy keeps its own index.
- **First run** (`lines.focus.mode` `first-run`; D270, D285, D286).
  The full check that also records a change root and builds the index from it: the first check with no usable index, and the check that rebuilds one.
  One per clone at a time (`BuildLock`). Only a first run that found no room in a store (`CAPACITY_ERRORS`) sends its key's checks to the full check for an hour (`BUILD_BACKOFF`).
- **Bootstrap** (the lazy views' mode, `hoglint/focused/link.py`).
  A quick check on an index with no lazy parts for its root, as right after a first run: it installs every view, and its patch writes the lazy parts, so the next quick checks install only the views their judgment reads.
- **Patch outcome** (`lines.focus.patch`; D284).
  What became of the index after a quick check: `written`, `gave up: <why>` (another check moved the index or held a write lock, or the change store turned the root down), or `error: <type>`.
- **Rolled tree** (`rolled_listing`).
  The index's snapshot: a blob map, not a git tree. Each patch replaces the files the check judged; files no check touched keep the blob they had.
- **Stale file, refresh** (`REFRESH_CAP`).
  A stale file is a source file outside the commit whose blob differs between the rolled tree and the staged tree.
  A quick check refreshes the stale files the commit's files read (links and judges them at their staged blobs), at most 50; past that, a row that reads one warns.
- **Head-stale file** (`lines.focus.head_stale_files`).
  A commit file whose HEAD blob the index never judged, so HEAD's counts and obligations for it are unknown (D274). A stale line or an unknown that the commit owns in one goes to the full check (D319).
- **Hand-off** (`lines.focus.mode` `full`).
  A quick check that sends the commit to the full check because the index cannot decide it; `lines.focus.reason` says why. When the index itself is what is wrong or lacks something, the check asks for a first run instead.
- **Pack-made line** (`FocusPlan.pack_read`, `pack_made_stale`; D318, D319).
  A ledger line that an edge only a pack makes may count. A quick link holds no such edge, so the line can look stale while its finding is there. A stale, dropped or lowered line of a rule that reads such edges goes to the full check, and a patch keeps the count of a refreshed file's lines.
- **Short line** (`FocusedSetup.short`; D319).
  A ledger line of a commit file that the index counts less often at HEAD's blob than the ledger records. HEAD's count of it is then unknown.
- **Relist** (`Relist`, `hoglint/focused/link.py`).
  A quick check that starts its link again with the modules the commit imports and the index lacks, at their staged blobs.
- **Payer refresh** (`PayerRefresh`).
  The second pass of a quick check, when the ledger lines that may pay for a blocking row count rows in stale files: it refreshes those files and judges again.
- **Deferred rule** (`lines.focus.deferred`, `FocusPlan`; D271).
  A rule the quick check does not judge, because its answer needs pack outputs or a whole-graph walk the index does not store; the push and CI judge it.
- **Symbol inputs** (the pack hooks `symbol_context`, `symbol_reads` and `symbol_inputs`, and the pack's `symbol_fields`; `hoglint/focused/symbols.py`; D297, D302, D304, D314 to D316).
  Per file, what a pack's symbol facts read in it: the reads that resolve each class base, from the resolver's own trace with failed lookups, and a digest of each part, such as the Django pack's `classes`, `bindings`, `settings` and `module`. The Django pack's `settings` part also covers the settings that loader calls read by name (`SettingLoads`), and what their values resolve to, and the settings that name a model for a relation or a migration (D314).
  A first run stores them, and which fact keys each pack wrote; a quick check whose changed files have other digests sends the commit to a first run, naming the part; a patch takes its files' reads again.
  `symbol_fields` names the fact keys a pack's digests cover. A fact that a served rule reads from a pack with no hooks, or outside those keys, sends every commit after a changed file to a first run, before any link (D316). A config with two or more kinds always reads the facts that decide them (D315).
- **Root reader, reach** (`Commands.root_reader`, `ROOT_REACH`, `ROOT_SELECTION`; D273, D277, D280, D288, D289).
  A capture that links a full check from the nearest change root and publishes nothing, while the changed Python sources and the selection that `follow` and `propagate` grow stay within 400 each; past either it links cold. The changed sources are first counted from blobs, before any stored read; a late miss links cold after the failed round is freed.
  Only the full checks the quick check sends use it, and one that linked from a root stores no summary. `compare`'s head links cold.
- **Test seam** (`NativeAnalysis.PARTIAL`; D278).
  The change core's switch for tests: only under it does a run take rule images (`RuleImages`) and reuse stored judgments. A product run judges with main's code.
- **Item frames, pack subscriptions** (`hoglint/core/memo.py`; D279, D291, D292).
  The pack memo's two ways to reuse a pack item's output: item frames, which every build reads as on main, and reverse subscriptions, which only a build whose capture publishes (a first run, the quick check) or linked from a stored root uses. A hand-off the bound sent cold reads frames. A subscription step stores item frames too.

- **Base engine: pinned, current** (`compare --base-engine`; `HOGLINT_BASE_ENGINE`).
  Pinned, the default: `compare` scans the base with the engine the base commit pins.
  Current: it scans the base with this engine, so both sides run one engine; for a replay over commits that pin an older one.

- **Plan** (`hoglint/native/plan.py`, `src/link/rules/plan.rs`).
  The config as data, which Python hands the evaluator once per run.
- **Evaluator** (`src/link/rules/`, `binding/src/evaluator.rs`).
  The Rust code that judges every rule and gives back rows; Python words each row.
- **Envelope** (`hoglint/ledger/envelope.py`).
  The cache key of a stored run summary: the inputs, the engine, the policy and the framework sources that made it.
- **Facts id, native id, engine id** (`engine-sources.txt`, `build.rs`, `src/sources.rs`).
  Digests of three source sets: the extractor, the native engine, and all of Hoglint.
  Any change to a file of a set moves its id, a comment too, so rebuild before tests.
- **Model repository** (`tests/model_repo/`, `bin/model-repo`).
  A small repo of planted cases, with reviewed rows, table digests and every message stored.
- **Stored runs** (`tests/native/stored_rows.json`, `tests/native/generated_runs.jsonl`).
  The whole output of the hand-written rule cases and of one generated config per rule mode, stored, so a change that moves a row shows up.
- **Parity tables** (`hoglint/native/parity.py`).
  The ten normalized tables of a check (edges, symbol facts, modules, findings, levels and others) that two builds are compared on.
  Not the old `bin/parity`, which compared Hoglint with tach and import-linter and was removed (D170).
- **Named delta** (`AGENTS.md`).
  A change between two engine versions where every changed row is listed and explained.

## PostHog preset words

These belong to the PostHog preset, not to the engine.

- **Facade** (`[exports.facade]`).
  The preset's export for a product's public API (`products/<name>/backend/facade/`).
- **Tier** (field `tier`: `core`, `product`, `leaf`, `tool`).
  The kind of package a module is in; it is a field like any other.
- **Wiring location, wiring registration** (field `wiring`).
  A wiring location is a product module that core runs through a registration, such as tasks, workflows and query runners.
  A wiring registration is the core module that names it to register it.
- **Drives** (edge kind `drives`, producer `posthog.drives@1`).
  A test outside a product that runs the product's wiring.
- **Watched** (two meanings).
  In the preset, a watched file is one that a product's contract-check inputs hold.
  The `wiring-watched` rule checks that the wiring locations other packages drive, the receivers and hook callbacks, and the modules the request pipeline reaches are watched.
  The `reached-watched` rule checks the same for every product file that code outside the products reaches past the export.
  In the extractor, a `watched` row is a dict entry whose key is one of the `--watch-keys` strings.
- **Kind of an expression** (`Walker::kind_of`, `Shape` in `src/walker.rs`).
  What the use reading knows of an expression, from one function at bindings and uses alike: whether its type is proved builtin, the tracked lists it may be, hold items of or be an item of (its sources), whether it may be an item, whether it is a record.
  An escape of it is an escape of every source.
- **Stable class** (`Producers::stable_class` in `src/link/produce.rs`).
  A class whose attribute read returns what its body binds: metaclass `type` or `abc.ABCMeta` along its lineage, no decorator but `dataclasses.dataclass`, no store into it from any file, every occurrence of it accounted, the attribute bound once at the body's top level, to a literal, a list or tuple display, a function (decorated only by `staticmethod`, `classmethod` or `property`) or a class with no class keyword along its lineage (round 10). Read only through a class statement's name.
- **Inert item, `?$` and `?&NAME` rows** (round 10, `Producers::inert_items` in `src/link/produce.rs`).
  An operation of T9 to T13 that compares, hashes, formats or releases a list's items writes `name?$`; one with a named operand of a comparing method writes `name?&OPERAND`. The read holds only when every row that binds or changes the list is read and each value (or the operand) is a literal of a builtin type, a display of such, an undecorated function, or a class whose creation and metaclass run no first-party code.
- **Base use, `#base`** (round 10, a `!VALUE#base` row).
  A class some class statement takes as a base is touched: a subclass reaches it through `super()` and attribute lookup, so it is no stable class and no quiet holder.
- **Import system rows, `^path`, `^hooks`, `?iter`** (round 10, commit 3).
  `!^path` marks a change of a package's `__path__`, `!^hooks` a touch of the path hooks, the importer cache, `sys.meta_path`, `sys.addaudithook` or `pkgutil.iter_importer_modules`; `!+MODULE:*?iter` is a `pkgutil.iter_modules` read that becomes that change when any file writes either marker.
- **Unknown object store, `@?` row** (round 10, an `escapes` row `@?.ATTR`).
  A store into an object no dotted name gives (`type(x).attr = v`): it may be any class the file defines or imports, each of which is stored into.
- **Computed module value, `!+` row** (an `escapes` row `!+MODULE:NAME`).
  A module the code reaches by a name the reading cannot resolve (`import_module(name)`, `sys.modules[key]`, an unnamed function's `__globals__`); a visible change through it binds that member, from another file, in each first-party module it may be (`*`: every name).
  Round 10: every operation on `sys.modules` writes the keys it may insert, replace, remove or restore (an unknown key, a pass, a store or a teardown is every module); `?monkeypatch` marks a key pytest's `monkeypatch` writes, which holds only when no file defines a fixture or plugin of that name.
- **Module value, `!` row** (an `escapes` row `!VALUE`).
  A use of a value that may be a module, a class or a function, in a place that is no attribute read and no call; the link resolves it and trusts no record class, `dataclasses.replace` or class read back that it may reach.
