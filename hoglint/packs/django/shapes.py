"""The Django names the link's shape code reads (src/link/packs/django/shapes.rs).

Core records where a name is used: the trailers above it (`.objects`, `.filter`, `()`, `[]`)
and the escape steps up to the statement. The link turns such a position into a Django shape
with these tables, which Python hands over with each run of `django.uses`. The shape code
itself lives in Rust only (D169).
"""

from __future__ import annotations

MANAGERS = frozenset(
    {
        "objects",
        "all_teams",
        "raw_objects",
        "objects_including_soft_deleted",
        "objects_with_deleted",
        "all_objects",
        "_default_manager",
        "_base_manager",
    }
)
SCALAR_TERMINALS = frozenset({"values", "values_list", "count", "exists", "aggregate"})
# After one of these a chain yields rows of values, never an instance, whatever follows.
VALUE_METHODS = frozenset({"values", "values_list"})
SINGLE_TERMINALS = frozenset({"get", "first", "last", "earliest", "latest"})
META_MANAGERS = frozenset({"default_manager", "base_manager"})
META_CLASS_ATTRS = frozenset({"model", "concrete_model", "proxy_for_model"})
WRITE_METHODS = frozenset(
    {
        "create",
        "update",
        "delete",
        "get_or_create",
        "update_or_create",
        "bulk_create",
        "bulk_update",
        "acreate",
        "aupdate",
        "adelete",
        "abulk_create",
        "abulk_update",
        "aget_or_create",
        "aupdate_or_create",
    }
)
# Methods that write one model instance and that no manager chain has, so the flow shape, which
# reads manager chains, does not show them: a use whose value one of them is called on gets the
# edge attr `instance_write`.
INSTANCE_WRITES = frozenset({"save", "asave"})
SUBQUERY_CALLS = frozenset({"Exists", "Subquery"})
# The keyword a signal's `connect`, `send` and `receiver` take the sending model by.
SENDER_KEYWORDS = frozenset({"sender"})

ANNOTATION_TERMINALS = ("param-ann:", "returns", "annotation", "typealias:")
# A union of classes assigned to a name (`Target = A | B`, `Cache = dict[str, A | None]`) is a type alias.
UNION_STEPS = ("bin:|",)
ALIAS_PASS_STEPS = ("slice", "elt:tuple")
ALIAS_ASSIGN_STEPS = ("assign:", "annassign:")
LOCAL_ASSIGN_STEPS = ("assign:", "annassign:", "walrus:")

# The names the link's shape code reads (src/link/packs/django/shapes.rs `Vocabulary`), handed
# over with each run of the producer.
VOCABULARY: dict[str, list[str]] = {
    "managers": sorted(MANAGERS),
    "scalar_terminals": sorted(SCALAR_TERMINALS),
    "single_terminals": sorted(SINGLE_TERMINALS),
    "meta_managers": sorted(META_MANAGERS),
    "meta_class_attrs": sorted(META_CLASS_ATTRS),
    "write_methods": sorted(WRITE_METHODS),
    "instance_writes": sorted(INSTANCE_WRITES),
    "subquery_calls": sorted(SUBQUERY_CALLS),
    "value_methods": sorted(VALUE_METHODS),
    "sender_keywords": sorted(SENDER_KEYWORDS),
    "annotation_terminals": list(ANNOTATION_TERMINALS),
    "local_assign_steps": list(LOCAL_ASSIGN_STEPS),
    "union_steps": list(UNION_STEPS),
    "alias_pass_steps": list(ALIAS_PASS_STEPS),
    "alias_assign_steps": list(ALIAS_ASSIGN_STEPS),
}
