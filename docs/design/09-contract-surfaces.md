# 9. Contract surfaces: what an export hands out

> Design record by topic, compiled Nov 11, 2026, from the decision log and the research.
> Current as of Dec 10, 2026.

## As it stands

- An export is a declared public surface with a required shape policy; PostHog calls a product's export its facade.
- Shape is checked recursively through fields, signatures, bases and re-exports, so a denied kind such as a model fails even inside a dataclass.
- A module hands out its `__all__`, `import x as x`, lazy names, star imports, rebinds, and every import when it has no top-level function.
- What Hoglint cannot read as handed out is unknown, an `export-unknown` row, never clean.
- On a contract surface every signature slot is judged, builtins included; `Any`, `object`, a bare `dict` or no annotation is unknown.
- `Any` as a mapping's argument is an opaque payload: allowed in a parameter or a field, a finding in a return value.
- A handed-out class's fields count wherever it is defined; aliases, `TypeVar`s and functional `TypedDict`s are judged by what they stand for.
- `[shapes.contract]` is one policy with two reporters, `facade-signature` and `export-shape`, and each slot is reported once.
- Which core models may cross a contract is a named list in the preset, never "any model core owns".
- `facade-no-state` reports a write, a transaction, a row lock or a read across teams in facade code; a read by id or team passes.

A PostHog facade (`products/<name>/backend/facade/`) is one export in Hoglint's terms.
The engine's word is `export`; "facade" is a name in the PostHog preset (D48).

## Decided

**An export is a door plus a shape** (round 3, Nov 6; a core concept, owner, Nov 6; agreed by exclusion Nov 9).
- A named export has symbols or paths, an audience, and a mandatory shape policy.
  An export without a shape policy is a config error.
- Shape is checked recursively (fields, signatures, bases, through re-exports).
  `Result(model: Team)` fails even inside a dataclass.
- Presentation splits into `registration`, `presentation-adapter` (by base class plus an audience; owner, Nov 9) and private code.
- An export can name its members exactly with `symbols`: only the listed symbols are in it, not the classes that inherit them (T3).
  An export by base class holds every subclass too, so a viewset that uses a listed mixin is itself an adapter.
  The PostHog preset uses `symbols` for viewsets that have not moved to `presentation/` yet: they may use the five access-control mixins and nothing else.
  The five names are a closed list.
  A sixth needs its name added to that export in the preset, through code-owner review like any other policy line.

**The public surface is first class in the engine** (owner, Nov 10; D48).
The owner's principle: a facade, or whatever other patterns call it, is a first-class concept.
It was built as phase N3b in the Hoglint repo (7f26c49, then fix rounds up to 4719fd5, verified on Nov 11).

**What "hands out" means** (architect, D62 point 4, D64):
- `__all__` in every literal form, and a form built from a module-level literal such as `sorted(_LAZY)`;
- `import x as x`;
- `import a.b as name`, when a clause holds for `name` (Nov 12); a plain `import a.b` binds `a` and hands out nothing;
- lazy names;
- every import of a module that has no top-level function, except a name the module's own code uses (D64).
  That exception removed 86 findings; 60 of them were the `frozen` decorator reported as part of its own module's contract.
- An unreadable `__all__` leaves an unresolved marker.
  So does a handed-out import that resolves to nothing, such as a relative import above the top package: its edge keeps the name it binds (Nov 12).
  A star import hands out its source's names: its `__all__`, else its public names with those of its own star imports, never a name a `from __future__ import` binds (N3b review, items 4 and 5; Nov 13).
  In an export module each name a star binds is an import edge of its own, resolved as a named import of the name, at the star's line, with attr `star`; the star's own edge stays.
  So a star hands out what the same names imported by name hand out, to every rule.
  A star whose source, or a source it star-imports, cannot be read hands out `*`, and the export rule reports it as an import that did not resolve.
- A top-level assignment of one bare name to a name or an attribute chain that resolves, whole, to a class or a function (`NotFound = errors.NotFound`, `Status = Run.Status`) hands that class or function out under the new name, by the clause of a definition: when the name is public or `__all__` lists it, whether or not the module has a function (Nov 13).
  A class nested in a class counts.
  In an export module it has an edge of the kind `rebind` (`binds` the name), so no rule that reads imports sees a second edge for one name; the export rule, the copies for the signature rule and `handout_zones` read it.
- Every name a readable `__all__` lists is accounted for (Nov 13): a def or a class, an import or another hand-out edge (lazy, star, `rebind`), a constant expression, or a type alias judged by its expansion.
  Any other listed name is unknown: the export rule reports `export-unknown` for it.
  A def or class with a leading `_` that `__all__` lists is handed out as a public one is: the export rule judges it, and in a contract module its slots get contract-mode rows.
  The signature rule reads public callables only, so the export rule judges such a def's slots in full.
- A handed-out name whose edge resolves to a first-party module-level assignment is read the same way: a constant expression (clean), a type alias judged by its expansion, or unknown (`export-unknown` on the assigned name): a `NewType`, a `TypeVar` with no bound and no constraints, a value a call of anything else makes, a lambda, a container with a class in it (Nov 13).
  A constant with an annotation is judged by its annotation, whatever its value: its rows are a slot `constant` of the name it is handed out by, judged as a type alias's are (Nov 16). The constant is a bare name the module binds once, by an annotated assignment with a value; a bare `Final` or `TypeAlias` names no type, so such a constant is read by its value as before.
  A constant expression is built only from literals; unary, binary, comparison and boolean operators; f-strings; tuples, lists, sets and dicts, starred parts too, of constants; a call of a builtin constructor (`frozenset`, `set`, `tuple`, `list`, `dict`, `str`, `int`, `float`, `bool`, `bytes`) the module does not bind, on one constant; and names of module-level constants by the same rule, followed 32 names deep, a cycle stopping.
  A type alias the producer expands (a subscript, a `|` union, the bare name of a builtin type) gets the rows of its expansion as a slot `alias` of the name it is handed out by, at the module that hands it out; the export rule judges them as any slot, and a signature rule that reads the module reads them too. A value that is both, such as `None`, is a constant.
  A name that assigns a class is followed to the class.
  Written limits: a conditional expression is unknown (the record keeps none of its parts); a builtin constructor called with a keyword or with no argument is unknown; a name that assigns another alias, or an attribute chain past a class (`Model.Status.choices`), is unknown.
- What a hand-out by star or by assignment does not read, in plain words:
  1. Star: a source that makes its names by code (`globals().update(...)`, a loop) is read by its table, so those names are not seen; `__all__ = a.__all__ + b.__all__` cannot be read, so it is unknown. A name a source binds under a condition or deletes again is read as bound. In a module with a function and no `__all__` a star hands out nothing, as a named import there hands out nothing (D64). Outside export modules a star import stays one edge. A star of a third-party module reads the installed distribution's source, so it hands out the names a named import would; when the distribution is not installed, the star is an import that did not resolve.
  2. Assignment: a member past a class (`Account.DoesNotExist`, `Order.objects`, `Status.choices`), a call (`acreate = sync_to_async(create)`), a list of classes, a tuple target (`A, B = X, Y`), two targets (`A = B = X`) and the first of two assignments to one name are not handed out. Not listed, they are not judged anywhere; listed in `__all__`, they are unknown. A generic or union alias (`Thing = list[Order]`) is judged where a slot names it, where the producer expands it.
  3. Listed names: a value by any other form than those above is unknown.
- A lazy name has an import edge, written by the core producer: an import of the name from the module the lazy map names, at the map's line (Nov 12).
  Its context is `function_local`, because `__getattr__` runs the import when the name is first read, not when the module is imported; its attr `lazy` tells it apart.
  So every rule that reads what a module hands out finds it with no special path, and every edge rule judges it as it judges any other import.
  A lazy entry whose module does not exist is an import edge that does not resolve and keeps its name, so the hand-out is unknown; only an entry whose name and value read as a name and a dotted path counts, so another dict of text is no lazy map (Nov 12).
  A relative value (`'.foo'`, read by `import_module(value, __package__)`) is anchored at the module's package, as a relative import is; one that does not resolve counts only in a dict where another entry resolves.
  A lazy name that maps to a type alias or an annotated constant is read as that alias or constant: the module binds the name by no statement, so its rows are looked up where the value is assigned (Nov 16).
- A module `__getattr__` that imports a name itself is a lazy map too, in one literal shape only (D130): an `if` in its body compares its first parameter with a string literal, and a run-time `from <module> import <literal>` in the body binds that name, inside the `if` for `==`, after it for `!=` (a guard that raises for every other name).
  The name is a lazy entry at the import's line, after the names a dict gives, with `__all__` or without it, and its import edge is written as a dict entry's is.
- What a lazy map can say that Hoglint does not read, in plain words:
  1. A map where no entry resolves and every value is one bare name (`{'Foo': 'foo'}`): it hands out nothing, because a dict of plain words looks the same.
  2. A value that names the attribute itself (`'pkg.mod:Name'`): it hands out nothing.
  3. A `__getattr__` body in any other shape (no `if` on the parameter, `in` or another test, an import under another name, the import outside the `if` that serves the name): it hands out nothing, as before.
  Where `__all__` lists such a name, the name is unknown (Nov 13).
- The loader call inside a lazy map's `__getattr__` (`importlib.import_module(_B + _MAP[name])`, an f-string of it, a `startswith` pick between an absolute value and a prefixed one) is read as the modules the map's values give: one resolved `dynamic-import` edge each at the call, and no unknown (D219, in `04-rules.md`). A call in any other shape keeps its unresolved edge.

**Signature slots** (architect, D62; the key was named in N3b):
- `[shapes.<name>] signatures = true` says signatures are part of the contract.
  The PostHog preset sets it on `contract`, not on `registration`.
- In such a surface, core exposes every slot with every type name, builtins included (`builtins.dict`, `typing.Any`), and `annotation=missing` for an unannotated parameter.
  A starred part (`tuple[int, *tuple[Order, ...]]`, `*args: *tuple[Order, int]`) is read through.
  A part that is no type expression (an operator other than `|`, a conditional expression, a call, `or`, a display, a string that does not parse) gives the slot one row with `annotation=unread`, in every file and in an alias's value too, so the slot is unknown where a rule judges it (Nov 13).
  `Annotated[X, ...]` is read as `X`: its metadata is no type and is not read; so are a `Literal`'s values and `...`.
- The identity names the callable.
  The old producer's identity had `-` there in 1,673 of 2,738 ledger lines.
- Receivers (`self`, `cls`) are left out by position in a method, not by name.
- An annotated class-body attribute of a class that is no dataclass is a slot `attr:<name>` of the class, written where the class is defined (Nov 13).
  It is written as a method's slots are: every type name in a surface file, only a name that is no plain builtin elsewhere.
  Its names, and a field's, are looked up as a method's are: in the class body first, then the module, as Python does; a bare annotation (`uuid: uuid.UUID`) binds no name.
  A `ClassVar` is an attribute too, of a dataclass-like class as well: it is no field of `__init__`, callers read it.

**Dataclass fields** (D62 C1 and C4, D63, N3b review item 7):
- `dataclass_decorators` is a global `[discovery]` setting.
  The PostHog preset adds `posthog.dataclasses.frozen` and `pydantic.dataclasses.dataclass`.
- A decorator is resolved, not matched by spelling: `dataclass as stdlib_dataclass` counts.
- Fields along the MRO count.
- **Fields of a handed-out class count wherever the class is defined** (owner, D63, Nov 11).
  A product may define its types in its own modules and import them thinly into the facade, as long as its layers still hold.
  This added 1,742 rows and 94 new findings in 18 products.

**Aliases** (N3b review item 3): an alias is expanded wherever it is defined, imported aliases included (depth 32, stop on a cycle).
The producer expands an alias in every file (Nov 13): in a slot outside a surface file too, where its expansion's rows follow that mode's filter (a name that resolves to a plain builtin gets no row).
An alias the module binds more than once (`if TYPE_CHECKING: Ref = Order` / `else: Ref = int`, or the arms of a `try`) stands for every binding: its expansion is the union of every binding's expansion, in source order, each binding's names looked up where it is assigned.
When one of the bindings is no type alias (a call, a class, an import), the name is no alias and is unknown, as a single such binding is.
A name in a slot the export rule judges in full that is no class, no function and no alias the producer expanded is unknown, as the signature rule reads the same name in a facade function.
That holds whatever else the module does with the name: a module that hands the name out itself does not make its slot clean.
That holds for a name at the top of a module (a `NewType`, a `TypeVar` with no bound and no constraints, a value built by a call) and for a name assigned in a class body (`Ref = Order` in a class, then `-> Ref` in its method or as the type of its attribute or field): the producer does not expand a class-body alias, so it is unknown, not clean, also next to a module-level name of the same spelling.
An alias nested deeper than the producer follows is one unknown row, its marker.
The test is made for each name of the slot: an expanded alias marks only itself, so a name next to it in the slot, or inside its value, is still asked (`Maybe = Ref | None` with `Ref` a `NewType` is unknown).
A name that one slot leaves to a signature rule is still judged where another slot reaches it and the export rule judges that slot.
The reasoning matches D63: where something is defined must not change the verdict.
**An alias whose expansion is known is not a finding** (D70, Nov 11; reverses D62 C3).

**A name declared by a call or a type parameter is judged by what it stands for** (the architect, Nov 16).
- A `TypeVar` (of `typing` or `typing_extensions`) stands for its bound, else the union of its constraints; one with neither stays unknown.
- A `TypeVar` is expanded as a type alias is, wherever it is assigned, imported ones included; one bound to a `TypedDict` stands for that class.
- A functional `TypedDict` (`Props = TypedDict("Props", {"key": T})`) declares a class, as the class form does: the extractor records it as a class with one annotated field per key, so every rule reads the two forms alike, their fields included. The doctrine makes a named record type a contract question, and the two forms are the same thing at run time. Its callee is read by its last name, as a base is spelled; a field list that is no dict literal of string keys, or a key with a dot, stays an assignment, unknown. A plain `dict[str, X]` stays a typed mapping.
- A PEP 695 type parameter (`def f[T: Bound]`, `class C[T: (A, B)]`) stands for its bound or the union of its constraints in the slots of its def or class and of what they hold; the nearest parameter of a name hides an outer one. One with no bound stays as written, unknown as before.
- A `TypeVar`'s bound and constraints are read as type expressions, a string one too.
- Written limits: a type parameter with no bound does not hide a module-level name of its spelling; a `TypeVar`'s default is not read.

**One fact, one place:** a handed-out definition is reported once, at its own surface module (N3b review item 8: -75 findings).
This holds for a class a facade module defines.
It holds too for a class defined outside the facade that one facade module hands out and another facade module names in a slot: the copy at the first module is the signature rule's, and the export rule leaves the slot to it.
Written limits:
- A class another product's facade hands out stays reported by both rules, one row per product: a product passes or fails by its own files only.
- A module that binds one name to two classes can leave a slot to the copy of the other class, because the copy is found by its name.
- A member that has no copy (a method of a handed-out exception) stays one `export-shape` row per module that names the class.

**Which models may cross a contract surface is preset policy** (owner, D65, Nov 11).
The owner decided that a preset holds a named list of future-proof core models that may cross.
Any model that core owns is not enough, because a core model may later move into a product.
Which models a company lists is its own policy and is not published.
The preset keeps the list once, as a symbol label, read once by the contract policy (`allow_symbols`, a symbol it holds for is allowed as it stands), for both contract rules: the signature rule reads it through the policy it names, as its `unless`.
So the verdict on a listed model does not depend on how deep it sits, in a slot or in a field of a class a slot names.

**What a facade signature may name** (the rule-change batch of Nov 12, after the findings triage).
- A slot type is unknown when it is `Any`, `object`, a bare `dict` or no annotation.
  The type list is the shape policy's `unknown_types`, written out in `[shapes.contract]`; the export rule reads the list of the policy it walks under (Nov 16).
  `object` stays unknown because a slot typed `object` would let any model cross unseen.
  A mapping given type arguments (`dict[str, str]`) is typed.
- `Any` as an argument of a mapping (`dict[str, Any]`) is an opaque payload: allowed in a parameter and a field, a finding in a return value.
  The policy says it once: `mappings` lists the mapping types and `opaque_payload = "except-return"` lets an unknown type that is no mapping stand as their argument outside a return value.
  `Any` in any other generic (`list[Any]`, `Optional[Any]`) stays unknown.
  The slot row of a type argument names the generic it is given to (`argument_of`), so a rule can tell the two apart.
- A contract may hand out a `Protocol` (a hook's callback type) and core's query syntax tree (the preset names its base as a kind).
  An allowed shape covers the class itself; its fields and, in a contract, its methods are still judged when the product defines the class.
  A class core defines (its query syntax tree, its Protocols) is core's contract: a product's facade hands it out as it stands (`owned_elsewhere`, in the preset `tier == 'core'`).
  One rule decides which members of a class are read (Nov 13): the methods and attributes of a class are read where `owned_elsewhere` does not hold for it or cannot be told, the handed-out class and each ancestor alike, a `ClassVar` included.
  So the methods of a frozen dataclass core defines, handed out by a product's facade, are core's contract and are not judged, as the methods a product class inherits from a class core defines are not.
  The fields of a frozen dataclass and of a pydantic model are always read, wherever a slot names the class and whoever defines it: they are constructor slots of the class, and of a class that inherits them.
  In a class `owned_elsewhere` holds for (a class core defines), the export rule reports a field only for a denied kind of the shape policy (`deny`: a model, a manager, a queryset, a command) (Nov 13).
  An unknown type (`Any`), a missing or unread annotation (a call such as `conint(ge=0)`), a name that does not resolve (a type parameter of the class too) and a class of no allowed shape in such a field are core's: the product cannot change them.
  The walk goes on through such a field: an allowed class `owned_elsewhere` holds for is walked on by the same rule, and a class it does not hold for (a class of a product) is judged in full, so a model in its field is still reported.
  The test reads only `owned_elsewhere` and the policy's `deny` list.
  A field a product class inherits from such a class is a constructor slot of the product class and is judged in full.
  Where a facade hands such a class out by name, the copy of its fields at the facade is the signature rule's, as any copy is.
  A dataclass core defines that is no data shape (its query syntax tree) is core's contract as a whole: `owned_elsewhere` decides its fields too.
- A behavior class (`behavior = "abc"`) is allowed where an abstract base in its lineage is owned elsewhere: a product class that implements an abstract base core defines may be handed out, and its own members are judged.
  A class whose abstract base the product defines is `export-shape(class)`.
  `owned_elsewhere` is the one test for both readings (Nov 16): a class core owns is not walked, and its abstract base makes a behavior class; so a policy with `behavior` must set it.

**What an export may hand out besides data** (the same batch).
- Exception classes (core shape `exception`: the lineage holds one of Python's own exceptions) and pydantic models (a preset kind) are allowed contract types: callers catch a facade's errors, and the doctrine allows `BaseModel` where aliases are needed.
  A lineage goes on through a third-party class whose sources the run reads (`[discovery] external`): no repo file declares it, so the link reads its bases from those sources, a builtin as `builtins.<name>` (Nov 16). A base there that does not resolve is left out, and a third-party class whose sources the run does not read still ends a lineage, read as a class: an exception whose chain starts there (temporalio's `ApplicationError` when the root config does not name `temporalio`) reads as a plain class.
- **One policy, two reporters** (Nov 16, the architect's contract-shape design, option B).
  `[shapes.contract]` says once what may cross a facade: the denied kinds, the symbols that pass (`allow_symbols`), the classes owned elsewhere, the unknown types and the payload reading (`mappings`, `opaque_payload`).
  `facade-signature` names it (`shape = "contract"`): the config writes the rule's selection, `deny`, `unless` and unknown types from the policy, so the evaluator gets the plan the rule had when it spelled them out, and `explain` names the policy each written selector came from.
  A signature rule that names a policy may not set `deny`, `unless` or `unknown_types` itself, and the policy's `deny` may name only kinds `dst.kind` reads; both are config errors.
  The two rules differ only in where they report. A signature rule that names no policy (`orm-independent`) keeps its own keys and the default unknown types.
- One slot, one rule (Nov 13): the export rule names the signature rules it leaves slots to, `slots_reported_by = ["facade-signature"]` in the preset.
  Each name must be a signature rule of the config; any other name is a config error.
  The named rule's selection must split into conditions that read only `src.*` fields (where it reads rows) and conditions that read none (which slots it judges), joined by `and`; a condition that mixes the two is a config error.
  A row is left to the rule only where its contexts take the row's, as the rule itself reads it.
  The export rule leaves a slot to a named rule only where that rule reads the slot's row for this walk: the row's own module is one the rule's source selection holds for, or such a module holds the producer's copy of the slot (a handed-out function, a data shape's fields, a contract dataclass's inherited fields), under the name it is handed out or defined by.
  The copy is looked for in every file of the same export and the same captured root as the module in hand (the same product's facade), under each public name such a file hands the class out by, and in the module that defines the class; one index of these hand-outs is built before the walk.
  A private name holds no copy the rule reads, and a file of another export or another root is not asked.
  That module must also be a surface of the shape policy the walk runs under: a registration surface that returns a contract class judges that class's fields by its own policy, in full.
  There it judges only the shape of a class in the slot; a model, an unknown type, a missing annotation or an unresolved name is the signature rule's finding, under its own identity.
  Every other slot it judges in full, as it judges a private method.
  The same test holds at every depth: a field of a class found in a slot is left to the signature rule where it reads that field's row, so a contract class that one facade module defines and another facade module's function returns is reported once, where the class is defined.

  | Slot | Reported by |
  |---|---|
  | A public function, method or attribute of a class the facade defines | `facade-signature` |
  | A function or a data shape's fields handed out from outside the facade (the copy at the facade) | `facade-signature` |
  | A public method, `__init__`, property or attribute of an allowed class handed out from outside the facade | `export-shape`: one row per type and module, the trail in the message |
  | A private method of a walked class | `export-shape` |
  | A method or attribute (a `ClassVar` too) of a class core defines, handed out or inherited | none: core's contract |
  | A field of a frozen dataclass or a pydantic model core defines, named in a slot (one level deeper or more) | `export-shape` for a denied kind only; a product class it names is judged in full |
  | A field of a frozen dataclass or a pydantic model core defines, handed out | `facade-signature` at the copy |
  | A field of a frozen dataclass or a pydantic model core defines, inherited by a product class | as a field of the product class |
  | A member of a class named in a slot (one level deeper) | as the rows above, by where its row is read |
  | Every slot above, at every depth | judged by one slot policy: the named rule's selection |

  A slot has one policy, the named rule's, at every depth and whoever reports it: where the export rule judges a slot row in full, it first reads that row with the parts of each named rule's selection that do not read only the source. Where every named rule's selection is false for the row, the type the row names is not judged as unknown there either.
  So an opaque payload (`Any` as a mapping's argument) in a parameter or a field is clean in a member of a class handed out from outside, as it is in a facade function, and a finding in a return value.
  A model, a class of no allowed shape, an unresolved name and a missing annotation are judged as before.

  For example, a facade module hands out `OrderRejected`, an exception its product defines in a logic module, and `OrderRejected.order()` returns another product's model: `export-shape` reports the model at the facade module, with `OrderRejected -> Order` in the message.
- **A written limit** (Nov 13): outside a surface file, a bare `dict`, a bare `object` and a missing annotation in a method of a handed-out class have no row, so no rule judges them.
  Rows outside a surface file are written only for a name that is no plain builtin; a bare `Any` (`typing.Any`) is no builtin, so it has a row and is judged.
  A class nested in a class of a surface file is read in plain mode, so the same holds there.
  The model repository keeps both as wanted cases (`ME09`, `ME10`).
- A pydantic model's annotated class attributes are its fields (`[discovery] dataclass_bases`), so a model typed there is a finding like one in a dataclass field, also when core defines the pydantic model and a slot names it.
- **A base that is no class makes the lineage unknown** (Nov 13).
  The producer marks an inherit edge whose base is a call (`class Rejected(Exception, make())`, also `make()[T]`) with `called = "1"`; the edge stays resolved to the callee, because the class statement does call it.
  Ancestry reads such a base as unknown, and so a base that resolves to first-party code that is not declared as a class, such as a function.
  A base that resolves to a first-party name that is no class, or through a name the module binds more than once, is followed by the producer through every module-level binding of that name, which the module table keeps beside the binding a lookup reads.
  A binding is known when its value is a name or an attribute chain that resolves to a class (a third-party name counts as a class, as a third-party base does), or a subscript of one (`X = Base[A, B]` stands for `Base`); a name bound once per branch (`if TYPE_CHECKING: X = Real` / `else: X = object`, or the arms of a `try`) is known when every binding is, and stands for every class its bindings name.
  The producer writes the result on the inherit edge as `classes` (the classes, sorted, or `?`); the edge's target stays the lookup's.
  Anything else is unknown: a name bound by a call (`Base = make()`), a binding with another value, a name with one known and one unknown binding, a cycle, a chain deeper than the alias depth.
  A class keeps its declaration when a pack gives it another kind: a model's abstract model base is a class.
  A subscript is read through to its head, so a generic base (`Generic[T]`, `Source[Config]`) stays a class.
  An unknown base gives the class an incomplete lineage: the export rule reports a handed-out class with one as `export-unknown`, and a contract dataclass with a call base gets an unresolved `fields` row for the fields that base may add.
  Written limits: a third-party base written as a plain name cannot be told from a third-party function (`from lib import make_base as Base`); a metaclass given by a call and a class decorator that returns another class are not read; a subscript of a third-party name is read as a generic class.
  The model repository has the call base, the base bound by a call and a branch-bound base as `ES20`, and the metaclass as a wanted case (`ES21`).

**The fixture module is outside the contract** (the doctrine names `facade/testing.py` as the place for fixture-only seeding).
Other packages import it, so it stays in the export and its audience holds; but the contract rules (`export-shape` by its `from`, `facade-signature`, `facade-logic`, `facade-no-drf`) do not judge it: its helpers take and return models on purpose.

**Importing a contract module runs no Django** (D93, as decided on Nov 12).
- The rule follows what runs when the contract module is imported: its module-level imports and theirs, through other modules.
  An import inside a function body runs later, so it is left out, and so is a type-only import.
- Known gap: an import of `a.b.c` also runs the `__init__` of `a` and `a.b`; the reach does not follow that, so a package `__init__` that loads Django is not seen.

**A capability submodule holds no body** (D94 and the port back to the old check, Nov 12).
- A capability submodule hands out wiring: code core runs, such as tasks, workflows and query runners, or model classes.
  The preset says which modules are one, in the condition `capability-module`: a list of module names at the top of the facade, and any module whose hand-outs come from a wiring zone (`src.handout_zones`, the zones of the modules a module hands out names from, by import or by assigning a name again).
  The data module of a facade and its contract, enum and fixture modules never are one.
- Each top-level definition with a body in such a module is one finding, named by its symbol, not a count per module.
  A function in the facade's data module is never a finding of this rule: adding one is how a product offers something new.
- Known gap: the old check also flagged a stub that carries a task or workflow decorator. The rule reads one edge at a time and does not see the decorator.

**A facade changes no state** (owner, Nov 16, D115; the rule `facade-no-state`, built Nov 17).
The owner's question was how to tell "this is logic" from "it just hands out results": not every ORM query in a facade is logic.
A change of state, a lock and a read across teams are logic by any reading; a read mapped to contract types is not.
- In facade code (fixtures and test code left out), each of these is a finding:
  - a write: a model use whose Django shape is `write` (create, update, delete, the get-or-create, update-or-create and bulk forms, and their async twins), whose flow shape is one (a queryset held in a local and updated), or whose value is saved (`instance_write`, also a built instance);
  - a transaction or a row lock: a use of `django.db.transaction.atomic` (a call, a `with`, a decorator), a model use whose shape is `lock` (`select_for_update`);
  - a read that leaves the team scope: a chain that starts with `objects.unscoped()`, the `all_teams` manager, a use of the `unscoped()` context.
- A read by id, by team or by the caller's filters is allowed, whatever its shape.
- One row per use; the identity is the module, the model or name, and the label, counted, as for `model-crossings`. Today's rows go into the ledger; a new one blocks.
- The message asks to move the whole operation, with its checks, its lock and its write, into the product's internals, and to keep the facade to calling it and mapping the result.
  Moving only the ORM line into a helper leaves the operation in the facade: the measurement of the wider rule showed that such a fix is a pass-through.
- Written limits:
  - a decision on what the database returned that leads to no write (a read, a branch, a raise);
  - a definition carried in a read's filter;
  - a write on a value that came from a parameter, a helper, a loop or a related manager: the facts follow a use only into a local it is assigned to;
  - a scope-leaving call later in a chain or on a local (`objects.filter(...).unscoped()`): the chain is read from its start;
  - `transaction.on_commit` and raw SQL through a cursor: D115 names neither.
- The model repository holds a finding and a clean neighbor for each clause, and the limits, as `NS01` to `NS16`.

## Why

- Publicness by location turned Packwerk's `app/public` into a catch-all drawer.
  A door without a shape repeats that.
  This is the owner's standing doctrine: publicness comes from the shape of what is handed out, never from the folder.
- D62: the N3b build agent stopped before coding and showed that its brief was wrong.
  With the facade producer taken out, 2,946 findings would go, 1,540 of them on builtin types that only the producer supplied.
- Signatures per shape: a facade is a call contract.
  A presentation adapter is exported to be subclassed; its method signatures belong to the web framework.
  Count with plain `ast` (Nov 10): facades 43 of 2,578 public functions had an unannotated parameter; registration files 0 of 79; presentation code 400 of 2,808.

## Considered and rejected

| Idea | Why rejected | Who, when | Source |
|---|---|---|---|
| Publicness by location | A catch-all drawer | Round 3; by exclusion Nov 9 | `docs/research/exports-and-shapes.md` |
| Exports as a preset macro | Keep them in core, with framework meaning in packs | By exclusion Nov 9 | `docs/research/exports-and-shapes-second-opinion.md` |
| Treat all three surfaces alike for unannotated parameters | The wrong design: adapters are subclassed, not called | Architect, Nov 10 | `docs/history/decision-log-3.md` |
| N3b as "three additions" only | The summary of the study dropped builtins | Architect corrected it, D62 | `docs/history/decision-log-3.md` |
| A facade function runs no ORM query itself (D95, every manager call a finding) | Most rows were plain reads whose smallest fix is a one-line pass-through into the internals; the owner chose no facade ORM rule for the switch (D109), then the narrower D115 | Owner, Nov 16 | not published (the measurement of Nov 12) |
| Copy the old producer's alias special case into core | Core does not inherit a producer's special case | Architect, D62 C3 | `docs/history/decision-log-3.md` |
| An alias names itself and its expansion (D62 C3) | Triage: noise when the expansion is known | Reversed by D70 | `docs/history/decision-log-3.md` |
| Any model core owns may cross | Core may later move a model out | Owner, D65 | `docs/history/decision-log-3.md` |
| A separate rule for 108 repeated facts | Not worth a rule; then fixed by review item 8 | Architect, Nov 11 | not published |
| Rename only, the denied kinds and the core-model selector kept in both contract rules | Two lists kept equal by hand: `command` was missing from one until 507d1b6 | Architect, Nov 16 | not published (the contract-shape design) |
| One contract rule in place of two | Every `facade-signature` row would change rule name and identity (D113) | Architect, Nov 16 | not published (the contract-shape design) |
| The signature rule finds its policy from the export that covers each row's module | A per-row read of export membership the change predictor would have to learn; the stated key is plainer | Architect, Nov 16 | not published (the contract-shape design) |

## What would change the answer

- Turning signatures on for registration files would add no finding (all 79 functions were annotated on Nov 10).
- Narrowing the no-functions clause further changes what the old producer reported, so it is the owner's call (N3b review item 10).

## Open

- **The per-surface signature question** (parked Nov 10, to come back with numbers): whether unannotated parameters on surfaces other than the facade count as unknown (D48 point 4).

## Sources

`docs/research/exports-and-shapes.md`; `docs/research/exports-and-shapes-second-opinion.md`; `docs/research/facade-facts-map.md`; `docs/history/decision-log-3.md` (D48, "D48 in detail", "D48, point 4 refined", D62-D65, "Code review of N3b", D70); not published (the design page, the progress log, the triage reports).
