# 4. Rules: primitives, scoping, states

> Design record by topic, compiled Nov 11, 2026, from the decision log and the research.
> Current as of Dec 10, 2026.

## As it stands

- A rule is a TOML table over one of ten primitives; a level is its own `[levels]` section and reads rules.
- Selectors have no joins, recursion or aggregation; they read three values, where a field outside its domain is `none` and an unset one `unknown`.
- A rule selects on labels (zones, tiers, roles, contexts, exports), never on a folder alone; `[conditions]` names shared selector text.
- A rule blocks or is advisory (`report`) and keeps a ledger or not (`ledger`); a rule that is off is a commented-out table.
- An unresolved end is a finding, a block or an incomplete item, never ignored; a failed producer makes its rules incomplete.
- Graph rules stand in for a hand-kept dependency list: no new package cycle; infrastructure never depends on a product, foundation never on a feature.
- Edges also cover reads past an import: a chain through a module alias, a literal loader's result, a star import, a setting-fed loader.
- A model class that a declared hook registers, by class or by literal label, is a crossing, judged like an import of the model.
- In PostHog's preset, `facade-bypass` and `core-internals` block with a ledger, `public-surface` keeps removal records, and one rule owns each coupling.
- PostHog's `unjudged-imports` blocks imports from outside into a migration, history or excluded module, so none of them relays a coupling.

## Decided

**Ten rule primitives and levels; everything else is config** (architect, Nov 4, as eleven primitives with `level`):
`edge`, `entrypoint`, `export`, `signature`, `use-shape`, `reach`, `cycle`, `layout`, `coverage`, `inventory`.
- A level is no rule: it is declared under `[levels.<name>]` and reads the rules it requires; a rule with `primitive = "level"` is a config error (`hoglint/config/schema.py`).
- No rule DSL.
  Selectors have no joins, no recursion and no aggregation.
  Anything that needs one of those is a derived-edge producer.
- Rules are TOML.
  The primitives are a closed set, and no plugin adds one (D38, then D39).
- A rule type is declared once, on its class: native mode, entities, and the keys it reads per mode.
  The schema, the plan and the test generator derive from that declaration (D53).
- The native evaluator judges every rule; the rule's class words each row it gives (D51).
  How one destination is judged from its selection, resolution, unknown type, verdict and `unless` is the table `tests/rules/judgment.txt`; how `and`, `or` and `not` carry an unknown is `tests/rules/connectives.txt`.
- A key a rule does not read is a config error (D52).
  A limit is a config error (D46).
  Set fields hold strings only and have one text form (D45).

**Projection v1: typed labels, three-valued selectors, PostHog as a preset** (agreed by exclusion, Nov 9).
- Each field declares its domain (`required_on`).
  Outside it, the value is a known `none`.
- Typos are config errors.
- A rule defined twice is an error; replacing a rule and adding or removing list items are explicit (review blockers 1 and 2).
- Product files outside the zone table fall into a default private zone.

**A side with no value** (owner, Nov 12).
A field outside its domain reads a known `none`.
A field inside its domain that nothing sets reads `unknown`.
A comparison reads them so:

| Comparison | One side `none` | Both sides `none` | One side `unknown` |
|---|---|---|---|
| `a == b` | false | true | unknown |
| `a != b` | true | false | unknown |
| `a in b`, `a startswith b` | false | false | unknown |
| `a not in b` | true | true | unknown |
| `a subset_of b` | `none` is the empty set | true | unknown |
| a bare `a` | false | | unknown |
| `not (...)` | the opposite | the opposite | unknown |

- The keyword `none` is a side with no value: `a == none` is true when `a` has none.
- Why: a rule that denies must not pass an edge because a label is missing.
  So a missing side differs from every value, and only `unknown` stays open.
- The cost: two ends that both have no value count as equal.
  A rule that must not match third-party code says so (`dst.external == none`).
- The evaluator and the Python selector parser read one table of these cases (`tests/rules/missing_side.txt`).

**Named conditions** (owner, Nov 12).
`[conditions]` maps a name to selector text; a selector names it wherever an expression may stand, and the name reads as its text in parentheses.
- The config expands each name when it loads, so neither evaluator sees one.
- An `and` inside an `and` joins it, and so does an `or` inside an `or`, whether parentheses or a name made it: a rule stages each part of its selection on its own.
- A name is one word with no dot, and never a field, a built-in attribute, a keyword or `src`, `dst`, `edge`.
- Conditions are flat: one that names another is a config error, so a rule still reads by itself with one lookup.
- A condition no selector uses is a config error, as a key no code reads is (D52).

**How a rule is scoped.**
A rule selects on labels, never on a folder alone:
- **zones**: for example `facade`, `presentation`, registries, `internal`.
  They come from `[zones]` with `within = "products/{product}"`, so every product gets every rule;
- **tiers and roles**: infrastructure, foundation, feature, composition, proto-product;
- **contexts**: `prod`, `test`, `type_only`, `function_local`, `migration`.
  Type-only imports are out of dependencies, reach and the cascade, and in entrypoint rules (architect default);
- **exports with shapes**: see `09-contract-surfaces.md`.
- Example: the loose-type check `facade-signature` already selects `src.zone == 'facade'`, so it does not flag presentation code.

**Graph rules replace a hand-kept `depends_on` list** (owner, in principle, Nov 5, subject to a deliberation with a second opinion; that deliberation is done; confirmed by exclusion Nov 9):
1. no new cyclic directed package edge; the ledger holds the cyclic edges of the day;
2. infrastructure never depends on a product; a composition zone may use product registration;
3. foundation never depends on feature.
- `compare` prints new (package pair, edge kind, context) triples.
  No edge list is checked in.

**Which rule families block at adoption: all of them, with the existing debt in the ledger** (owner, Nov 9).

**Rule states today:** a rule blocks (`report = "blocking"`, the default) or is advisory (`report = "advisory"`: its findings show and never block), and it keeps a ledger (`ledger = true`, the default) or not.
A rule that is off (the architect, Nov 11) is a commented-out table with its reason (`own-database`, D118); there is no `off` key.

**The PostHog preset's rule scope** (D118, Nov 16).
`generated-producer` and `registry-slots` left the preset: the monorepo's own generated-files test and the registry loader check the same at run time, and neither rule had a producer.
`own-database` (no producer, a policy never decided) is off for now.
`atomic-outside-views` is retired (the architect, Nov 17, with D115): no edge read `transaction.atomic`, so it never fired, and `facade-no-state` now judges transactions in facades (`09-contract-surfaces.md`).
No rule judges a transaction in presentation; with the reference edges below, that is one selector, and the owner's call.
`migration-database` stays, slim (D117, below).

**Rows the first-ledger triage placed elsewhere** (Nov 16; the architect's answers to the triage).
- `no-product-lists-in-core` takes `public-surface`'s allowances: frozen migrations, settings naming product paths, a declared permanent interface for core.
- `no-product-lists-in-core` judges only the core registration points (the hub rule, the architect, Nov 16): the modules the preset marks `wiring = "registration"` (the Temporal worker and schedules, the query runner, the Celery schedule, `posthog/apps.py`, the Max presets).
  Core calling a product's facade elsewhere is allowed (D93); a threshold on how many products a module names was rejected, since it reports facade calls and loses the per-product Max presets.
  Limit: a new hard-coded product list in a core module that is not marked as a registration point is not caught.
- `object` as a mapping's value is an opaque payload in a facade parameter or field, as `Any` is; never in a return value.
- An edge whose end Hoglint cannot tell is incomplete in the graph rules (`no-new-package-cycles`, `foundation-direction`), and the cycle rule leaves migrations out: a migration names models as they were.
- `receiver-direction` and `get-model` read an unplaced sender and an unreadable label as incomplete, not as findings.
- `model-crossings` leaves a use to `public-surface` when that rule reports the module the code named (A5, one rule per coupling): the selector reads that module as `surface.<field>`, next to `dst` at the origin. Kept (the architect, Nov 16): a re-route through a facade drawer shows again as a `model-crossings` row, and `export-shape` flags the drawer.

**A cycle finding names the way back** (Nov 24).
The message of a cycle finding says which new dependency closes the cycle and the existing path back from its destination to its source: `the dependency a -> b closes a cycle (1 edge); way back: b -> c via f.py:12, c -> a via g.py:3`.
- The way back is the shortest path over the rule's group pairs, counted in steps; of several shortest paths it takes the one whose groups sort first, step by step, so the words never depend on the order the pairs came in.
- Each step names the place of its pair's first witness, the edge the pair's own finding takes its identity from.
- Python finds the way back next to the strongly connected parts it already finds (`hoglint/rules/graphs.py` `WayBack`), from the pairs the engine hands it once; no call goes back to the engine.
- The message is no part of the identity, so no ledger line moves.

**A use of a name the config lists is a reference edge** (the architect, Nov 17, for D115).
`[discovery] reference_names` lists full dotted names; each use of one is a `reference` edge, one per scope and attribute chain, at its first use.
- Why: core makes a reference edge for a use of a first-party class and for a name read through a module alias of an export (and, since D131, for a name read through a module alias that lives in a module the file does not import), and none for a third-party function or another first-party function, since most of those no rule reads.
  So no rule could see where `transaction.atomic` is used, and `atomic-outside-views` never fired.
- A use counts when its name resolves to a listed one, also through an alias or a re-export.
  A third-party name resolves only when `[discovery] external` reads its package.
  A declared package with no directory in the site-packages of the project's Python (D232; the interpreter Hoglint runs under before) is an unknown of the run-level rule `config:missing-external`, which names it (D190, Dec 8); like a stale name, it blocks only the change that adds it.
- The position of the use is not recorded: `use` is `attribute` when the code reads an attribute of the name, else `other`.
  A decorator's use sits at its module, with the decorated function in the `header` attr.
- A use whose name resolves to nothing makes no edge; the import's own unresolved edge is what other rules read (model repository `NS16`).
- An entry that is no definition is a `config:stale-name` incomplete item, so the run exits 2: a name that names nothing, or a re-export, whose uses resolve to the definition behind it (the architect, Nov 17; `NS18`, `NS19`).
  A misspelled entry would otherwise make the clause that reads it report nothing.
  An entry that resolves and has no use is fine (`NS17`).
  The link answers what each entry resolves to while it builds, since the rules run after it releases its fact rows.
- An empty list makes no edge and no work, so a config without the key runs as before.

**A read past an import is an edge to what it reaches** (the architect, D131, Dec 2, on the owner's direction "fix the engine reading gaps for all rules").
Four import forms reached first-party code that no edge named, so no rule judged it; the attackers of 0.3.0 used each to pass every rule.
Each is now an edge of an existing kind from the reading module to the object it reaches, so every rule that reads that kind sees it, with no rule or config change.
- **An attribute chain through a module alias** is a `reference` edge when what it reaches lives in a first-party module the file does not import itself: a submodule reached through a parent package (`import products.x.backend.facade.api`, then `products.x.backend.logic.f()`), or a name the module re-exports (`labels.label_for`, where `labels` imports `label_for` from a product).
  A name the module defines itself is the use of the module's own import, which stands for it, as before; so is a name the module does not bind (`api.missing()`).
  The file's own import of the module a name lives in stands for the read only when the read sees that import (its scope, or one around it) and the import's edge is in no context the read is not in: an import under `if TYPE_CHECKING:` or in another function does not.
  An alias of an export module keeps its edge for every name past the module (round 2, Nov 17).
  `getattr(alias, "name")` with a literal name reads as `alias.name`.
- **A literal loader's result**: `importlib.import_module("m").f` and `getattr(importlib.import_module("m"), "f")` are a `dotted-path` edge to `m.f`, next to the loader's own edge to `m`; so is a loader under an import alias (`from importlib import import_module as load`, then `load("m").f`).
  The extractor writes a literal `getattr`'s step as `.f` in a string's escape path, as it already did in a name's chain.
- **A star import of a first-party module** is one `import` edge per name it binds (its source's `__all__`, else its public names with those of its own star imports), at the star's line, with the `star` attr, as an export module's star import already was.
  Outside an export module, a name the importing module binds itself is left out: the link reads a module's own bindings before its star imports.
  A source whose names cannot be read (an `__all__` it computes, or a star import of its own that cannot be read) is one unresolved `import` edge to `<source>.*`: an obligation, never a clean result.
  A third-party source is not read, as before.
- **A setting-fed loader** (the Django pack, `django.setting-loads@1`): `import_string(settings.X)` or `importlib.import_module(settings.X)`, with `settings` Django's and the loader under its own name or an import alias, is a `dotted-path` edge from the caller to what the setting holds, when `X` has exactly one binding in the settings modules, at module level, and it is a plain or annotated assignment of one string literal (`X = "..."` or `X: str = "..."`); the edge's `setting` attr names `X`.
  The extractor's `binds` fact counts every binding of a module-level name by any form: an assignment or unpacking, a `for` or `with` target, `except ... as`, a walrus, an import, `def`, `class`, `del`, a capture pattern, and a store under `global` in a function. A star import counts as none (a written limit).
  A setting no settings module binds takes Django's default (`django.conf.global_settings`), when the run reads Django's sources.
  Any other setting is an unresolved `dotted-path` edge at the call: one with any other binding (two settings modules, a branch, an unpacking, a loop target), bound to anything but one literal (a list, an environment read, a call), changed by `+=`, or bound nowhere.
- Why at the edge and not in a rule: the forms are ways to name an object, and every rule that reads names was blind to them, not only the crossing rules or the locks.
  An entrypoint rule with `uses_at_import` judges a use once at a reported import (`module.name` after a reported `import module`), so a reported import does not gain a second row; the use hands its export offer to the import's row.
- Written limits: a module bound to a local or an attribute and read later (`m = import_module("x"); m.f`), `__import__("a.b").b.f` (the extractor does not tell whether it got a `fromlist`), a name a module `__getattr__` serves that is no lazy map, a computed string, a setting read in any other way (`settings.X[0]`, `getattr(settings, name)`, a local), a value set at run time (`override_settings`, a test's settings fixture, a settings module the config does not name), `exec` and `sys.modules[...]` reads.
  A loader handed a computed value outside these forms keeps its existing reading: `importlib.import_module` is a `dynamic-imports` item; `import_string` makes the file's module-naming strings path places, and no item.
- The model repository's cases: `RF01` to `RF05`; `tests/native/test_read_gaps.py` holds each form and its clean neighbour.

**A module whose own imports no rule judges is no relay** (the architect, D140 and D141, Dec 2, on the owner's direction "fix the engine reading gaps for all rules", with the locks as plain rules).
The rules leave a migration out by context and frozen history by label, and discovery leaves an excluded file out of every rule.
A helper there may import any product's internals, and code that imports the helper took them in where no rule looked: the attackers of 0.3.0 passed every lock with a `_helpers.py` in a product's migrations package, a ClickHouse migration helper, a `_` module in a core Django migrations package and a file in an excluded eval tree.
- **The engine reads two facts of a module** (D140): `excluded`, true when `[discovery] exclude` holds its file, and `module_context`, where its own code runs (`test`, `migration` or `prod`, with `type_only` for a stub), from its path and `[discovery] tests` and `migrations`.
  Both are built-in endpoint attributes that read the path and the config only, as `door` does, so the change predictor needs nothing new.
  Core names no framework: the migration context is core's `[discovery] migrations` list.
- An excluded file stays what it was: names resolve through it and no edge starts there.
  An import of it was always an edge; what it lacked was a rule that asks where it lands.
- **The PostHog preset's `unjudged-imports`** (D141), blocking and ledgered: code outside the migration context and not labelled history may not import a module in the migration context, labelled history or excluded (`import`, `reference` and `dotted-path` edges, judged at the module the code names).
  Migrations and history may import each other; no dotted path in a test is this rule's, and a test's patch target is `wiring-watched`'s.
  Tests are judged, since `public-surface` judges them too and a relay in a test passes the same rules.
  An unresolved import is an unknown row here, as in `prod-imports-test`: the module it names cannot be told.
- One rule for both classes: an excluded file and a migration are the same hole, a module whose own imports no rule judges, so they get one question.
- A config that excludes files and has no rule that reads `excluded` still has the bridge: a written limit of exclusion, as for a context a rule leaves out.
- On the PostHog snapshot of Dec 2 the rule adds 53 ledger lines in 21 modules and moves nothing else: 48 into the excluded eval trees (39 from tests), 4 into `posthog/rbac/migrations`, 1 into `posthog/clickhouse/migrations`.
  Whether tests that import the eval trees by design belong in the ledger is open for the owner.
- The model repository's cases: `RY01` to `RY03`; `tests/native/test_relays.py` holds each relay and its clean neighbour.

**Writes the Django pack reads on a model use** (the architect, Nov 17, for D115).
- The write vocabulary holds the async twin of each write (`abulk_update`, `aget_or_create` and `aupdate_or_create` were missing).
- `save` and `asave` write one instance and no manager chain has them, so the flow shape (`flow_shape`) does not show them.
  A use whose value one of them is called on, in its own chain or by a later use of the local it is assigned to, gets the attr `instance_write` (`save`).
- Considered and rejected: `save` in the write vocabulary.
  The flow shape is the label `model-crossings` ledgers, so a cross-package save on a local would change label and move ledger lines of another rule.

**A reach stops at a denied module, unless it says otherwise** (Nov 12).
A `reach` reports each denied module it meets and does not enter it, whatever the order of the imports.
With `through_denied = true` it goes on through a denied module, so every denied module on a chain past the first is reported too, each with its chain.

**An attribute a producer could not tell reads unknown** (Nov 12).
An edge's `unknown` attribute lists, comma-separated, the attributes its producer could not tell.
A rule reads each of them as `unknown`, never as a missing value.
The Django pack uses it for `setting`, the name of the setting a string of a settings module sits in.

**A name the config writes out in full must exist** (Nov 12).
A literal path of an assignment that no file has, and a symbol an assignment or an export names that no symbol has, are incomplete items of `config:stale-name`.
The config loads before the tree is read, so only a run can tell.

**An edge attribute a selector reads is declared** (builder, D193, Dec 8, on the Dec 8 review).
`edge.<name>` reads a field of the edge (`kind`, `shape`, `use`, `label`, `context`, `resolution`, `surface`, `producer`, `ordinal`) or a declared attribute; any other name is a config error that names the closest one.
Core declares the attributes the link and core's producers give an edge (`CORE_EDGE_ATTRIBUTES` in `hoglint/config/schema.py`); a pack declares the ones its producers add in its `pack.toml`, as `[vocabulary] edge_attributes`, a union like `edge_kinds`.
The same holds for a rule cover's column (`rules.<id>.<column>`), read on each witness edge.
A test reads every attribute the model repository's edges carry and fails on one no declaration names.
- Why: a name no edge carries reads none on every edge, so a typo (`edge.resolutoin`) made a rule or a watched cover a no-op that exits 0. `src.` and `dst.` were closed already.
- Considered and rejected: declaring each attribute's type and values (an enum would catch `edge.how == 'conect'` too). Attribute values come from code, and many are free text; names are the typo that empties a rule.

**No edge attribute takes the name of an edge field** (builder, Dec 8, on the Dec 8 review, wave 2; D208).
A Django relation's kind (`fk`, `o2o`, `m2m`, `generic`) is the attribute `field_kind`, and the label a registered hook names is `target_label`, as on a relation; both were `kind` and `label`, which `edge.kind` and `edge.label` shadowed, so no selector could read them.
A `[vocabulary] edge_attributes` name that is an edge field is a config error, and the model repository's drift test fails on an emitted attribute named like one.
- Why rename at the producers, not a way to reach a shadowed attribute (`edge.attrs.kind`): nothing could read the old names, so no preset line changes, and one name per value needs no second syntax in both selector dialects.
- Rows: the edge rows of relations and registered hooks, and the evidence of a finding on such an edge, carry the new attribute name; nothing else moves.

**A policy glob that matches no file is a stale name** (builder, D194, Dec 8, on the Dec 8 review).
Each glob of an `[[assign]]` (`match` and `except_paths`), of an export's `paths` (read inside its `within`) and of a zone's `paths` (inside `[zones] within`) must match a graph module's path; one that matches none is an incomplete item of `config:stale-name`, `<glob> is named by <entry> but matches no file`.
The native labels match the globs (`unmatched_globs`), in the one glob dialect.
`expected = false` on the entry says a path of it may match nothing on purpose, and turns the check off for that entry, literal paths included.
- Why: `git mv app/sources app/connectors` left `app/sources/{vendor}/**` matching nothing; the rules that read its labels judged nothing and the run passed with exit 0. Only literal paths were checked.
- Considered and rejected: `expected = true` as an opt-in, as `[kinds]` has it. A guard each entry must ask for is missing where nobody thought of it; a rename is the common case, and an entry empty on purpose is rare and says so.

**A prefetched model is a model crossing** (Nov 16).
`prefetch` is no allowed shape of the PostHog preset's `model-crossings`: the rows a `Prefetch(..., queryset=Model.objects...)` loads are instances of the model on the consumer's objects, and the old crossings scanner counts them.
No decision had allowed the shape.

**Three import contracts of the monorepo are preset rules** (Nov 16).
They had no Hoglint rule, so a new violation would fail the old import checker and pass Hoglint.
Each reads every import, in tests, under `TYPE_CHECKING` and inside functions, as the old checker does, and each contract's ignore list is part of the rule.
- `sources-vendors-use-sdk` (`edge`): a warehouse source vendor imports no core, `ee`, `common` or product module outside the sources tree.
  The SDK may import core and products, its testing module `common`, the tree's conftest products.
- `sources-vendors-independent` (`reach`): the members of the sources tree (each vendor, the SDK and the conftest; field `source_vendor`) do not import each other, directly or through other modules of the tree.
  An import of the SDK is no path: the vendors share it.
- `webhook-consumers-use-facade` (`edge`): a product's webhook consumers module imports product backend code only through a facade.

Their limits, in plain words:
1. The independence rule follows a chain only inside the sources tree.
   A chain that leaves the tree starts with a finding of `sources-vendors-use-sdk`.
2. A webhook consumers module that imports a test module of a product is `prod-imports-test`'s finding, not this rule's.

**`migration-database` is slim: the repo's own migrations only** (owner, Nov 16, D117; it replaces the stage 2c reading of third-party migrations).
The monorepo's Django test stays the authority for the migration graph; Hoglint's rule is early feedback.
- The Django pack reads no migration of an installed third-party app, even where `[discovery] external` gives the run its sources; a dependency key into such an app makes no node and no edge.
- A key list in a `Migration` class body that Hoglint cannot read (`dependencies += [...]`, a computed value) is an unresolved edge, and the rule reads an unresolved edge as incomplete: never silent, never a block.
- The old parity tool (`bin/parity`, removed Dec 7, D170) explained an edge or a crossing of the Django test that has a third-party app at either end by D117, checked per item: the app's module is no first-party module or package.

Reading a package from `[discovery] external` still gives its models and the names it re-exports to every other rule.

**Two couplings the engine places** (Nov 16).
- A module-level function that hands one of its parameters on to `<signal>.connect(...)` is a hook, found in the code like the configured ones: a call of it is an `installs` edge from the caller's module, the callback's entry module.
  Only a Django signal's `connect` counts; a database driver's `connect` makes no hook.
- The `surface` endpoint of an edge that resolves to library code reads as the graph module the code names, when one names it: a patch target `products....module.client.send` is the product module's, since the test depends on that module binding `client`.

**Locks A and D are rules** (owner, Dec 2; D132).
- `facade-bypass` (lock A; architect, D139): code outside a package names an object that the export of the object's own package hands to it, through some other module: the package's internals, a core module that re-exports it, or another package's export.
  - Judged at the origin with `offered = true`, so respelling takes nothing new and a relay hides nothing: another product's facade (Dec 1 attack A2), a core re-export (the limit D129 kept), a module the rules leave out as history (A4).
  - Allowed: the object's own package's export (`surface.exported and surface.package == dst.package`), and the allowances of `public-surface` (settings, registration points, permanent interfaces for core production code); a dotted path in a test other than a patch target (D152) and a registration (`registered`) are no rows.
  - Blocking, with a ledger. The growth key is the identity, so every new bypass is growth and a removed one pays for none (attacks A6, c07).
  - The fix is always safe and the author's alone: import the name from the export the finding names.
  - The finding names the export: `<module> names <object> through <surface>; <export.name> hands it out to it`.
- `core-internals` (lock D; architect, D139): core names a product object that no export of the product hands to it, judged at the origin (a core re-export is the same coupling as the product's path).
  - Blocking, with a ledger; tests included (owner, Dec 1): a test's import of a product internal is a row.
  - Of a test's `dotted-path` edges, these rules and `public-surface` judge only patch targets (`edge.role == 'patch-target'`; owner, Dec 3; D152, which supersedes D143 for patch targets). A test that patches another product's internals depends on them as much as one that imports them; the clean fix is to patch through the product's export. In a test, a patch target that names a module of the test's own package is allowed too (production code that patches gets no such allowance, `PS29`), since these rules judge at the origin and a product test patches a name where its own module looks it up. Every other dotted path in a test stays out: a target held in a constant (the producer gives it the role `literal`), a test's data, an `import_module` or `import_string` string.
  - `offered = false`: an object the product's export hands to core is `facade-bypass`'s, so one rule owns each coupling. A module object whose facade exports one of its names is then a bypass, never a free pass (D3).
  - Allowed through the product's own export only, as `facade-bypass`; a relay through another product's export is a row.
  - The growth key adds `src.testcode`, so a test's coupling never pays for a new one in production code (D8).
  - A registration (`registered`, D130) is no row. Its fix is a facade function of the target added in the same change.
  - It never becomes a ban on every core-to-product dependency: a use through the product's export is clean.
- `public-surface` keeps its role with `offered = false`: what an export offers is `facade-bypass`'s.

**`offered`** (architect, Dec 2; D139).
An entrypoint rule with `offered = true` keeps only the rows an export offers (`src/link/rules/offers.rs`); with `false` only those no export offers; each row then names its offer.
- The filter runs after `uses_at_import`, so an import row carries the offer of a use judged at it.
- An export offers only objects of its own package (`[roles] group`), also one an assignment gives the package from outside its directory (attack A5); with no group role, objects under its own `within` root.
- A row whose edge resolves to nothing has no offer, and both filters keep it: whether an export offers it is unknown, not no, so the rule's `on_unresolved` judges it (D142).
  `facade-bypass` then reports an unresolved end too, beside `public-surface` or `core-internals`.
- `explain edge:` prints each row's offer and whether the rule keeps it; it judges only the edges of the edge's own module, where every input of the row's offer lies.
- `[roles] group` must be a module field (`on = "module"`): an offer reads each module's package, and the field gets its column even when no selector names it.

**A model class registered into another package is a crossing** (the owner, D100; built Dec 1).
A product that hands its model class to a core registry (`register_model("widget", Widget)` in its `ready()`) makes core work with the class without an import, so no rule saw the coupling.
- A model class that a call of a declared hook hands on, in any argument and in a list or tuple of names, is a `reference` edge with the shape `registered`, from the hook's module and def to the model.
  Its site is the call: the caller's file and line, which is also the file whose item makes it.
  Its surface is the name as the caller wrote it, and `hook` and `caller` attrs name both ends.
- So the crossing rules judge it as they would judge the hook's module naming the model: past the export, `public-surface` reports it and `model-crossings` leaves it there (one rule owns each coupling); through an export, `model-crossings` judges the shape `registered`, which no preset allows.
- `core-internals` and `facade-bypass` do not judge it (D130): the product initiates the coupling, core does not reach in.
  A hook in the model's own package crosses nothing.
- For a class argument, no config key turns it on: a model is never a callable, so the `callables` of a hook do not decide it, and the `[django] hooks` list already names the registration points.
- A hook that names the model by its Django label instead of by class (`register_file_system_type("experiment", "experiments", "Experiment")`) needs its table to say which arguments hold the label: `app_label` and `model_name`, by keyword and position, like `callables` (D154).
  A call, or a decorator, whose two arguments are string literals registers the model the label names, resolved as `get-model` resolves a literal label: the same edge, with the model's qualified name as its surface (core reaches the class through the app registry, not through an export) and the label in a `label` attr.
  A call whose label Hoglint cannot read (an argument that is no literal, or that the call does not pass by its keyword or position, also behind a `*` or in a `**` argument, or a label that names no model) is an unresolved `registered` edge from the hook, so the call is incomplete, as `get-model` makes an unresolved `model-label` edge.
- A model is a class that subclasses Django's `Model`, read through the class index.
  A name that resolves to nothing, a variable or a parameter is data, as for any other data argument of a hook (Nov 17); it makes no row.
- A hook that cannot be resolved makes no row either: its `installs` edge is unresolved already, so the call is incomplete.

**A call through an instance attribute the class types is a call of that class's member** (the architect, Nov 16).
In a method, `self.family.register(...)` names the member `register` of the one class `self.family` holds, so a call whose last name is a hook's but that resolves to such a member is no hook call.
The extractor records what each method assigns to attributes of its first parameter; the class is read from the attribute's annotations (in the class body or on an assignment), else from every value the class assigns it: a call of a class, or an item of a module-level container whose annotation (`dict[K, V]`, `list[V]`, `tuple[V, ...]` and their `typing` and `collections.abc` names) or literal items give one class.
Only the class's own body and methods count, never a base class or code outside the class.
Anything else stays unresolved, and so incomplete: a static or class method, a nested function's `self`, two classes, a value it cannot type (a function's result, an assignment by unpacking, `+=`, a loop or `with` target, one in a function the method defines), an attribute the class also defines as a method or property.
A member is named by its class (`Family.register`).
A hook the config names through a module-level instance (`registry.console.register_moved_page`, `console = ConsoleRegistry()`) is a method of the instance's class: a call that resolves to that member of that class is a call of the hook.
A call that resolves to the member of a class the instance's class inherits, or of any class when the instance is no call of a class Hoglint can tell, may reach the hook too: it is an unresolved `installs` edge, so incomplete, never clean.
A same-named member of an unrelated class is no hook call.

**A receiver with no sender listens to its signal** (the architect, Nov 16).
`@receiver(signal)` or `signal.connect(fn)` with no `sender` is a `signal` edge to the signal itself: the module that defines a signal is what fires it, so `receiver-direction` and `wiring-watched` read the signal's package as the sender's.
A receiver on Django's or Celery's own signals goes to third-party code and crosses no package; one on a core or another product's custom signal crosses.
A signal that does not resolve leaves the edge unresolved, as a variable sender does.
A `.connect` whose signal cannot be told is unresolved too (t30, round 11 item 14): in a file that imports a `signals` or `dispatch` module, a `.connect` on an expression (`getattr(signals, name)`, a subscript, a call's result) or on a name that resolves to nothing may be a signal's, so `receiver-direction` and `wiring-watched` go incomplete and the calling module's group cannot pass.
In a file that imports neither, such a `.connect` is taken for a driver's or a client's (`psycopg.connect`, `Client(...).connect()`); a name that resolves to anything other than a signal is no signal.
So is a `.connect` whose call hands no receiver: no positional argument, no `receiver=` and no `**` (`self.reader.connect()`), since `Signal.connect` requires one; a `*` argument may hand it, and a `.connect` the extractor records no arguments for stays unresolved.
A `connect` in a hook's own body (a module-level function that hands its parameter on to it) has the attr `hook`; `wiring-watched` does not ask for that module, since the hook's callers are placed as `installs` edges.

**A loop variable bound over a literal sequence takes each of its values** (the architect, Nov 16).
In `for model in RULE_MODELS:` the extractor gives a watched call in the loop's body one `calls` row per value, with the variable replaced where the call passes it as a whole argument, so each `post_save.connect(..., sender=model)` is one placed signal edge per sender.
The sequence is a tuple or list literal, written in the `for` or bound to a name the file binds exactly once, in the module or in the loop's own scope.
Anything else stays as written, and so unknown: a name bound twice or by anything but that assignment, a list whose attributes the file uses (`X.append(...)` can change it), a starred element, a loop variable the body binds again, a call in a lambda or a comprehension (it runs later), an empty sequence, and more than 64 rows for one call.

**A package with a declared door reads `door`** (architect, D107, Nov 12; built Nov 16).
`door` is a built-in attribute of a module: true when an export's `within` holds its path.
- It reads the path and the config only, as a zone does, so a change that adds or moves files needs nothing new from the change predictor.
- A rule that guards the way into such a package selects `dst.door`; no list of package names stands in the rule.
- The other reading, "a package that has a module an export covers", depends on which files exist anywhere in the package: rejected.
- A directory without `__init__.py` reads it from the path that labels it; a third-party module reads `none`.
- An export with an empty `within` holds every path, so every module reads `door` as true.

**A string is a path only where the code holds one** (Nov 16, from the first-ledger triage).
A string that names a module is a `dotted-path` edge in a sink or a path place, and text anywhere else.
- Sinks: a patch target; the first argument of a loader or of a callee `[discovery] path_callees` names (by last name, or by last dotted parts such as `patch.dict`), and an element of a list or tuple there (an argument vector, as in `python -m`).
  A string there is an edge also when it names nothing.
- Path places: a module a pack names as one whose strings are all paths (the Django pack's settings modules, from `[django] settings`), a value of a module's lazy (PEP 562) map, a string whose text a loader or a sink's callee takes as its first argument through a loop over a literal sequence (`for path in MODULES: import_module(path)`), and any string of a file that hands a computed value (a name, an f-string) to a sink's callee.
  A string there is an edge when it names a module.
- Why: the old product lint's data and its tests (`frozenset({"products.warehouse_sources"})`, parametrized product names) read as couplings and failed two products' level.
- The written limit: the facts hold no flow from a name to where the code uses it, so a file that patches or loads through a name keeps every string of it that names a module, data too.
- A computed value is anything but a string literal or a name bound to an object (a class, a function, a module, a container): a subscript, a call, an f-string, a `+`, a `%`, a `.format`, a name of the file's own scope, an imported name whose value the link cannot read. An imported string constant (`patch(TARGET)`, `from m import TARGET`) is read as its text, a sink. A call through an import alias of a patch callee (`from unittest.mock import patch as p`) is a patch callee (Dec 8, D195).
- A computed value's literal head (`f"a.b.{x}"`, `"a.b." + x`, `"a.b.{}".format(x)`), cut at its last dot, is a `dotted-path` edge with `literal = "head"` to what it names, so a closure holds that module even when the leaf is unknown. The tach map does not count it (Dec 8, D195).
- Unknown is never clean: a computed value the file cannot answer is an unresolved `dynamic-import` edge at the call, as a loader's is, so `dynamic-imports` goes incomplete. It cannot answer when the value is built at run time (no list, tuple, set or dict: their items are read one by one) or imported with a value it cannot read, its head names no first-party module file and no third-party name, no string of the file names a module, and the callee is a name the module binds, imports or has as a builtin, not a method of a local value (`self.client.patch(url)`); a patch callee must resolve to `unittest.mock.patch` or `mock.patch` (Dec 8, D195).
- A value the link can read statically is no computed value (Dec 9, D217): an f-string that starts with a field is read piece by piece, a field being `X.__name__` of a first-party module, `C.__module__` of a first-party class, the file's own `__name__`, or a file-scope constant assigned one of these (`MODULE = mod.__name__`). Read whole, it is a `dotted-path` edge to the path it names; read up to a field it cannot read, that text is the head. Either keeps `literal = "head"`, so the closure counts it and the tach map does not. The extractor decides the scoping: a field's root bound by a function around the call, the class body it sits in or a loop around it, a constant the file binds more than once (anywhere, `global` too), a conversion or a format spec leave the field unread. A function's or a class's `__name__`, a module's `__module__`, a third-party class, a name bound in more than one branch and a loader's argument are not read. Nor is a field whose root any scope declares `global`, a root or constant a function rebinds through `global`, a name bound more than once by any module along its import chain (`facade.Thing` from two branches), `X.__name__` of a module that binds its own `__name__` (any assignment or `global`), and `C.__module__` of a class whose body binds `__module__`; the file's own `__name__` counts a `global` assignment too (D217, PR #48 review).
- An argument that is an object is no path (Dec 9, D218): an imported name a first-party module binds once to a call of `dict`, `list`, `set`, `frozenset` or `tuple` (a name it does not bind itself, through `global` either, and that none of its star imports can bind: a star source whose names cannot be read may bind it), and a conditional whose two branches are each a local value or an imported object (`setattr(config.auth if test else config, name, value)`).
- A loader call in a module `__getattr__` whose argument is built only from a lookup in a module-level dict is read (Dec 10, D219): one resolved `dynamic-import` edge (`argument = "lookup"`) to each module the call can load, and no unknown. The argument may be the value (`_MAP.get(name)` with one argument, or `_MAP[name]`, written in the argument or in a local bound once to it), a local bound once to it, a literal, a module-level string constant bound once, `+` and plain f-string fields of these, and one pick `a if value.startswith("text") else b` (or `not`), which the link evaluates per value; a relative text is anchored as D220 anchors a relative literal, and stays unread under any other package. A lookup that finds nothing gives `None`, and no module loads by it, so the key does not matter; only where an f-string would spell it into a module the snapshot has (`f"pkg.{value}"` and a `pkg/None.py`) does the call stay unread; a relative one is anchored at the package before that check. It stays unread, with its unresolved edge, for anything else: a second lookup, even in the same map (two values the reading would only pair with themselves), an argument past its budget (256 expressions walked or 256 pieces), a default (`.get(name, "x")`), the key or another parameter in the path, a local bound twice (an `if`/`else` that builds the path another way), a pick on anything but the value, a prefix bound twice, a map bound twice, written into (`_MAP[k] = v`, `.update`, `del`), handed to anything but a read (`.get`, `.keys`, `.values`, `.items`, `[k]`, `in`, `*_MAP`, a loop, `sorted` and the like when the file does not bind them), rebound through `global` or stored into from another file, a map another file can reach and so change in place (an import of its name under any alias, a read through a module alias such as `lazy._MAP`, a star import that may bind it, the module used as a value), a map with a value that is no string literal, a file with a star import or code that may bind a module-level name with no assignment (`globals()`, `exec`), and a call in a lambda, a comprehension or any function but the module-level `__getattr__`. A constant imported from another module is read only when that module, and each module along the import chain, binds it once and nothing rewrites it: no `global` write in a function (any form), no other module-level form, no write from another file (`prefixes._B = "x"`), no change through a module value, no star import that may bind it; D195's imported constant, D218's imported container and D217's constants take the same check (PR #50 review).
- A relative literal with the file's own `__name__` as the package (`import_module(".api", __name__)`, or `package=__name__`) is read (Dec 10, D220): in a package's `__init__`: one resolved `dynamic-import` edge (`argument = "literal"`) to the module Python's `resolve_name` gives, anchored at the package, the module `from . import api` names. It stays unread when the module binds its own `__name__` (any assignment, `global`, a star import that may bind it), another file writes it (`pkg.__name__ = "x"`) or a change through a module value may replace any name of the package, a scope around the call binds `__name__`, the package is anything else (`__package__`, a literal, a name), or the file is a plain module (Python anchors at the module itself, which is no package).

- A loader call in a declared registry loader that imports the name its caller passes is read (Dec 10, D221): one resolved `dynamic-import` edge (`argument = "registry"`) to each file of the registry or registries the config declares the function on, and no unknown; the function's own module is no member. The `[registries]` entry is the claim that the function loads one of those files, so the name its callers pass does not matter, and a call of the loader needs no registry name: any computed name is declared, and a literal is declared when it names a registry or is one of the files. One loader may sit on several registries this way. The argument must be the loader's one argument, in the function's own body (not a lambda, a comprehension or a nested def), and fit the glob: a value the function was handed alone (a parameter the function binds nowhere else, or a call whose positional arguments are all such parameters), or a literal head, one such piece and a literal rest that spell the glob's one wildcard segment (`f"products.x.sources.{name}.source"` for `products/x/sources/*/source.py`, `+` too). For the second form no module of the snapshot with that head and that rest may be outside the glob, so a piece with dots cannot load one either. It stays unread, with its unresolved edge, for anything else: a head or rest that can leave the glob, two pieces, a module of the snapshot the shape spells outside the glob, a local (a path built in the function and handed on), a parameter the function binds again, a package argument or a keyword, an import in a function the loader calls, and a function no registry declares. A loader whose callers pass a registry's name (`load_product_modules("routes")`) builds the module's name in a way the link cannot read and keeps today's reading: a call needs a literal registry name.

**Unresolved names:** the default is a `finding` with an `unresolved-*` kind, after a `not-applicable` state.
A producer failure makes the rule incomplete.
Never `ignore` (architect default, Nov 4).

## Why

- Primitives plus config: the 54 rules of the five tools mapped to 11 primitives (47 mapped, 3 dropped, 4 plugins).
- Before a rule counts as "config", it needs a re-derivation of the old tool's output, not only a schema fit (lesson from a second opinion's review, Nov 4).
- Graph rules: `depends_on` never prevented cycles (one strongly connected component of 41 products, 43 two-way pairs at the time).
  It is admission control, not isolation, and no dependency owner signs it.
- All families block: the ledger is generated, so blocking adds no second config.
  An advisory rule turns into a batch burndown, which the prior art warns about (FindBugs and Infer: a fix rate near zero for batch reports, against over 70 % for findings on the diff).
- A rule type declared once: the same facts were restated in seven places, and each fix corrected one copy (a review of the evaluator's structure, Nov 10).

## Considered and rejected

| Idea | Why rejected | Who, when | Source |
|---|---|---|---|
| Keep a hand-kept `depends_on` edge list | 425 to 700 edges since August 2026, and nobody reviews it | By exclusion, Nov 9 | `docs/research/depends-on.md` |
| A rank field (infrastructure < foundation < feature) | Cannot express same-rank bans, audiences or cycles | Round 3, Nov 6; by exclusion | `docs/research/exports-and-shapes.md` |
| "Core gains no product dependency" | Too blunt: composition and legacy code live in the core package | Second opinion, round 2, Nov 5 | `docs/research/depends-on-second-opinion.md` |
| New families start advisory | Batch burndown | Owner, Nov 9 | not published |
| Automatic demotion to advisory by a noise budget | Weakens explicit policy; the 10 % threshold was borrowed, not measured | Second opinion, Nov 9 | `docs/research/prior-art-second-opinion.md` |
| "Most-specific glob wins" | No demonstrated need | Second opinion, Nov 9 | `docs/research/prior-art-second-opinion.md` |
| A rule DSL or a general query language | Only specialists write them (QL, Cypher) | Architect, Nov 4 and Nov 9 | `docs/research/data-model.md`; `docs/research/prior-art.md` |
| Rule grouping (one verdict per label class) | Three holes found by reading; a whole class of bugs | Deleted in N1 (architect) | `docs/history/decision-log-2.md` |
| Ruff-style per-file ignores for migration debt | They also exempt future violations in those files | Second opinion, Nov 11 | `docs/research/second-opinion-ledger.md` |
| A registered model as a new edge kind with its own rule | The coupling is the one an import of the model makes; the crossing rules already judge it and a second rule would own the same coupling twice | Builder, D100, Dec 1 | `docs/history/decision-log-3.md` |
| A `models` key on a `[django] hooks` table that names the arguments that hand a model | A model is no callable, so no argument needs declaring, and every hook would need the key by hand (the PostHog config declares `register_model` with `callables = []`) | Builder, D100, Dec 1 | `docs/history/decision-log-3.md` |
| One `model_label = ["app_label", 1, "model_name", 2]` list on a hook table | The order of items would carry which argument is the app label and which the model name, and one list cannot say "keyword only" for one of them; two keys keep the shape `callables` has | Builder, D154, Dec 4 | `docs/history/decision-log-3.md` |
| A reference edge for every name read through any first-party module alias (D131) | A name the module defines is the coupling its import already names; the edge would double the import's row in every edge rule without `uses_at_import`, with a new identity per function | Architect, D131, Dec 2 | `docs/history/decision-log-3.md` |
| Leave out a star-bound name an export module binds itself too, as outside export modules (D131) | An export module's hand-outs read every star edge today; changing that moves export rows no attacker needed | Architect, D131, Dec 2 | `docs/history/decision-log-3.md` |
| `import_string` as a core dynamic loader, so every computed call is a `dynamic-imports` item (D131) | A framework name in core; and a far wider change than the settings-fed form, left for the owner | Architect, D131, Dec 2 | `docs/history/decision-log-3.md` |
| Fix the forms in the locks (offers, origin rules) instead of the edges | Every rule that reads names was blind to them, not only the locks; and the locks' own design may change (Codex v4, decision 1) | Architect, D131, Dec 2 | `docs/history/decision-log-3.md` |
| An import of an excluded first-party module as an unknown or incomplete row in core (D140) | The engine knows where the import lands (it resolves names through the file); an unresolved edge would drop that, and the rules that read an unresolved edge as incomplete (the cycle and direction rules) would fail every PostHog run on the tests and commands that import its eval trees by design. A fact the rules read, and a rule that asks the question, keep the destination and make a row | Architect, D140, Dec 2 | `docs/history/decision-log-3.md` |
| Keep excluded files in the graph and drop them only as rule sources (D140) | The relay's own import would still be judged by no rule, so a rule judged at the module the code names still passes the bridge; and every excluded file's edges would join every table, with a source filter in every primitive | Architect, D140, Dec 2 | `docs/history/decision-log-3.md` |
| Give the migration context only to the files Django loads (the numbered migrations) | A file that holds a `Migration` class keeps the context whatever its name, a ClickHouse helper is history by label, not by context, and the helpers migrations share would move into every crossing rule as new rows | Architect, D141, Dec 2 | `docs/history/decision-log-3.md` |
| Label the migration packages `history` too, so the rule reads one preset field | The same globs in two lists of the preset; a migrations path added to one only would pass silently | Architect, D141, Dec 2 | `docs/history/decision-log-3.md` |
| Count migration-context rows of modules with no `Migration` class in the locks | The hole is every rule's, not only the locks'; a ClickHouse helper and an excluded file would stay open; and the locks' own design may change | Architect, D141, Dec 2 | `docs/history/decision-log-3.md` |
| The registered edge sited in the hook's file | The hook's file never names the model, the caller's file is what a person changes, and the caller's item makes the edge | Builder, D100, Dec 1 | `docs/history/decision-log-3.md` |

## What would change the answer

- The second opinion's test for a scope: "Would this code remain acceptable here after the migration is finished?"
  Yes: scope the rule.
  No: it is debt.
  Unclear: keep the rule out of enforcement.
- A cycle graph measured on real imports.
  The cyclic-edge count of Nov 5 was taken on declared dependencies.

## Open

- **Ruff-like rule codes** (preset rule codes, engine diagnostic codes, `hoglint rule <code>`): proposed Nov 5, not decided.
- **A warn severity.**
  tach has one; Hoglint's nearest is an advisory rule, whose findings show and never block.
  The question (Nov 9): was a warn state considered, or must every state be deterministic?
  No answer is recorded.
- **An `experimental` state** (from the second opinion) is not specified.
  The advisory `check --changed` (agreed in the prior-art round) is built: it shows only what the touched files show and always exits 0.
- **Rule renames:** a `renamed_from` key was proposed for the owner to decide.

## Sources

`docs/research/data-model.md` (sections 7, 11, 12, 15, 16, 19); `docs/research/depends-on.md`; `docs/research/exports-and-shapes.md`; `docs/research/adversarial-reviews.md`; `docs/research/prior-art.md`; `docs/research/prior-art-second-opinion.md`; `docs/history/decision-log-2.md` (D38, D39, D45, D46); `docs/history/decision-log-3.md` (D52, D53); `docs/research/second-opinion-ledger.md`; not published (the design page, the progress log).
