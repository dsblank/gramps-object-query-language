#
# gramps-object-query-language - Object query language and SQL compiler for Gramps data
#
# Copyright (C) 2026      Douglas Blank
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
#

"""A small, closed query AST and SQL compiler for fast object queries.

This is not a general query language, not GraphQL, and not a raw-SQL
passthrough. Only `where` and `order_by` have tree structure; `select`,
`limit`, and `after` stay flat. Every column name is checked against a
fixed per-type whitelist (`ObjectTypeSpec.columns`, derived from the
secondary columns already flattened server-side for that object's table)
before the compiler ever touches it, and values are always bound as `?`
parameters -- there is no path from client input to a raw SQL string.

This module is pure and does no database access, so it is unit-testable
without a running server. Keyset pagination (`Query.after`) expects the
*resolved* sort-column values for the cursor row, not just a handle --
resolving a client-supplied handle into that tuple (one extra lookup) is
the caller's job; see `after_columns()`.
"""

from __future__ import annotations

import difflib
import enum
import json
import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, List, Optional, Sequence, Tuple, Union

import gramps.gen.lib as gramps_lib
from gramps.gen.lib import (
    Citation,
    Event,
    Family,
    Media,
    Note,
    Person,
    Place,
    Repository,
    Source,
    Tag,
)
from gramps.gen.lib.tableobj import TableObject


@dataclass(frozen=True)
class ObjectTypeSpec:
    """Table + whitelist for one Gramps object type's flat secondary columns,
    plus the Gramps class itself, whose `get_schema()` describes the *JSON*
    side of the same object (see `walk_schema`).

    `cls` is what makes a `JsonPath` checkable rather than trusted: the
    flat columns are whitelisted by `columns`, and everything reachable
    inside `json_data` is whitelisted by the class's own JSON Schema.

    `element_base_column` is `None` for every real spec (`PERSON`, `FAMILY`,
    ...) -- set only on a *synthetic* spec built for one JSON array
    element's own fields (`table=""`, `columns=frozenset()`, so every field
    reference is forced through `JsonPath` -- see `resolve_any_path`), where
    it names the SQL alias a condition's fields should actually render
    against (`"je.value"` for `any()`'s own array element, `"link.value"`
    for a self-linked `Collection`'s correlated link entry -- see
    `Collection`'s own docstring) instead of the default `"json_data"`.
    Threaded straight into `resolve_column_path`'s `base_column` parameter
    by `json_column_to_ref` (query_lang.py) -- two different synthetic
    contexts can't share one hardcoded marker string, since both can be
    active in the same query (`any(...)` nested inside a self-linked
    collection's own condition, or vice versa), each needing its *own*
    unnest alias.

    `element_depth` is how many `any()` unnests enclose this element spec's
    own one: 0 for `je` (or `link`, a self-linked `Collection`'s), `n` for
    `je<n>` -- see `_next_element_depth`/`_element_alias`. Kept as an
    integer rather than re-parsed out of `element_base_column`.

    `sql_alias` is `None` for every real spec too -- set only while
    compiling a `Collection`'s condition, to the alias its target row is
    joined under (`event__target`), since that row isn't in scope under
    its bare table name. Every reference to the current row compiled
    against such a spec is qualified with it: the row's own handle/
    `json_data` (`_sql_table()`) and its plain fields too (`_render_column`
    qualifies a `json_data`-based `JsonPath` and a flat column as
    `event__target.json_data`/`event__target.place`) -- see
    `_collection_subquery_body`. `collection_depth` is how many
    `Collection` subqueries enclose that row, so a collection nested in
    another one's condition gets its own alias (`place__target1` inside
    `place__target`) instead of shadowing the outer row's.
    """

    table: str
    columns: frozenset[str]
    text_columns: frozenset[str]
    bool_columns: frozenset[str]
    cls: type[TableObject]
    element_base_column: Optional[str] = None
    element_depth: int = 0
    sql_alias: Optional[str] = None
    collection_depth: int = 0
    #: Set only on the element spec of a self-linked collection's condition
    #: (`child_refs`, `event_refs`): the types of record the link entry is
    #: stored in, which `referrer.<path>` resolves against (see `Referrer`).
    referrers: Tuple["ObjectTypeSpec", ...] = ()


def _sql_table(spec: ObjectTypeSpec) -> str:
    """The name `spec`'s current row is in scope under in SQL: its join
    alias inside a `Collection`'s condition, its table name otherwise."""
    return spec.sql_alias or spec.table


#: PostgreSQL only: the main row's `json_data`, parsed to `jsonb` once per
#: row by a `LATERAL` join (see `_from_clause`). `json_data` is stored as
#: `TEXT`, and PostgreSQL does not share one `json_data::jsonb` cast between
#: expressions: every field reference re-parsed the row's JSON, about 0.6 s
#: per reference over 330k events, so a ten-field query took 5 s.
_PG_ROW_ALIAS = "goql_row"
_PG_ROW_JSONB = f"{_PG_ROW_ALIAS}.json_data_jsonb"

#: One reference is one parse either way, so the join saves nothing there,
#: and PostgreSQL can plan it worse (`date.sortval == X ORDER BY handle`
#: over 330k events went serial: 1.9 s vs 0.65 s). From two up it wins.
_PG_QUERY_LATERAL_MIN_REFS = 2

#: A count query has no `ORDER BY ... LIMIT`, and without one PostgreSQL
#: plans the `LATERAL` form serially, so it only pays off once enough
#: per-reference parses are saved to beat the lost parallel workers
#: (measured on 330k events: 4 references, 2.25 s vs 2.45 s).
_PG_COUNT_LATERAL_MIN_REFS = 4


def _pg_jsonb(base_column: str) -> str:
    """`base_column` as `jsonb` on PostgreSQL. A bare `json_data` is always
    the main row's own (a relationship hop's or a collection target's is
    qualified with its alias, see `_render_related_object`/
    `_qualify_json_path`), so it reads the once-per-row parsed copy;
    anything else (`je.value`, `person__hop0.json_data`) is cast in place.
    `_from_clause` turns the parsed copy back into a plain cast when it
    decides against the `LATERAL` join."""
    if base_column == "json_data":
        return _PG_ROW_JSONB
    return f"{base_column}::jsonb"


def _from_clause(
    spec: ObjectTypeSpec, dialect: Optional[Dialect], body_sql: str, min_refs: int
) -> Tuple[str, bool]:
    """The main query's `FROM`, and whether it carries the `LATERAL` join.

    On PostgreSQL, when `body_sql` (the rest of the statement) reads the
    main row's JSON at least `min_refs` times, it joins
    `jsonb_extract_path(json_data::jsonb, VARIADIC '{}')` -- the row's whole
    document, parsed once. A function in `FROM` is evaluated once per row
    and never inlined back into each expression, and unlike a
    `(SELECT ... OFFSET 0)` fence it doesn't stop parallel workers. A query
    on flat columns only gets no join, since it would parse every row's JSON
    for nothing; the caller then rewrites `_PG_ROW_JSONB` back to a plain
    cast (see `_finish_pg_row_json`)."""
    refs = body_sql.count(_PG_ROW_JSONB)
    if dialect == Dialect.POSTGRESQL and refs and refs >= min_refs:
        return (
            f"{spec.table} CROSS JOIN LATERAL "
            f"jsonb_extract_path({spec.table}.json_data::jsonb, VARIADIC '{{}}'::text[]) "
            f"AS {_PG_ROW_ALIAS}(json_data_jsonb)",
            True,
        )
    return spec.table, False


def _finish_pg_row_json(sql: str, lateral: bool) -> str:
    """Without the `LATERAL` join, main-row references go back to the
    plain per-expression cast they always were."""
    return sql if lateral else sql.replace(_PG_ROW_JSONB, "json_data::jsonb")


def _spec_for(
    cls: type[TableObject], extra_columns: frozenset[str] = frozenset()
) -> ObjectTypeSpec:
    """Build an `ObjectTypeSpec` from a Gramps object class's secondary fields.

    Kept in sync with core rather than hardcoded, since this *is* the set of
    columns that exist as real SQL columns on the table. `text_columns` (the
    subset eligible for a locale `COLLATE` clause -- see `compile_query`) and
    `bool_columns` (the subset needing a bool->int literal coercion -- see
    `_needs_bool_to_int_coercion`) are derived the same way: every
    `extra_columns` entry is text today (`given_name`/`surname`/
    `enclosed_by`), and `get_secondary_fields()` already tags each field's
    SQL type.
    """
    fields = list(cls.get_secondary_fields())
    columns = frozenset(field for field, _, _ in fields) | extra_columns
    text_columns = (
        frozenset(field for field, schema_type, _ in fields if schema_type == "string")
        | extra_columns
    )
    bool_columns = frozenset(
        field for field, schema_type, _ in fields if schema_type == "boolean"
    )
    return ObjectTypeSpec(
        table=cls.__name__.lower(),
        columns=columns,
        text_columns=text_columns,
        bool_columns=bool_columns,
        cls=cls,
    )


# One spec per object type, each wired to a `.../query/` endpoint (see
# `resources/object_query.py`).
PERSON = _spec_for(Person, extra_columns=frozenset({"given_name", "surname"}))
FAMILY = _spec_for(Family)
EVENT = _spec_for(Event)
PLACE = _spec_for(Place, extra_columns=frozenset({"enclosed_by"}))
REPOSITORY = _spec_for(Repository)
SOURCE = _spec_for(Source)
CITATION = _spec_for(Citation)
MEDIA = _spec_for(Media)
NOTE = _spec_for(Note)
TAG = _spec_for(Tag)

#: Class name -> spec, for `backlinks['Person']`.
_SPECS_BY_CLASS = {
    spec.cls.__name__: spec
    for spec in (PERSON, FAMILY, EVENT, PLACE, REPOSITORY, SOURCE, CITATION, MEDIA, NOTE, TAG)
}


# --- JSON schema: whitelisting the `json_data` side --------------------------


#: Fields Gramps *serializes* into `json_data` but omits from the matching
#: class's `get_schema()`. Verified against Gramps 6.0.8 by round-tripping a
#: real instance of all 45 schema-carrying classes in `gramps.gen.lib`
#: against its own schema -- these three were the only mismatches, and each
#: is a genuine, queryable stored field, not a serialization artifact.
#:
#: Without this table a path like `birth.date.format` -- real data, present
#: in every serialized `Date` -- would be rejected as unknown. The test
#: `test_schema_gaps_are_still_gaps` re-derives this set from live Gramps
#: and fails if a gap closes upstream (or a new one opens), so this can't
#: quietly rot into a stale hardcoded list.
_SCHEMA_GAPS: dict = {
    "Date": {"format": {"type": ["integer", "null"], "title": "Format"}},
    "Family": {"complete": {"type": "integer", "title": "Complete"}},
    "Media": {"thumb": {"type": ["string", "null"], "title": "Thumbnail"}},
}


def _schema_properties(schema: dict) -> dict:
    """`schema`'s own properties, plus any `_SCHEMA_GAPS` entries for the
    class it describes. Keyed off the schema's `title`, which is how a
    nested schema node names its class (`{"type": "object", "title":
    "Date", ...}`) -- there's no class reference to follow at that depth.
    """
    properties = dict(schema.get("properties", {}))
    properties.update(_SCHEMA_GAPS.get(schema.get("title", ""), {}))
    return properties


def _describe_schema(schema: dict) -> str:
    return schema.get("title") or schema.get("type") or "value"


def _did_you_mean(name: Any, candidates: Iterable[str]) -> str:
    """` -- did you mean 'surname'?` for a near miss, else `""`."""
    if not isinstance(name, str):
        return ""
    close = difflib.get_close_matches(name, list(candidates), n=3, cutoff=0.75)
    if not close:
        lowered = {candidate.lower(): candidate for candidate in candidates}
        close = [lowered[name.lower()]] if name.lower() in lowered else []
    if not close:
        return ""
    return " (did you mean " + " or ".join(repr(c) for c in close) + "?)"


def _record_name(spec: ObjectTypeSpec) -> str:
    """`Person`, as a user knows the type (not its table name)."""
    return spec.cls.__name__


def _a(word: str) -> str:
    return ("an " if word[:1].lower() in "aeiou" else "a ") + word


def _misused_collection(spec: ObjectTypeSpec, name: str) -> Optional[str]:
    """The message for a collection name used as a field (`parent_families.
    father`, `child_refs[0]`), or `None` if `name` isn't a collection here."""
    collection = _COLLECTIONS.get(spec.table, {}).get(name)
    if collection is None:
        return None
    if isinstance(collection, Backlinks):
        return (
            f"{name} is a collection, not a field -- for the records of one kind, name it: "
            f"backlinks['Person'][0].gramps_id, any(p.gramps_id == ... for p in backlinks['Person'])"
        )
    if collection.referrers:
        return (
            f"{name} is a collection, not a field -- pick an entry by role "
            f"({name}['Primary'].referrer.gramps_id) or by a condition "
            f"([r for r in {name} if ...][0]), or loop over them: any(r for r in {name} if ...)"
        )
    if collection.self_link_field:
        return (
            f"{name} is a collection, not a field, and its entries can't be picked "
            f"by number -- loop over it instead: any(x for x in {name} if ...), "
            f"len({name})"
        )
    target = _record_name(collection.target)
    stored = ".".join(map(str, collection.list_path.segments))
    # `siblings` isn't stored on the record, so there's no list to count.
    anywhere = "" if collection.via_chain else f"; len({stored}) counts them from anywhere"
    return (
        f"{name} is a collection of {target} records, not a field -- read one of them "
        f"as {name}[0].<field> (e.g. {name}[0].gramps_id), or loop over them where "
        f"they're on the record being queried: any(x.gramps_id == ... for x in {name}), "
        f"len({name}){anywhere}"
    )


def _relationship_names_hint(spec: ObjectTypeSpec) -> str:
    """The names that are valid at the *start* of a path on `spec` but
    aren't JSON Schema fields -- `_RELATIONSHIPS` (`birth.date`,
    `mother.gramps_id`) and `_COLLECTIONS` (`any(events, ...)`) -- as a
    suffix for `walk_schema`'s "known fields" error. Without it, a user who
    guessed a relationship name that doesn't exist on this type is steered
    toward the raw handle fields (`parent_family_list`) instead of the
    relationship/collection that actually does what they meant
    (`parent_families`). Empty for an `any(...)` element spec (table `""`),
    which has neither.
    """
    relationships = sorted(_RELATIONSHIPS.get(spec.table, {}))
    collections = sorted(_COLLECTIONS.get(spec.table, {}))
    hint = ""
    if relationships:
        hint += (
            f"; relationships (use as <name>.<field>): {', '.join(relationships)}"
        )
    if collections:
        hint += (
            f"; collections (use in any/exists/count/len): {', '.join(collections)}"
        )
    return hint


#: The kind of record a handle stored in JSON links to, keyed by the
#: class holding the field (its schema's `_class`) and the field's name.
#: A record's own `handle` is its own kind, so isn't listed. Used where
#: a handle must be of a given kind -- `x in ancestors(...)` -- and by the
#: vocabulary, as a field node's `links_to`.
HANDLE_FIELDS: dict[Tuple[str, str], str] = {
    ("ChildRef", "ref"): "Person",
    ("EventRef", "ref"): "Event",
    ("MediaRef", "ref"): "Media",
    ("PersonRef", "ref"): "Person",
    ("PlaceRef", "ref"): "Place",
    ("RepoRef", "ref"): "Repository",
    ("Event", "place"): "Place",
    ("Citation", "source_handle"): "Source",
    ("Family", "father_handle"): "Person",
    ("Family", "mother_handle"): "Person",
    ("LdsOrd", "famc"): "Family",
    ("LdsOrd", "place"): "Place",
}

#: The same for lists of handles, by the list's name, wherever it is.
HANDLE_LISTS: dict[str, str] = {
    "note_list": "Note",
    "citation_list": "Citation",
    "tag_list": "Tag",
    "family_list": "Family",
    "parent_family_list": "Family",
}


def schema_class(schema: dict) -> Optional[str]:
    """The `_class` a schema object node names (`"ChildRef"`), or `None`."""
    return (_schema_properties(schema).get("_class", {}).get("enum") or [None])[0]


def json_handle_kind(spec: ObjectTypeSpec, segments: Sequence[Union[str, int]]) -> Optional[str]:
    """The kind of record (`"Person"`) whose handle the JSON value at
    `segments` holds -- `child_ref_list[0].ref`, `citation_list[0]`,
    `ref` on a loop's entry -- or `None` when it isn't a handle."""
    if not segments:
        return None
    last = segments[-1]
    if isinstance(last, int):
        if len(segments) > 1 and isinstance(segments[-2], str):
            return HANDLE_LISTS.get(segments[-2])
        return None
    try:
        owner = schema_class(walk_schema(spec, segments[:-1]) if len(segments) > 1 else spec.cls.get_schema())
    except QueryError:
        return None
    if last == "handle" and owner is not None and len(segments) == 1 and spec.element_base_column is None:
        return owner
    return HANDLE_FIELDS.get((owner, last)) if owner else None


def stored_handle_ref(ref: "ColumnRef") -> "ColumnRef":
    """A link's handle as this record stores it, instead of as the linked
    record has it: `father` (`father.handle`) becomes the `father_handle`
    column, `birth` its `event_ref_list[...].ref`, `parent_families[0].father`
    the first parent family's `father_handle`. Any other `ref` is returned
    as is.

    The two differ only when the stored handle names a record that doesn't
    exist (or, through a proxy, can't be seen): the linked record's handle
    is then missing, the stored one isn't. So this is only for comparing
    with handles of records that do exist, and only where a missing value
    and a non-matching one give the same answer -- an `in` not under a
    `not`. It saves one lookup in the linked table per row.
    """
    if not isinstance(ref, RelatedObject):
        return ref
    if not isinstance(ref.handle_ref, (str, FlatColumnRef, JsonPath)):
        # a pick by condition ([f for f in ... if ...][0]) finds the row
        # itself; there is no stored handle to read instead
        return ref
    field = ref.field.name if isinstance(ref.field, FlatColumnRef) else ref.field
    if field == "handle":
        return ref.handle_ref
    inner = stored_handle_ref(ref.field)
    return ref if inner is ref.field else replace(ref, field=inner)


def walk_schema(spec: ObjectTypeSpec, segments: Sequence[Union[str, int]]) -> dict:
    """Walk `segments` through `spec`'s Gramps JSON Schema, returning the
    schema node for the value the path lands on. Raises `QueryError` -- with
    the field names that *would* have worked -- if the path doesn't exist.

    This is what makes a `JsonPath` a checked reference rather than a
    hopeful one. `json_data`'s contents are not arbitrary: every Gramps
    primary object class publishes a complete, recursive `get_schema()`
    (no `$ref`s, fully inlined), so `primary_name.surname_list[0].surname`
    can be verified statically, exactly like a flat column name is verified
    against `spec.columns`. A path that doesn't exist is a mistake, and
    saying so at compile time beats returning `NULL` for every row.

    A string segment indexes an object's properties; an integer segment
    indexes an array's `items`. Mismatches (a key into a scalar, an index
    into an object) are errors too, not just unknown names.
    """
    schema = spec.cls.get_schema()
    walked: List[str] = []
    for segment in segments:
        if isinstance(segment, int):
            if schema.get("type") != "array":
                raise QueryError(
                    f"{'.'.join(walked) or spec.table!r} is "
                    f"{_describe_schema(schema)}, not a list -- "
                    f"[{segment}] doesn't apply to it"
                )
            schema = schema.get("items", {})
            walked.append(f"[{segment}]")
            continue
        properties = _schema_properties(schema)
        if not properties:
            raise QueryError(
                f"{'.'.join(walked) or spec.table!r} is "
                f"{_describe_schema(schema)}, which has no fields -- "
                f"{segment!r} doesn't apply to it"
            )
        if segment not in properties:
            known = sorted(name for name in properties if not name.startswith("_"))
            if not walked:
                misused = _misused_collection(spec, segment) if isinstance(segment, str) else None
                if misused is not None:
                    raise QueryError(misused)
                # Flat columns that aren't JSON fields (a person's `surname`).
                known = sorted(set(known) | set(spec.columns))
            names = known + (
                [] if walked else list(_RELATIONSHIPS.get(spec.table, {})) + list(_COLLECTIONS.get(spec.table, {}))
            )
            if not walked and spec.referrers:
                names.append("referrer")
            raise QueryError(
                f"unknown field {segment!r} on "
                f"{_describe_schema(schema)}{_did_you_mean(segment, names)} -- known fields: "
                f"{', '.join(known)}"
                f"{'' if walked else _relationship_names_hint(spec)}"
            )
        schema = properties[segment]
        walked.append(segment)
    return schema


def path_value_type(spec: ObjectTypeSpec, segments: Sequence[Union[str, int]]) -> Any:
    """The JSON type a path resolves to (`"string"`, `"integer"`, `"object"`,
    `"array"`, or a list of them for a nullable field), or `None` if the
    schema doesn't say.

    Callers use this to know a value's shape *before* running the query --
    in particular whether it's a composite (`"object"`/`"array"`), which is
    the case a SQLite caller has to JSON-decode on the way back out, since
    `json_extract` hands those back as JSON text while PostgreSQL's `jsonb`
    hands back a parsed value.
    """
    return walk_schema(spec, segments).get("type")


def ref_value_type(spec: ObjectTypeSpec, ref: "ColumnRef") -> Any:
    """The JSON type a whole `ColumnRef` lands on, following a
    `RelatedObject` chain into its target type's schema.

    `None` for a flat column: those are real SQL columns whose type the
    database already knows, so nothing here needs to say it.
    """
    if isinstance(ref, RelatedObject):
        return ref_value_type(ref.target, ref.field)
    if isinstance(ref, Referrer):
        return ref_value_type(*ref.first())
    if isinstance(ref, LinkPick):
        if ref.field is None:
            return "object"
        return ref_value_type(ref.element_spec, ref.field)
    if isinstance(ref, JsonPath):
        return path_value_type(spec, ref.segments)
    if isinstance(ref, CollectionCount):
        return "integer"
    if isinstance(ref, JsonArrayPick):
        if ref.field is None:
            return "object"
        return path_value_type(ref.element_spec, ref.field.segments)
    if isinstance(ref, Arithmetic):
        return "integer" if ref.integral else "number"
    if isinstance(ref, Concat):
        return "string"
    if isinstance(ref, Coalesce):
        if ref.kind == "text":
            return "string"
        return "integer" if ref.integral else "number"
    return None


def unwrap_ref(column: "ColumnRef", spec: ObjectTypeSpec) -> Tuple["ColumnRef", ObjectTypeSpec]:
    """The field `column` ends in and the type it's on, following links
    (`father.surname`), `referrer.<path>` (its first type that has the
    path) and an entry picked from `event_refs` -- for the checks that only
    care what kind of value comes out."""
    while True:
        if isinstance(column, RelatedObject):
            column, spec = column.field, column.target
        elif isinstance(column, Referrer):
            spec, column = column.first()
        elif isinstance(column, LinkPick) and column.field is not None:
            column, spec = column.field, column.element_spec
        else:
            return column, spec


def is_composite_type(value_type: Any) -> bool:
    """Does `value_type` (from `path_value_type`) denote an object/array --
    a value that arrives JSON-encoded from SQLite and parsed from
    PostgreSQL? A nullable field's type is a list, hence the membership
    test rather than an equality check.
    """
    if isinstance(value_type, list):
        return any(item in ("object", "array") for item in value_type)
    return value_type in ("object", "array")


class QueryError(ValueError):
    """Raised when a query references an unknown column or is malformed."""


def _check_column(column: str, whitelist: frozenset[str]) -> None:
    if column not in whitelist:
        raise QueryError(f"unknown or disallowed column: {column!r}")


# Column names that collide with reserved SQL words -- currently just
# `Media.desc` (PostgreSQL reserves DESC; SQLite doesn't). Mirrors
# addons-source's `PostgreSQL`/`SharedPostgreSQL` `_quote_column()` list (see
# PLAN grounding notes); remove once gramps core PR #2178 makes this
# core-provided instead of addon- and caller-side.
_RESERVED_SQL_WORDS = frozenset({"desc", "order", "where", "select"})

# PostgreSQL-only physical-column-name overrides, keyed by logical column
# name (the name `get_secondary_fields()` uses, same as every other
# backend). Existing (and newly created -- see shareddbapi.py's own
# `_quote_column()`) `SharedPostgreSQL` databases physically name these
# columns this way: legacy artifacts of that addon's *former*
# `Connection.execute()`, which used to blindly string-replace
# "desc" -> "desc_" on every query it ran, not just its own -- so a plain,
# unquoted logical name like `description` used to come out the other end
# already corrected to the real physical `desc_ription`, no override
# needed here.
#
# addons-source PR #1001 removed that blind rewrite (rightly -- it
# corrupted any identifier containing "desc" as a substring) in favor of a
# `_quote_column()` used only inside the addon's own generated SQL
# (schema creation, its `ORDER BY`/`UPDATE` paths). It was never wired up
# to also cover SQL built by an external caller like this module, so the
# free auto-correction this compiler used to (silently, fragilely) depend
# on is gone: confirmed live post-#1001, a plain `description`/`desc`
# reference now 500s with `psycopg2.errors.UndefinedColumn` instead of
# reaching the real column. This override table replaces that dependency
# with an explicit one, owned here instead of incidentally supplied by a
# side effect two repos away.
#
# SQLite never had this hack -- its columns are named exactly like every
# other backend's logical name, so nothing is mapped for
# `Dialect.SQLITE`/no dialect.
_POSTGRESQL_PHYSICAL_COLUMN_OVERRIDES: dict[str, str] = {
    "desc": "desc_",
    "description": "desc_ription",
}


def _quote_column(column: str, dialect: Optional["Dialect"] = None) -> str:
    """Render a column identifier for the given dialect.

    PostgreSQL: a column in `_POSTGRESQL_PHYSICAL_COLUMN_OVERRIDES` is
    rendered as its real physical name (see that dict's note); anything
    else that collides with a reserved SQL word is double-quoted.

    SQLite (or no dialect given): always the bare logical name, quoted only
    if it collides with a reserved SQL word -- matching prior output
    exactly for every caller that doesn't pass a dialect.
    """
    if dialect == Dialect.POSTGRESQL and column in _POSTGRESQL_PHYSICAL_COLUMN_OVERRIDES:
        return _POSTGRESQL_PHYSICAL_COLUMN_OVERRIDES[column]
    return f'"{column}"' if column in _RESERVED_SQL_WORDS else column


class Dialect(str, enum.Enum):
    """SQL dialect for backend-specific rendering.

    `JsonPath` is the first thing this compiler emits that needs to know
    which backend it's talking to -- everything else (`?`-parameterized
    comparisons, `AND`/`OR`, keyset seek expressions, `COLLATE`) is
    dialect-neutral SQL that already works unchanged on both backends.
    """

    SQLITE = "sqlite"
    POSTGRESQL = "postgresql"


@dataclass(frozen=True)
class ColumnIndex:
    """A `JsonPath` segment whose integer value comes from another column
    on the *current* row, not a compile-time literal -- e.g.
    `event_ref_list[N]` where `N` is this row's `birth_ref_index`. Only
    meaningful inside a `RelatedObject.handle_ref` (see there). `-1` means
    "no such entry" by Gramps' own convention for `birth_ref_index`/
    `death_ref_index`, so rendering code guards this column with `>= 0` --
    required, not defensive: confirmed live that PostgreSQL's `->`
    operator treats a negative array index as "count from the end" rather
    than invalid -- without the guard, a row with no such entry but
    *something else* in the list would silently resolve to that unrelated
    entry.
    """

    column: str


@dataclass(frozen=True)
class JsonPath:
    """A path into a JSON-blob secondary column (default: `json_data`).

    Whitelisted, like a plain column name -- just against a different
    list. `json_data`'s content is *not* arbitrary: every Gramps class
    publishes a complete recursive JSON Schema, so `resolve_column_path`
    checks each path against it (`walk_schema`) before building a
    `JsonPath` at all. A path this class can be constructed with directly,
    bypassing that resolver, is trusted the way any hand-built AST node is.

    Two further guarantees hold regardless of where the path came from:
    every segment is individually type-checked (`str` keys, non-bool `int`
    array indices, or a `ColumnIndex` -- see there), and `str`/`int`
    segments are always bound as query parameters, never interpolated into
    SQL text -- see `_render_json_path`. (A `ColumnIndex` segment is inherently a raw SQL
    column reference, not a bindable value -- see `_render_handle_ref`,
    the only place a `JsonPath` containing one is ever rendered; its
    `column` always comes from the fixed internal `_RELATIONSHIPS`
    registry, never from parsed user input, so this is safe.)

    Usable in `order_by`/keyset pagination as well as `select`/`where`.
    That needed a static type for the value, which the class's own JSON
    Schema now supplies (`path_value_type`): PostgreSQL casts a numeric
    path so it doesn't sort lexicographically, and `COLLATE` is applied
    only when the schema says the value is text -- `text_columns` can't
    answer that for a path, which is why sorting on one was previously out
    of scope. No index backs the extraction, so this is a real scan.
    """

    segments: Tuple[Union[str, int, ColumnIndex], ...]
    base_column: str = "json_data"

    def __post_init__(self) -> None:
        if not self.segments:
            raise QueryError("JsonPath requires at least one segment")
        for segment in self.segments:
            if isinstance(segment, ColumnIndex):
                continue
            if isinstance(segment, bool) or not isinstance(segment, (str, int)):
                raise QueryError(f"invalid JsonPath segment: {segment!r}")


@dataclass(frozen=True)
class RelatedObject:
    """A field reached by following a relationship from the current row to
    another table -- a `Family`'s father (-> `Person`), a `Person`'s birth
    event (-> `Event`), an `Event`'s place (-> `Place`), and so on.
    Resolved via a *correlated scalar subquery*, not a `JOIN`: each
    `RelatedObject`'s subquery is a fully independent SQL scope with its
    own `FROM <target.table>`, correlated back to whatever row it's
    reached from by that table's own (never aliased) name -- confirmed
    live this composes correctly at any depth: sibling subqueries hitting
    the same table (father vs. mother, both `FROM person`) don't collide,
    and chains (nested subqueries, for `birth.place.title`-style paths)
    correlate correctly across levels regardless of nesting -- see
    `_render_related_object`.

    `name`: the relationship's name as used in a path (`"birth"`,
        `"father"`, ...) -- kept for error messages and deriving a default
        response key (`"birth.date.sortval"`); not used by the SQL itself.
    `target`: the `ObjectTypeSpec` of the related table.
    `handle_ref`: how to find the related row's handle on the row this
        `RelatedObject` is reached from -- a plain column name for a
        direct foreign key (`"father_handle"`), or a `JsonPath` with
        exactly one `ColumnIndex` segment for a dynamic, per-row index
        (`event_ref_list[<ref_index_column>].ref`).
    `field`: what to pull from the related row once found -- a plain
        (whitelisted) column name, a `JsonPath` into its `json_data`, or
        another `RelatedObject` to keep chaining.

    Usable in `order_by`/keyset pagination too. A per-row dynamic
    `handle_ref` is no obstacle: the sort and seek predicates re-render the
    whole correlated subquery wherever the value is needed, rather than
    assuming it lives in the base table. Correct, but a subquery per row
    per comparison -- the slowest thing this compiler emits.
    """

    name: str
    target: ObjectTypeSpec
    handle_ref: ColumnRef
    field: ColumnRef


# Registry of relationship roots, keyed by the *current* table -- the only
# thing that varies per relationship is which table it targets and how to
# find the related row's handle; what to extract from that row (`field`) is
# supplied by whatever's left of the path once the relationship name is
# consumed (see `resolve_column_path`). Adding a new relationship (e.g. a
# Citation's source) is one registry entry, not new rendering code.
_RELATIONSHIPS: dict[str, dict[str, Tuple[ObjectTypeSpec, ColumnRef]]] = {
    PERSON.table: {
        "birth": (
            EVENT,
            JsonPath(("event_ref_list", ColumnIndex("birth_ref_index"), "ref")),
        ),
        "death": (
            EVENT,
            JsonPath(("event_ref_list", ColumnIndex("death_ref_index"), "ref")),
        ),
    },
    FAMILY.table: {
        "father": (PERSON, "father_handle"),
        "mother": (PERSON, "mother_handle"),
    },
    EVENT.table: {
        "place": (PLACE, "place"),
    },
    CITATION.table: {
        "source": (SOURCE, "source_handle"),
    },
    PLACE.table: {
        # Self-referencing (Place -> Place), the first entry in this row's
        # own placeref_list -- a real, indexed flat column in Gramps' own
        # DBAPI schema (`enclosed_by VARCHAR(50)`), already exposed via
        # PLACE's extra_columns but never registered as a relationship
        # until now. Distinct from the `enclosing_places` Collection
        # (one-to-many, the full placeref_list with its date ranges) --
        # this is just the one, denormalized "primary enclosing place"
        # handle Gramps' own backend maintains for fast lookups.
        "enclosed_by": (PLACE, "enclosed_by"),
    },
}


def relationship_target(spec: ObjectTypeSpec, name: str) -> Optional[ObjectTypeSpec]:
    """The `ObjectTypeSpec` `name` reaches from `spec`'s table via
    `_RELATIONSHIPS`, or `None` if `name` isn't a relationship there --
    `resolve_column_path`'s own relationship lookup, exposed standalone for
    callers that only need "what type is on the far side of this hop,"
    not a full path resolution (see `query_lang.py`'s
    `_collection_reached_via_relationship_hop`, which walks a multi-hop
    chain one name at a time using this).
    """
    hop = _RELATIONSHIPS.get(spec.table, {}).get(name)
    return None if hop is None else hop[0]


def relationship_link(spec: ObjectTypeSpec, name: str) -> Optional["ColumnRef"]:
    """The field on `spec`'s own row that holds relationship `name`'s
    handle (`father` -> `father_handle`), or `None` if `name` isn't a
    relationship there -- what `[f.father for f in ...]` counts: two
    families have the same father when they hold the same handle."""
    hop = _RELATIONSHIPS.get(spec.table, {}).get(name)
    if hop is None:
        return None
    link = hop[1]
    if isinstance(link, str):
        return resolve_column_path(spec, (link,))
    return link


@dataclass(frozen=True)
class Collection:
    """A one-to-many relationship -- a list of handles (or handle-bearing ref
    objects) reached from the current row, e.g. a `Family`'s children.

    Unlike `RelatedObject`, never appears as a dotted-path segment (`children.
    surname` would be ambiguous -- which child?) -- only as `Exists`'s target,
    looked up via `resolve_collection`, a separate namespace from
    `_RELATIONSHIPS` on purpose.

    `list_path`: where the list of related items lives in the current row's
        `json_data` (always a single top-level key today, e.g.
        `child_ref_list`, `note_list`).
    `ref_field`: the sub-key that holds each item's handle, for a list of ref
        objects (`"ref"`, for `ChildRef`/`EventRef`/... entries) -- `None`
        for a list that's already plain handle strings (`note_list`,
        `tag_list`).

    `self_link_field`/`self_link_ref_field` (both `None` for every ordinary
    collection above) mark a *self-linked* collection instead -- one whose
    condition isn't about the joined target row's own fields at all, but
    about one entry in *that row's own* array (`self_link_field`, e.g.
    `"child_ref_list"`) that links back to the *current* (outer) row --
    found by matching `self_link_ref_field` (e.g. `"ref"`) against the
    outer row's own handle. `Person.child_refs` (query_lang.py's
    `_COLLECTIONS`) is the one concrete case so far: "for each of my parent
    families, the one `ChildRef` entry (if any) that is me" -- see
    `ROADMAP.md`'s "adopted" write-up for why this needed its own construct
    rather than a general "condition sees the outer row" mechanism. No new
    AST node needed for this -- `Exists`/`CollectionCount` render it via a
    second, correlated unnest stage in `_collection_subquery_body`, and the
    condition's own `JsonPath`s already carry `base_column="link.value"`
    (set once, at parse time -- see `query_lang.py`'s handling of
    `self_link_field`), the same trick `any()`'s `base_column="je.value"`
    (`je1.value`, ... when nested) already uses, just a second alias since
    a self-linked collection's own `list_path` unnest already claims `je`.
    """

    name: str
    target: ObjectTypeSpec
    list_path: JsonPath
    ref_field: Optional[str]
    self_link_field: Optional[str] = None
    self_link_ref_field: Optional[str] = None
    #: A *reverse* self-linked collection (`Event.event_refs`): the entries
    #: are in these types' own `self_link_field` arrays, in records that
    #: point at the current row, found through Gramps' `reference` table
    #: rather than a list on the current row (`list_path` is unused, and
    #: set to the referrers' own list name only because it can't be empty).
    #: `target` is the first of them, for the entry's element spec. See
    #: `_referring_bodies`.
    referrers: Tuple[ObjectTypeSpec, ...] = ()
    #: `backlinks['Person']`: the records of this class that point at the
    #: current row, found through Gramps' `reference` table (`target` is
    #: that class's spec; `list_path` is unused). Ordered by handle, byte by
    #: byte, for `[n]`. See `resolve_collection` and `_collection_subquery_body`.
    backlink_class: Optional[str] = None
    #: `Person.siblings`: the records reached by walking these collections
    #: in turn from the current row (`parent_families`, then each one's
    #: `children`), each once, never the current row itself; `list_path`
    #: is unused. Ordered by handle, like `backlink_class`, for `[n]`.
    via_chain: Tuple["Collection", ...] = ()


@dataclass(frozen=True)
class Referrer:
    """`referrer.<path>` inside a self-linked collection's condition: the
    path read from the record the link entry is stored in -- the Family
    holding a `child_refs` ChildRef, the Person or Family holding an
    `event_refs` EventRef.

    `fields` has one `(type, ColumnRef or None)` per type the record can
    be, `None` where the path doesn't exist on that type (a Family has no
    `primary_name`), which gives no value. In SQL each type is its own
    branch, whose row is the spec it's compiled against; see
    `field_for`.
    """

    fields: Tuple[Tuple[ObjectTypeSpec, Optional["ColumnRef"]], ...]

    def field_for(self, table: str) -> Optional["ColumnRef"]:
        for spec, field in self.fields:
            if spec.table == table:
                return field
        return None

    def first(self) -> Tuple[ObjectTypeSpec, "ColumnRef"]:
        """The first type the path exists on, and the path there -- what
        the type checks (`ref_value_type`, ...) read."""
        for spec, field in self.fields:
            if field is not None:
                return spec, field
        raise QueryError("referrer path resolves on no type")

    def __repr__(self) -> str:
        return "Referrer(" + ", ".join(f"{s.table}: {f!r}" for s, f in self.fields) + ")"


@dataclass(frozen=True)
class LinkPick:
    """`[r.<field> for r in event_refs if <condition>][<index>]` -- one
    entry of a reverse self-linked collection (see `Collection.referrers`),
    `field` read from it (an entry field against `link.value`, or a
    `Referrer`), or the entry itself when `field` is `None`. NULL when
    fewer match.

    Entries are ordered by referrer type (as listed in `referrers`, so
    people before families), then the referrer's handle, then position in
    its list -- the same order on SQLite, PostgreSQL and the evaluator.
    """

    collection: Collection
    owner: ObjectTypeSpec
    element_spec: ObjectTypeSpec
    condition: Optional[Any]
    index: int
    field: Optional["ColumnRef"] = None

    def __repr__(self) -> str:
        return f"LinkPick({self.collection.name!r}, {self.condition!r}, {self.index}, {self.field!r})"


@dataclass(frozen=True)
class CollectionCount:
    """How many rows in a `Collection` match an optional `condition` -- the
    value-returning counterpart to `Exists` (a boolean). `count(children) > 2`
    compiles to an ordinary `Gt(CollectionCount(children, None), 2)` -- no new
    `Comparison` subclass needed, unlike `Exists`, which has to be its own
    top-level boolean AST node since a bare `exists(...)` *is* the condition.

    `condition=None` means "count every related row" -- `count(children)`,
    not narrowed by any field of the children themselves.

    Shares `Exists`'s subquery body (`_collection_subquery_body`) verbatim,
    just wrapped as `(SELECT COUNT(*) FROM ...)` instead of
    `EXISTS (SELECT 1 FROM ...)` -- see `_render_collection_count`. Also
    covers `Backlinks` (defined just below), whose body comes from
    `_backlinks_subquery_body` instead -- see `Exists`'s own docstring for
    why.
    """

    collection: "Union[Collection, Backlinks]"
    condition: Optional[Any] = None
    #: `len([f.father for f in parent_families])`: count only the rows where
    #: this field (resolved against the related row) has a value, and with
    #: `distinct`, each value once -- `len(distinct([...]))`. See
    #: `_count_expression`.
    projection: Optional["ColumnRef"] = None
    distinct: bool = False
    #: `len([c for f in parent_families for c in f.children])`: the
    #: collections (each with its condition, or `None`) walked before
    #: `collection`, outermost first -- each one's entries are the rows the
    #: next one is read from. Empty for an ordinary one-`for` count.
    via: Tuple[Tuple["Collection", Optional[Any]], ...] = ()
    #: As `Exists.stored_handles`: `len([c for c in children if c in
    #: ancestors(...)])` counts the stored list's entries alone.
    stored_handles: bool = field(default=False, repr=False, compare=False)


@dataclass(frozen=True)
class JsonArrayExists:
    """`any(path, condition)` -- a boolean membership test over a plain JSON
    array already living inside the current row's own `json_data` (or
    reached by crossing a relationship first, `father.attribute_list`), the
    intra-record counterpart to `Exists`'s cross-table `Collection` --
    *no target table at all*, unlike `Exists`/`CollectionCount`.

    `array`: a `JsonPath` (same-row array) or a `RelatedObject` chain ending
    in one -- see `resolve_any_path`. `element_spec`: the synthetic
    `ObjectTypeSpec` (`table=""`, no flat columns) `condition`'s own fields
    resolve against, `resolve_any_path`'s own return -- every field inside
    `condition` is a `JsonPath` with `base_column` set to the element's
    unnest alias (`je.value` at the top level, `je1.value`, `je2.value`,
    ... for an `any()` nested in another's condition -- see
    `_next_element_depth`), so `condition.compile()` needs no special
    handling at all, just an ordinary `Comparison`/`And`/`Or`/`Not` tree
    whose `JsonPath`s happen to render against the array-element alias
    instead of `json_data` -- see `_json_array_subquery_body`.
    `condition=None` means "the array has at least one element at all" --
    not how `any(path)` (no condition) is actually compiled today (see
    `query_lang.py`'s `_translate_any_call`, which routes that case through
    the cheaper `Length`/`json_array_length` instead), but a coherent,
    equally correct shape at this AST level regardless.
    """

    array: "ColumnRef"
    element_spec: ObjectTypeSpec
    condition: Optional[Any] = None

    def compile(
        self,
        spec: ObjectTypeSpec,
        dialect: Optional[Dialect] = None,
        treeid: Optional[int] = None,
        collation: Optional[str] = None,
    ) -> Tuple[str, list]:
        if dialect is None:
            raise QueryError(
                "a dialect is required to compile any(...) over a JSON array, "
                "but none was given"
            )
        body, params = _json_array_subquery_body(
            self.array, self.condition, self.element_spec, spec, dialect, treeid, collation
        )
        return f"EXISTS (SELECT 1 FROM {body})", params

    def __repr__(self) -> str:
        return f"JsonArrayExists({self.array!r}, {self.condition!r})"


@dataclass(frozen=True)
class JsonArrayCount:
    """`len(path, condition)` -- how many elements of a plain JSON array
    (see `JsonArrayExists`'s own docstring for `array`/`element_spec`)
    match `condition`. The value-returning counterpart to `JsonArrayExists`,
    exactly as `CollectionCount` is to `Exists` -- shares
    `_json_array_subquery_body` verbatim, just wrapped as
    `(SELECT COUNT(*) FROM ...)` instead of `EXISTS (SELECT 1 FROM ...)`.
    """

    array: "ColumnRef"
    element_spec: ObjectTypeSpec
    condition: Optional[Any] = None
    #: Same as `CollectionCount.projection`/`distinct`, for a list inside
    #: the record (`len(distinct([n.surname for n in alternate_names]))`).
    projection: Optional["ColumnRef"] = None
    distinct: bool = False

    def __repr__(self) -> str:
        if self.projection is None:
            return f"JsonArrayCount({self.array!r}, {self.condition!r})"
        return (
            f"JsonArrayCount({self.array!r}, {self.condition!r}, "
            f"{self.projection!r}, distinct={self.distinct!r})"
        )


#: The arithmetic operators an expression may use, Python's spelling.
ARITHMETIC_OPS = ("+", "-", "*", "/", "//")


@dataclass(frozen=True)
class Arithmetic:
    """`left <op> right` over numbers: `death.date.dateval[2] -
    birth.date.dateval[2]`, `(death.date.sortval - birth.date.sortval) //
    365`. Each side is a number literal, a numeric `ColumnRef` (a path, a
    count, a picked entry) or another `Arithmetic`.

    Means what Python means, with SQL's missing values: a side with no value
    gives no value, and so does dividing by zero (rather than an error). A
    number read from a date that has none (`sortval` 0) counts as no value
    -- see `undated_guard`.
    `/` is true division; `//` rounds down (toward minus infinity, as in
    Python, not toward zero as SQL's integer division does).

    `integral`: whether the result is a whole number (`+`/`-`/`*` of whole
    numbers, and every `//`), which PostgreSQL casts it back to so a
    client gets `80`, not `80.0` or a decimal.
    """

    op: str
    left: Any
    right: Any
    integral: bool

    def __post_init__(self) -> None:
        if self.op not in ARITHMETIC_OPS:
            raise QueryError(f"unsupported arithmetic operator: {self.op!r}")
        for side in (self.left, self.right):
            if isinstance(side, bool):
                raise QueryError("arithmetic needs numbers, not True/False")

    def __repr__(self) -> str:
        return f"Arithmetic({self.left!r} {self.op} {self.right!r})"


@dataclass(frozen=True)
class Concat:
    """Text joined with `+`: `primary_name.first_name + ' ' +
    primary_name.call`. Each part is a literal `str` or a text `ColumnRef`
    (a path, a link's field, a picked entry); a flat column is always a
    `FlatColumnRef` here, so a bare `str` is never a column name.

    Means what Python means, with SQL's missing values: a part with no
    value gives no value, as `Arithmetic` does. An empty string is a value
    (Gramps stores an unset name as `''`), so it joins as nothing.
    """

    parts: Tuple[Any, ...]

    def __post_init__(self) -> None:
        if len(self.parts) < 2:
            raise QueryError("joining text needs at least two parts")
        for part in self.parts:
            if isinstance(part, (bool, int, float)) or isinstance(part, Concat):
                raise QueryError(f"text can only be joined with text, not {part!r}")

    def __repr__(self) -> str:
        return "Concat(" + " + ".join(repr(part) for part in self.parts) + ")"


#: What a `Coalesce` part counts as empty, by kind: Python's falsy text and
#: number.
COALESCE_EMPTY = {"text": "", "number": 0}


@dataclass(frozen=True)
class Coalesce:
    """`a or b or c` as a value: `primary_name.call or
    primary_name.first_name`. Means what Python's `or` means -- the first
    part that isn't empty, else the last part as it is -- with a missing
    value counting as empty. Empty is `''` for text and `0` for a number,
    so `birth.date.sortval or death.date.sortval` skips an undated birth.

    Each part is a literal (`str` for text, `int`/`float` for a number) or
    a `ColumnRef` of the same `kind` (`"text"` or `"number"`); a flat
    column is always a `FlatColumnRef`, as in `Concat`. `integral`: for
    numbers, whether every part is a whole number (see `Arithmetic`).
    """

    parts: Tuple[Any, ...]
    kind: str
    integral: bool = False

    def __post_init__(self) -> None:
        if self.kind not in COALESCE_EMPTY:
            raise QueryError(f"unsupported kind for 'or': {self.kind!r}")
        if len(self.parts) < 2:
            raise QueryError("'or' needs at least two parts")
        for part in self.parts:
            if isinstance(part, bool):
                raise QueryError("'or' picks between text or numbers, not True/False")

    def __repr__(self) -> str:
        return "Coalesce(" + " or ".join(repr(part) for part in self.parts) + ")"


@dataclass(frozen=True)
class CollectionPick:
    """`[f for f in parent_families if <condition>][<index>]` -- the handle
    of the `index`-th related record (in the order the collection lists
    them) that matches `condition` (every one, if `None`). Only ever a
    `RelatedObject.handle_ref`, so the path goes on into that record
    exactly as it does after `father` or `parent_families[0]`:
    `[f for f in parent_families if f.father.surname == 'Smith'][0].mother.primary_name`.

    `owner`: the type whose row lists the collection, for the subquery's
    correlation (see `_render_collection_pick`). Not for `Backlinks` or a
    self-linked collection -- see `query_lang.py`'s `_translate_pick`.
    """

    collection: Collection
    owner: ObjectTypeSpec
    condition: Optional[Any]
    index: int

    def __repr__(self) -> str:
        return f"CollectionPick({self.collection.name!r}, {self.condition!r}, {self.index})"


@dataclass(frozen=True)
class JsonArrayPick:
    """`[a.value for a in attribute_list if <condition>][<index>]` -- one
    element of a plain JSON array (see `JsonArrayExists` for `array`/
    `element_spec`): the `index`-th, in stored order, of those matching
    `condition` (every one, if `None`), then `field` read from it (a
    `JsonPath` against the element, `base_column` its unnest alias), or the
    element itself when `field` is `None`. NULL when fewer match.
    """

    array: "ColumnRef"
    element_spec: ObjectTypeSpec
    condition: Optional[Any]
    index: int
    field: Optional[JsonPath] = None

    def __repr__(self) -> str:
        return (
            f"JsonArrayPick({self.array!r}, {self.condition!r}, {self.index}, {self.field!r})"
        )


@dataclass(frozen=True)
class Backlinks:
    """Pseudo-collection: `EXISTS`/`COUNT` against Gramps' own `reference`
    table (`obj_handle, obj_class, ref_handle, ref_class` -- see
    `gramps/plugins/db/dbapi/dbapi.py`'s `CREATE TABLE reference`, and
    `find_backlink_handles()` there for the same lookup done row-by-row)
    rather than a list living in the current row's own `json_data`. Unlike
    `Collection`, there's no `list_path`/`ref_field` (nothing to unnest out
    of this row) and no single `target` (a backlink's referrer can be any
    of the ten object types at once, told apart only by `reference`'s own
    `obj_class` column) -- so it's registered and dispatched on separately
    everywhere a `Collection` is (`_COLLECTIONS`, `Exists.compile`,
    `_render_collection_count`), rather than trying to squeeze it into
    `Collection`'s shape.
    """

    name: str = "backlinks"


@dataclass(frozen=True)
class BacklinkClassFilter:
    """`Backlinks`'s only supported condition shape: a single comparison
    against the referrer's class name -- `exists(backlinks, _class ==
    "Person")`. `_class` matches the field name every object's own
    serialized JSON already uses for its type (gramps-web-api's
    `NoteSchema`/etc.'s `_class`), not `obj_class` (the physical
    `reference` row's own column name -- see `_backlinks_subquery_body`),
    so a `where_expr` author never needs to know that table exists.

    Deliberately not a general `Comparison`/boolean tree the way every
    other collection's condition is: a backlink's referrer can be any of
    the ten object types, so there's no single schema to resolve a richer
    field path (`primary_name.surname`) against -- see the "Reverse
    relationships" item in ROADMAP.md for that larger, deliberately
    out-of-scope feature. `op` is `"eq"`/`"ne"`/`"in"`; `value` is a class
    name string (`"eq"`/`"ne"`) or a list of them (`"in"`).
    """

    op: str
    value: Any


@dataclass(frozen=True)
class Length:
    """How many elements are in a JSON array already living inside the
    current row's own `json_data` -- `len(primary_name.surname_list) > 1`
    compiles to `Gt(Length(JsonPath(("primary_name", "surname_list"))), 1)`,
    the same "column can be a computed value" shape `CollectionCount` uses
    for `count(...)`.

    Unlike `CollectionCount` (always crosses to another table via a
    registered `Collection`), `Length` never leaves the current row -- no
    target table, no condition on elements (that's `any(...)`'s job, see
    ROADMAP.md). `inner` is a `JsonPath` for `len(attribute_list)`, or a
    `RelatedObject` chain whose own innermost `field` is a `JsonPath` for
    `len(father.aka_surnames)` -- see `_render_related_object`'s field
    dispatch and `resolve_length_path`.

    Missing path and a non-array JSON value both evaluate/render as `0`, not
    `NULL` -- "no list recorded" reads as "zero", not "unknown" (see
    ROADMAP.md's `len()` write-up for the alternative considered and
    rejected).
    """

    inner: "ColumnRef"


def resolve_length_path(
    spec: ObjectTypeSpec, segments: Sequence[Union[str, int]], base_column: str = "json_data"
) -> "ColumnRef":
    """Resolve `len(path)`'s argument -- the same `resolve_column_path` used
    for any other path, with the result wrapped in `Length`.

    A same-row path resolves to a plain `JsonPath`, wrapped directly
    (`Length(JsonPath(...))`). A path crossing a relationship
    (`father.aka_surnames`) resolves to a `RelatedObject` chain instead --
    `Length` only means something applied to the JSON array at the very end
    of that chain, so it's pushed down onto the chain's innermost `field`
    rather than wrapping the whole `RelatedObject` (which would ask "the
    length of a related *object*", not of one of its fields).

    `base_column` is `resolve_column_path`'s own: inside an `any()`
    condition it's the array element (`je.value`), not the row's
    `json_data` -- `any(event_ref_list, any(citation_list))` measures each
    event reference's `citation_list`, not the person's.
    """
    ref = resolve_column_path(spec, segments, base_column)
    if isinstance(ref, RelatedObject):
        return replace(ref, field=_wrap_length(ref.field))
    return _wrap_length(ref)


def _wrap_length(field: "ColumnRef") -> "ColumnRef":
    if isinstance(field, RelatedObject):
        return replace(field, field=_wrap_length(field.field))
    if not isinstance(field, JsonPath):
        name = field.name if isinstance(field, FlatColumnRef) else field
        raise QueryError(
            f"{name} isn't a list, so it can't be counted or tested with any(...) -- "
            f"len() and any() take a list on the record (attribute_list, event_ref_list) "
            f"or a collection (events, notes)"
        )
    return Length(field)


def _terminal_json_path(ref: "ColumnRef", spec: ObjectTypeSpec) -> Tuple[JsonPath, ObjectTypeSpec]:
    """The `JsonPath` at the very end of a (possibly relationship-crossing)
    `ColumnRef` chain, plus the `ObjectTypeSpec` that path's segments
    actually resolve against -- `spec` itself for a same-row path, or the
    innermost `RelatedObject.target` for a chain (`father.attribute_list`).
    `resolve_any_path` needs this to `walk_schema` the array's own schema
    node, which `resolve_column_path`'s return value alone doesn't carry.
    """
    if isinstance(ref, RelatedObject):
        return _terminal_json_path(ref.field, ref.target)
    if isinstance(ref, JsonPath):
        return ref, spec
    name = ref.name if isinstance(ref, FlatColumnRef) else ref if isinstance(ref, str) else "this value"
    raise QueryError(
        f"{name} isn't a list -- a loop, any() and len() go over a list on the record "
        f"(attribute_list, alternate_names) or a collection (events, notes)"
    )


def _element_alias(depth: int) -> str:
    """The unnest alias for an `any()` at nesting `depth`: `je`, then
    `je1`, `je2`, ..."""
    return f"je{depth}" if depth else "je"


def _next_element_depth(spec: ObjectTypeSpec) -> int:
    """The nesting depth an `any()`/`len(..., condition)` over `spec`
    unnests its array at: 0 (`je`) at the top level or directly inside a
    `Collection`'s condition (its own subquery, where no other `je` is
    read), then one deeper than `spec`'s own for each `any()` nested inside
    another one's condition (or inside a self-linked `Collection`'s,
    `link`) -- each level needs its own alias, since the inner unnest reads
    the outer level's element (`json_each(je.value, ...) AS je1`) and its
    condition must still reach its own one."""
    if spec.element_base_column is None:
        return 0
    return spec.element_depth + 1


def resolve_any_path(
    spec: ObjectTypeSpec, segments: Sequence[Union[str, int]], base_column: Optional[str] = None
) -> Tuple["ColumnRef", ObjectTypeSpec]:
    """Resolve `any(path, condition)`'s/`len(path, condition)`'s array-path
    argument -- the same `resolve_column_path` used for any other path,
    plus validation that it lands on a list-of-structs JSON array (not a
    plain scalar list like `note_list`/`tag_list` -- those have no
    sub-field to write a condition against; `len(path) > 0`/`any(path)`
    alone already cover "has any at all" for them), and the synthetic
    `ObjectTypeSpec` the condition itself resolves against.

    `base_column` (almost always left unset, for `_next_element_depth`'s
    `je.value`/`je1.value`/... by nesting depth) is stored on the
    returned `element_spec` (see `ObjectTypeSpec.element_base_column`'s own
    docstring) -- the one exception is a *self-linked* `Collection`'s own
    condition (`Person.child_refs`, see `Collection`'s docstring), which
    reuses this same function to derive its `ChildRef` element spec but
    needs its condition's fields to render against `"link.value"` instead,
    a different SQL alias from `any()`'s own `"je.value"` (see
    `query_lang.py`'s `_collection_condition_spec`).

    Returns `(array_ref, element_spec)` -- `array_ref` is a `JsonPath`
    (same-row array) or a `RelatedObject` chain ending in one
    (`father.attribute_list`), returned as-is, *not* wrapped in anything
    (unlike `resolve_length_path`'s `Length`-wrapping) -- `JsonArrayExists`/
    `JsonArrayCount` hold it directly and resolve where it lives themselves,
    at render time (see `_resolve_array_location`).

    `element_spec.cls` -- the real Gramps class an array element
    deserializes to (`Attribute`, `Name`, `Surname`, ...) -- comes from the
    schema node's own `items["_class"]["enum"][0]`, *not*
    `items["title"]`: verified live that `title` is a human-readable label
    that happens to match the class name for `Attribute`/`Name`/`Address`
    (coincidence, not a rule) but not for every list-of-structs field --
    `Family.child_ref_list`'s `items["title"]` is `"Child Reference"`, while
    its `_class` enum is `["ChildRef"]`, the real, importable
    `gramps.gen.lib` class name every serialized JSON object already
    carries for exactly this purpose (see `Backlinks`'s own `_class`
    condition field).
    """
    element_depth = _next_element_depth(spec)
    if base_column is None:
        base_column = f"{_element_alias(element_depth)}.value"
    # Inside another any()'s condition, the array lives on that level's
    # element, not on the row's json_data.
    ref = resolve_column_path(spec, segments, spec.element_base_column or "json_data")
    array_path, owning_spec = _terminal_json_path(ref, spec)
    schema = walk_schema(owning_spec, array_path.segments)
    path_text = ".".join(str(s) for s in segments)
    if schema.get("type") != "array":
        raise QueryError(
            f"{path_text} is {_a(_describe_schema(schema))}, not a list -- any() and len() "
            f"take a list (attribute_list, alternate_names) or a collection (events, notes)"
        )
    items_schema = schema.get("items", {})
    if items_schema.get("type") != "object":
        # `note_list` holds handles: point at the collection that follows them.
        via = [
            name
            for name, collection in _COLLECTIONS.get(owning_spec.table, {}).items()
            if isinstance(collection, Collection)
            and not collection.self_link_field
            and not collection.backlink_class
            and not collection.via_chain
            and collection.list_path.segments == tuple(array_path.segments)
        ]
        hint = (
            f"; to test the {_record_name(_COLLECTIONS[owning_spec.table][via[0]].target)} "
            f"records themselves, loop over {via[0]}: any(x.gramps_id == ... for x in {via[0]})"
            if via
            else ""
        )
        raise QueryError(
            f"{path_text} holds plain values, with no fields for a condition to test -- "
            f"any({path_text}) or len({path_text}) alone count or test them{hint}"
        )
    class_name = items_schema.get("properties", {}).get("_class", {}).get("enum", [None])[0]
    if not class_name or not hasattr(gramps_lib, class_name):
        raise QueryError(
            f"any(...)/len(...) can't determine the element type of {path_text!r}"
        )
    element_cls = getattr(gramps_lib, class_name)
    element_spec = ObjectTypeSpec(
        table="",
        columns=frozenset(),
        text_columns=frozenset(),
        bool_columns=frozenset(),
        cls=element_cls,
        element_base_column=base_column,
        element_depth=element_depth,
    )
    return ref, element_spec


def _generic_collections(
    *, notes: bool = False, citations: bool = False, media: bool = False, tags: bool = False
) -> dict[str, Collection]:
    """The subset of `note_list`/`citation_list`/`media_list`/`tag_list`
    a given object type actually has -- these four recur across most of the
    ten primary types (every type inheriting `NoteBase`/`CitationBase`/
    `MediaBase`/`TagBase` in Gramps core), but not uniformly: e.g. `Source`
    has no `citation_list` (a source doesn't cite other citations), and
    `Repository` has neither `citation_list` nor `media_list`. Each caller
    below passes only the flags matching what that type's Gramps class
    actually inherits (verified against `gramps/gen/lib/*.py`, not guessed).

    `note_list`/`citation_list`/`tag_list` are flat handle lists
    (`ref_field=None`); `media_list` is a list of `MediaRef` objects
    (`ref_field="ref"`) -- the two `Collection` shapes `children`/`notes`
    already proved out.
    """
    entries: dict[str, Collection] = {}
    if notes:
        entries["notes"] = Collection("notes", NOTE, JsonPath(("note_list",)), None)
    if citations:
        entries["citations"] = Collection(
            "citations", CITATION, JsonPath(("citation_list",)), None
        )
    if media:
        entries["media"] = Collection("media", MEDIA, JsonPath(("media_list",)), "ref")
    if tags:
        entries["tags"] = Collection("tags", TAG, JsonPath(("tag_list",)), None)
    return entries


# Registry of one-to-many collection roots, keyed by the *current* table --
# mirrors `_RELATIONSHIPS`'s shape, but for `EXISTS`-style membership tests
# (see `Exists`) rather than a single correlated scalar subquery.
#
# Every entry here is one of exactly two shapes (`children`/`notes` proved
# both out first): a ref-object list needing `.ref` extraction
# (`ref_field="ref"` -- `child_ref_list`, `event_ref_list`, `person_ref_list`,
# `media_list`, `placeref_list`, `reporef_list`), or a flat handle list that's
# already the handle itself (`ref_field=None` -- `note_list`,
# `citation_list`, `tag_list`, `family_list`, `parent_family_list`). Adding
# each was confirmed against the real Gramps object model
# (`gramps/gen/lib/*.py`'s base classes and field definitions), not assumed
# from naming alone.
_COLLECTIONS: dict[str, dict[str, Collection]] = {
    PERSON.table: {
        **_generic_collections(notes=True, citations=True, media=True, tags=True),
        "families": Collection("families", FAMILY, JsonPath(("family_list",)), None),
        "parent_families": Collection(
            "parent_families", FAMILY, JsonPath(("parent_family_list",)), None
        ),
        # Self-linked: iterates the exact same parent_family_list as
        # parent_families above, but the condition is about the specific
        # ChildRef entry (frel/mrel, ...) that names *this* person as a
        # child in that family -- not the joined Family row's own fields.
        # See Collection's own docstring and ROADMAP.md's "adopted"
        # write-up for why this needed its own registered shape.
        "child_refs": Collection(
            "child_refs",
            FAMILY,
            JsonPath(("parent_family_list",)),
            None,
            self_link_field="child_ref_list",
            self_link_ref_field="ref",
        ),
        "associations": Collection(
            "associations", PERSON, JsonPath(("person_ref_list",)), "ref"
        ),
        "events": Collection("events", EVENT, JsonPath(("event_ref_list",)), "ref"),
    },
    FAMILY.table: {
        "children": Collection("children", PERSON, JsonPath(("child_ref_list",)), "ref"),
        **_generic_collections(notes=True, citations=True, media=True, tags=True),
        "events": Collection("events", EVENT, JsonPath(("event_ref_list",)), "ref"),
    },
    EVENT.table: {
        **_generic_collections(notes=True, citations=True, media=True, tags=True),
        # Reverse self-linked: the EventRef entries in people's and
        # families' own event_ref_list that point at this event, each with
        # its role; `referrer` is the person or family. See
        # Collection.referrers.
        "event_refs": Collection(
            "event_refs",
            PERSON,
            JsonPath(("event_ref_list",)),  # unused, see Collection.referrers
            None,
            self_link_field="event_ref_list",
            self_link_ref_field="ref",
            referrers=(PERSON, FAMILY),
        ),
    },
    PLACE.table: {
        **_generic_collections(notes=True, citations=True, media=True, tags=True),
        "enclosing_places": Collection(
            "enclosing_places", PLACE, JsonPath(("placeref_list",)), "ref"
        ),
    },
    SOURCE.table: {
        **_generic_collections(notes=True, media=True, tags=True),
        "repositories": Collection(
            "repositories", REPOSITORY, JsonPath(("reporef_list",)), "ref"
        ),
    },
    CITATION.table: {
        **_generic_collections(notes=True, media=True, tags=True),
    },
    REPOSITORY.table: {
        **_generic_collections(notes=True, tags=True),
    },
    MEDIA.table: {
        **_generic_collections(notes=True, citations=True, tags=True),
    },
    NOTE.table: {
        **_generic_collections(tags=True),
    },
}

# Everyone recorded as a child in one of the person's parent families, but
# the person. Each once, even someone in two of those families.
_COLLECTIONS[PERSON.table]["siblings"] = Collection(
    "siblings",
    PERSON,
    JsonPath(("parent_family_list",)),  # unused, see Collection.via_chain
    None,
    via_chain=(_COLLECTIONS[PERSON.table]["parent_families"], _COLLECTIONS[FAMILY.table]["children"]),
)

# Every one of the ten object types can be pointed to by something else --
# even Tag, via any other type's own tag_list -- so "backlinks" is injected
# into every table uniformly here, rather than repeated by hand in each
# `_COLLECTIONS[...]` entry above the way the four optional
# `_generic_collections()` flags (which really do vary per type) are.
# `setdefault` also covers `TAG.table`, which -- unlike the other nine --
# has no forward collections at all today, so it has no dict entry above yet.
for _table in (
    PERSON.table, FAMILY.table, EVENT.table, PLACE.table, REPOSITORY.table,
    SOURCE.table, CITATION.table, MEDIA.table, NOTE.table, TAG.table,
):
    _COLLECTIONS.setdefault(_table, {})["backlinks"] = Backlinks()
del _table


def _check_no_collection_relationship_name_collisions() -> None:
    for table, collections in _COLLECTIONS.items():
        overlap = set(collections) & set(_RELATIONSHIPS.get(table, {}))
        if overlap:
            raise QueryError(
                f"name collides between a relationship and a collection on "
                f"{table!r}: {sorted(overlap)}"
            )


_check_no_collection_relationship_name_collisions()


#: `backlinks['Person']`, as a collection name (query_lang.py writes the
#: bracketed form into the name, so the wire format carries it as typed).
_TYPED_BACKLINKS_RE = re.compile(r"""backlinks\[(?:'([A-Za-z]+)'|"([A-Za-z]+)")\]\Z""")


def _typed_backlinks(name: str) -> Optional[Collection]:
    """The collection `backlinks['<Class>']` names, or `None` when `name`
    isn't spelled that way. Any of the ten record classes can be named:
    every one can point at something."""
    match = _TYPED_BACKLINKS_RE.match(name)
    if match is None:
        return None
    class_name = match.group(1) or match.group(2)
    target = _SPECS_BY_CLASS.get(class_name)
    if target is None:
        raise QueryError(
            f"backlinks[{class_name!r}]: {class_name!r} isn't a kind of record "
            f"(known: {', '.join(sorted(_SPECS_BY_CLASS))})"
        )
    return Collection(
        f"backlinks['{class_name}']",
        target,
        JsonPath(("handle",)),  # unused, see Collection.backlink_class
        None,
        backlink_class=class_name,
    )


def resolve_collection(spec: ObjectTypeSpec, name: str) -> Union[Collection, Backlinks]:
    """Look up a `Collection` (or `Backlinks`) by name on `spec`'s table --
    `exists(...)`'s first argument, resolved the same way
    `resolve_column_path` resolves a `_RELATIONSHIPS` name, just from the
    separate `_COLLECTIONS` namespace. Every caller needs its own
    `isinstance(..., Backlinks)` branch before touching `Collection`-only
    fields like `.target` -- see `Exists.compile`/`_render_collection_count`
    in this module, and `query_lang.py`'s `_translate_exists_call`/
    `_translate_count_call`/`_node_from_json`/`json_column_to_ref`.
    """
    typed = _typed_backlinks(name)
    if typed is not None:
        return typed
    collections = _COLLECTIONS.get(spec.table, {})
    if name not in collections:
        raise QueryError(
            f"{name!r} isn't a collection of {_record_name(spec)}"
            f"{_did_you_mean(name, collections)} (its collections: "
            f"{', '.join(sorted(collections)) or 'none'})"
        )
    return collections[name]


def _resolve_indexed_collection_hop(
    spec: ObjectTypeSpec, segments: Sequence[Union[str, int]], base_column: str
) -> Optional[RelatedObject]:
    """`<collection>[<n>].<field>` -- the record the n-th entry of a
    collection links to, read like a one-to-one relationship:
    `parent_families[0].father.primary_name` (a person's main parents'
    father), `citations[0].source.title`, `children[1].birth.date`.

    Compiles to the same correlated subquery a `RelatedObject` always does,
    with the handle read from that entry of the collection's own list
    (`parent_family_list[0]`, `child_ref_list[1].ref`). An entry that isn't
    there gives NULL, the same as a missing birth event.

    Returns `None` when `segments` isn't this shape, so the caller goes on
    to its other readings. Only an ordinary collection stored on the row
    itself qualifies: not `backlinks` (stored on other rows), and not a
    self-linked one such as `child_refs` (its entries are about this person,
    not a record to hop to). Never inside an `any()`/`len()` condition
    (`base_column` other than `json_data`), where a hop's handle would have
    to come from the array element rather than the row.
    """
    if base_column != "json_data" or len(segments) < 2:
        return None
    head, index, *rest = segments
    if not isinstance(head, str) or not isinstance(index, int) or isinstance(index, bool):
        return None
    collection = _COLLECTIONS.get(spec.table, {}).get(head)
    if (
        not isinstance(collection, Collection)
        or collection.self_link_field is not None
        or collection.backlink_class is not None
    ):
        return None
    rest = rest or ["handle"]  # `parent_families[0]` alone: its handle
    if collection.via_chain:
        # `siblings[1]`: the second of them, in handle order.
        return RelatedObject(
            name=f"{head}[{index}]",
            target=collection.target,
            handle_ref=CollectionPick(collection, spec, None, index),
            field=resolve_column_path(collection.target, rest),
        )
    handle_segments: Tuple[Union[str, int], ...] = (*collection.list_path.segments, index)
    if collection.ref_field is not None:
        handle_segments += (collection.ref_field,)
    field = resolve_column_path(collection.target, rest)
    return RelatedObject(
        name=f"{head}[{index}]",
        target=collection.target,
        handle_ref=JsonPath(handle_segments),
        field=field,
    )


#: What a loop variable written on its own (`c` in
#: `any(c == Env.HOME_PERSON for c in children)`) becomes once query_lang.py
#: drops the loop variable from its loop's condition: the entry itself,
#: `_self:c`, keeping the name for error messages. The leading underscore
#: keeps it from ever being a Gramps field.
SELF = "_self"


def self_name(variable: str) -> str:
    """The path segment standing for loop variable `variable` on its own."""
    return f"{SELF}:{variable}"


def _self_handle(spec: ObjectTypeSpec, variable: str) -> str:
    """A loop's entry written on its own: its handle, when the loop runs
    over records (`children`, `backlinks['Person']`); an error otherwise
    (`alternate_names`, `event_ref_list`), whose entries are stored inside
    a record and have no handle."""
    if spec.table and spec.element_base_column is None:
        return "handle"
    fields = ", ".join(sorted(f for f in _schema_properties(spec.cls.get_schema()) if not f.startswith("_")))
    raise QueryError(
        f"{variable} is {_a(_record_name(spec))} stored inside its record, not a record "
        f"with a handle -- use one of its fields, as {variable}.<field> ({fields})"
    )


def resolve_column_path(
    spec: ObjectTypeSpec, segments: Sequence[Union[str, int]], base_column: str = "json_data"
) -> ColumnRef:
    """Resolve a dotted/indexed path against `spec` into a `ColumnRef`.

    Recursively walks relationship roots (`_RELATIONSHIPS`) as far as the
    path goes -- `birth.date.sortval` consumes `"birth"` as a relationship
    (`Person` -> `Event`), then resolves the remaining `("date", "sortval")`
    against `EVENT`, which isn't a relationship there, so it becomes a
    `JsonPath`. `birth.place.title` keeps going: `"place"` is *also* a
    relationship (`Event` -> `Place`), consumed the same way, leaving just
    `("title",)` to resolve against `PLACE` (a real flat column there).

    `select`/`where`/`where_expr` (`object_query.py`, `query_lang.py`) all
    funnel through this one resolver, so a path means the same thing
    everywhere it's written.

    A link to one record with nothing after it -- a relationship
    (`father`, `birth`), a collection entry (`parent_families[0]`),
    `referrer`, or a loop variable over records (`self_name`) -- means that
    record's handle, as if `.handle` followed it. It's the value such a link
    holds, so `father == Env.HOME_PERSON` and `select: ["father"]` work just
    as `place == ...` and `select: ["place"]` do on an Event, where `place`
    happens to be a stored column (AGENTS.md: things that look the same work
    the same).

    `base_column` is almost always left at its default -- the one exception
    is `any(path, condition)`/`len(path, condition)`'s own condition, whose
    fields resolve against a JSON array *element* (`je.value`, an unnamed
    row `json_each`/`jsonb_array_elements` produces), not the current row's
    `json_data` column -- see `resolve_any_path`. Every caller of this
    function passes it explicitly only in that one case; everywhere else it
    defaults to `"json_data"`, unchanged from before this parameter existed.
    """
    if not segments:
        raise QueryError("empty column path")
    head, *rest = segments
    if isinstance(head, str) and head.startswith(f"{SELF}:") and not rest:
        return _self_handle(spec, head[len(SELF) + 1:])
    if head == "referrer" and spec.referrers:
        return _resolve_referrer(spec, rest)
    # Checked before the relationship branch below: a handful of names
    # (`event.place`, `place.enclosed_by`) are *both* a real flat column
    # (the raw handle, stored under that exact name -- see `_spec_for`'s
    # `extra_columns` and each type's own secondary fields) and a
    # relationship name reaching the same handle's target row. With
    # nothing after it, `place` unambiguously means "the handle itself" --
    # there's no other value it could mean -- so the flat-column reading
    # wins outright rather than being rejected in favor of a `place.<field>`
    # error message that ignores a valid answer sitting right there.
    if len(segments) == 1 and isinstance(head, str) and head in spec.columns:
        return head
    relationships = _RELATIONSHIPS.get(spec.table, {})
    if isinstance(head, str) and head in relationships:
        target_spec, handle_ref = relationships[head]
        rest = rest or ["handle"]  # `father` alone: father.handle
        field = resolve_column_path(target_spec, rest, base_column)
        return RelatedObject(name=head, target=target_spec, handle_ref=handle_ref, field=field)
    indexed = _resolve_indexed_collection_hop(spec, segments, base_column)
    if indexed is not None:
        return indexed
    # Not a flat column and not a relationship -- so it's a path into
    # `json_data`, checked against the type's own Gramps JSON Schema
    # before it's built (see `walk_schema`). An unknown path is a mistake,
    # and this is the one place every JsonPath-producing surface
    # (`select`, `where`, `where_expr`) funnels through, so checking here
    # covers all of them at once.
    walk_schema(spec, segments)
    return JsonPath(tuple(segments), base_column)


def _resolve_referrer(spec: ObjectTypeSpec, rest: Sequence[Union[str, int]]) -> Referrer:
    """`referrer.<rest>`, resolved on each type the link entry can be
    stored in (see `Referrer`). An error only when it exists on none."""
    names = " or ".join(referrer.cls.__name__ for referrer in spec.referrers)
    rest = rest or ["handle"]  # `referrer` alone: the holder's handle
    fields: List[Tuple[ObjectTypeSpec, Optional[ColumnRef]]] = []
    first_error: Optional[QueryError] = None
    for referrer in spec.referrers:
        try:
            fields.append((referrer, resolve_column_path(referrer, rest)))
        except QueryError as error:
            fields.append((referrer, None))
            first_error = first_error or error
    if all(field is None for _, field in fields):
        assert first_error is not None
        if len(spec.referrers) == 1:
            raise first_error
        path = ".".join(map(str, rest))
        raise QueryError(f"referrer.{path} isn't a field of a {names}: {first_error}")
    return Referrer(tuple(fields))


_PATH_SEGMENT_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)((?:\[[0-9]+\])*)\Z")
_PATH_INDEX_RE = re.compile(r"\[([0-9]+)\]")


def parse_path_string(text: str) -> Tuple[Union[str, int], ...]:
    """Parse a dotted/bracketed path string into `resolve_column_path`
    segments -- `"primary_name.surname_list[0].surname"` becomes
    `("primary_name", "surname_list", 0, "surname")`.

    The string equivalent of `query_lang.py`'s `_translate_path` (which
    walks a real Python `ast` instead), kept here rather than there because
    `compile_query` itself needs it and `query_lang` imports *this* module,
    not the other way round. The two grammars are deliberately identical,
    so a path means the same thing typed into `select` as typed into
    `where_expr`:

    - segments are separated by `.`, each an identifier
      (`[A-Za-z_][A-Za-z0-9_]*`)
    - a segment may be followed by one or more `[<int>]` subscripts
    - the index must be a non-negative integer literal. Negative indices
      are rejected for parity with `_translate_path` (Python's `ast` makes
      `[-1]` a `UnaryOp`, not the `Constant` it requires) *and* because
      PostgreSQL's `->` reads a negative index as "count from the end"
      while SQLite's JSONPath rejects it outright -- a silently
      dialect-dependent meaning, which is exactly the trap `ColumnIndex`
      already documents guarding against.

    Raises `QueryError` on anything else: this parses raw, untrusted input
    (a client-supplied `select` entry), so a malformed path has to fail
    loudly rather than degrade into a path that quietly matches nothing.
    """
    if not text or not text.strip():
        raise QueryError("empty column path")
    segments: List[Union[str, int]] = []
    for part in text.split("."):
        match = _PATH_SEGMENT_RE.match(part)
        if not match:
            raise QueryError(
                f"invalid path segment {part!r} in {text!r} -- expected a name, "
                f"optionally followed by [<index>]"
            )
        name, subscripts = match.group(1), match.group(2)
        segments.append(name)
        segments.extend(int(index) for index in _PATH_INDEX_RE.findall(subscripts))
    return tuple(segments)


def resolve_ref_string(spec: ObjectTypeSpec, text: str, base_column: str = "json_data") -> "ColumnRef":
    """Resolve a bare string column reference against `spec`.

    One code path for every spelling: `"gramps_id"`, `"primary_name"`, and
    `"birth.place.title"` all go through `parse_path_string` and then
    `resolve_column_path`, so a string means exactly what the same text
    means in `where_expr` -- a flat column, a schema-checked `JsonPath`, or
    a `RelatedObject` crossing a relationship. There is no special case for
    a single segment: `gendr` is rejected because the Gramps schema has no
    such field, not because of any rule about dots.

    `base_column` -- see `resolve_column_path`'s own docstring -- only ever
    passed non-default from `json_column_to_ref`, for a bare-string column
    reference inside an `any(...)`/`len(..., condition)` condition (reaching
    here only via hand-written raw JSON, never this module's own AST
    parser, which always emits `{"json_path": [...]}` there instead -- see
    `_translate_column`'s empty-`spec.columns` fast-path check).
    """
    return resolve_column_path(spec, parse_path_string(text), base_column)


def default_ref_key(ref: "ColumnRef") -> str:
    """The canonical response key for a column reference -- the dotted/
    bracketed string that would resolve back to it.

    `primary_name.surname_list[0]` for a plain `JsonPath`, `birth.date.sortval`
    for a `RelatedObject` chain (recursing through `.field`, prefixing each
    hop's `.name`), the name itself for a flat column. Round-trips with
    `resolve_ref_string` for every reference either can express, which is
    what lets a caller spell a `select` entry either way (a path string or
    a resolved ref) and get the same response key for it.

    A `CollectionCount` has no path to derive a name from, so it has no
    default key -- callers must supply one (see `query_lang.parse_select`,
    which requires an explicit alias for `count(...)`).
    """
    if isinstance(ref, str):
        return ref
    if isinstance(ref, FlatColumnRef):
        return ref.name
    if isinstance(ref, RelatedObject):
        if isinstance(ref.handle_ref, CollectionPick):
            raise QueryError("a picked entry has no path spelling -- supply a key")
        return f"{ref.name}.{default_ref_key(ref.field)}"
    if isinstance(ref, Referrer):
        return f"referrer.{default_ref_key(ref.first()[1])}"
    if isinstance(ref, LinkPick):
        raise QueryError("a picked entry has no path spelling -- supply a key")
    if isinstance(ref, JsonPath):
        parts: List[str] = []
        for segment in ref.segments:
            if isinstance(segment, ColumnIndex):
                raise QueryError(
                    "a ColumnIndex path segment has no response-key spelling"
                )
            if isinstance(segment, int):
                parts.append(f"[{segment}]")
            else:
                parts.append(f".{segment}" if parts else str(segment))
        return "".join(parts)
    raise QueryError(f"no default response key for {ref!r} -- supply one explicitly")


@dataclass(frozen=True)
class FlatColumnRef:
    """A flat column referenced as a comparison's *value* -- the right-hand
    side of a field-vs-field comparison whose column happens to be a plain
    (same-table) flat column rather than a `JsonPath`/`RelatedObject`.

    `Comparison.value` (and `Contains.value`) already support a field
    reference on the value side -- but only ever recognize `JsonPath`/
    `RelatedObject` as one (see `Comparison`'s docstring: "a bare string is
    exactly as likely to be a literal value... as a column name, and
    there's no way to tell which was meant"). A flat column resolves to a
    bare `str`, identical in shape to an ordinary string literal -- so
    without this wrapper, "given_name == surname" would silently compile to
    comparing `given_name` against the *literal text* `"surname"`, not the
    two columns against each other. This wraps a flat column specifically
    for that one role, so `is_field_comparison`-style checks can tell it
    apart from a real literal the same way they already can for `JsonPath`/
    `RelatedObject`. Renders identically to a plain column reference --
    `name` is unwrapped and passed straight through wherever a bare `str`
    column already worked (see `_render_column`, `resolve_column_ref`).
    """

    name: str


# A column reference is either a plain (whitelisted) column name, a path
# into one column's JSON content, a field reached via a relationship (see
# `RelatedObject`/`resolve_column_path`), or (value-position only, see
# `FlatColumnRef`) a flat column marked as a field rather than a literal --
# `field: ColumnRef` on `RelatedObject` makes this recursive, so a chain
# like `birth.place.title` is itself a valid `ColumnRef`.
ColumnRef = Union[
    str, JsonPath, RelatedObject, CollectionCount, FlatColumnRef, Length, JsonArrayCount, JsonArrayPick,
    Arithmetic, Concat, Coalesce, Referrer, LinkPick,
]
SelectRef = ColumnRef


def _require_dialect(dialect: Optional[Dialect], path: JsonPath) -> Dialect:
    if dialect is None:
        raise QueryError(
            f"a dialect is required to compile a JsonPath ({path!r}), but none was given"
        )
    return dialect


def _render_json_path(
    path: JsonPath, dialect: Dialect, value: Any = None
) -> Tuple[str, list]:
    """Render a `JsonPath` into a dialect-specific SQL expression + bound params.

    SQLite: `json_extract(json_data, ?)` with a single bound JSONPath-syntax
    string (`$.primary_name.surname_list[0].surname`). SQLite's `json_extract`
    already returns a properly-typed SQLite value (INTEGER/REAL/TEXT) matching
    the JSON value's own type, so no cast is needed here for correct ordering
    comparisons.

    PostgreSQL: `jsonb_extract_path_text(json_data::jsonb, ?, ?, ...)` with
    one bound parameter per path segment -- `json_data` is stored as `TEXT`
    on both backends (no native `jsonb` column), hence the cast. Confirmed
    live against a real PostgreSQL 16 instance: `jsonb_extract_path_text`
    treats a numeric-looking text segment (e.g. `"0"`) as a JSON array
    index, so integer segments are simply stringified, not cast separately.

    `jsonb_extract_path_text` always returns `TEXT`, though, which is wrong
    for `Lt`/`Gt`/etc. against a numeric or boolean `value` -- PostgreSQL
    compares text lexicographically, not numerically (`'10' < '9'` is true).
    `value` -- the Python value already in hand on the comparison, e.g.
    `Gt(json_path, 5).value` -- picks the cast: `bool` -> `BOOLEAN`, `int`/
    `float` -> `NUMERIC` (via the non-`_text` `jsonb_extract_path` + `CAST`,
    mirroring the pattern in gramps' `SQLiteWithSelect` addon's
    `sql_generator.py`), otherwise `TEXT` as before. This is driven by the
    already-known comparison value rather than a separate static
    type-inference pass.
    """
    if dialect == Dialect.SQLITE:
        jsonpath = "$" + "".join(
            f"[{segment}]" if isinstance(segment, int) else f".{segment}"
            for segment in path.segments
        )
        return f"json_extract({path.base_column}, ?)", [jsonpath]
    if dialect == Dialect.POSTGRESQL:
        placeholders = ", ".join(["?"] * len(path.segments))
        params = [str(segment) for segment in path.segments]
        if isinstance(value, bool):
            extract = f"jsonb_extract_path({_pg_jsonb(path.base_column)}, {placeholders})"
            return f"CAST({extract} AS BOOLEAN)", params
        if isinstance(value, (int, float)):
            extract = f"jsonb_extract_path({_pg_jsonb(path.base_column)}, {placeholders})"
            return f"CAST({extract} AS NUMERIC)", params
        return (
            f"jsonb_extract_path_text({_pg_jsonb(path.base_column)}, {placeholders})",
            params,
        )
    raise QueryError(f"unsupported dialect: {dialect!r}")


def _render_length_of_json_path(path: JsonPath, dialect: Dialect) -> Tuple[str, list]:
    """`len(x)`'s SQL rendering, given the `JsonPath` at the innermost end of
    a (possibly relationship-crossing) `Length` -- how many elements are in
    the JSON array there.

    Missing path and a non-array JSON value both render as `0`, not `NULL`
    or an error -- but the two dialects need different guards to get there.
    SQLite's `json_array_length` already returns `0` outright for a
    non-array JSON value, so only the missing-path case (`NULL`) needs an
    explicit `COALESCE`. PostgreSQL's `jsonb_array_length` instead *errors*
    ("cannot get array length of a non-array") on a non-array value, so the
    `CASE`/`jsonb_typeof` guard here is required, not optional -- and once
    it's there it covers the missing-path case for free too:
    `jsonb_typeof(NULL)` is `NULL`, not `'array'`, so the same `ELSE 0`
    branch fires for both.
    """
    if dialect == Dialect.SQLITE:
        jsonpath = "$" + "".join(
            f"[{segment}]" if isinstance(segment, int) else f".{segment}"
            for segment in path.segments
        )
        return f"COALESCE(json_array_length({path.base_column}, ?), 0)", [jsonpath]
    if dialect == Dialect.POSTGRESQL:
        placeholders = ", ".join(["?"] * len(path.segments))
        params = [str(segment) for segment in path.segments]
        extract = f"jsonb_extract_path({_pg_jsonb(path.base_column)}, {placeholders})"
        return (
            f"CASE WHEN jsonb_typeof({extract}) = 'array' "
            f"THEN jsonb_array_length({extract}) ELSE 0 END",
            params + params,
        )
    raise QueryError(f"unsupported dialect: {dialect!r}")


def _render_length(length: "Length", dialect: Optional[Dialect]) -> Tuple[str, list]:
    """Render a `Length`, dispatching on what its (possibly relationship-
    pushed-down, see `resolve_length_path`) `inner` actually is.

    A bare `Length(JsonPath(...))` (`len(attribute_list)`) renders directly
    against the current row. A `Length` reached by crossing a relationship
    (`len(father.aka_surnames)`) instead shows up as a `RelatedObject` whose
    own innermost `field` is the `Length` -- `_render_related_object`'s field
    dispatch calls back into `_render_length_of_json_path` directly for that
    case, so this function only ever sees the plain-`JsonPath` shape.
    """
    if not isinstance(length.inner, JsonPath):
        raise QueryError(f"len(...) requires a JSON array path, got {length.inner!r}")
    return _render_length_of_json_path(length.inner, _require_dialect(dialect, length.inner))


def _sqlite_handle_ref_path_sql(
    segments: Sequence[Union[str, int, ColumnIndex]], outer_table: str
) -> str:
    """Build the SQL expression for a JSONPath string used as a `handle_ref`,
    substituting any `ColumnIndex` segment with the live value of that
    column via `||` concatenation, e.g.
    `'$.event_ref_list[' || person.birth_ref_index || '].ref'`. A path with
    no `ColumnIndex` segment collapses to a single literal string, same as
    a normal compile-time-static path.
    """
    fragments: list = []
    literal = "$"
    for segment in segments:
        if isinstance(segment, ColumnIndex):
            literal += "["
            fragments.append(f"'{literal}'")
            fragments.append(f"{outer_table}.{segment.column}")
            literal = "]"
        elif isinstance(segment, int):
            literal += f"[{segment}]"
        else:
            literal += f".{segment}"
    fragments.append(f"'{literal}'")
    return " || ".join(fragments)


def _postgresql_handle_ref_path_sql(
    segments: Sequence[Union[str, int, ColumnIndex]], outer_table: str
) -> str:
    """Build the `->`/`->>` chain for a `handle_ref`, substituting any
    `ColumnIndex` segment with the *unquoted* live value of that column --
    PostgreSQL's `->` operator needs an actual integer (not a quoted
    string) to use its array-index overload rather than its object-key
    overload, confirmed live; a plain `int` literal segment gets the same
    treatment for the same reason.
    """
    expr = f"{outer_table}.json_data::jsonb"
    last_index = len(segments) - 1
    for i, segment in enumerate(segments):
        op = "->>" if i == last_index else "->"
        if isinstance(segment, ColumnIndex):
            expr += f" {op} {outer_table}.{segment.column}"
        elif isinstance(segment, int):
            expr += f" {op} {segment}"
        else:
            expr += f" {op} '{segment}'"
    return expr


def _render_handle_ref(
    handle_ref: ColumnRef, outer_table: str, dialect: Dialect, treeid: Optional[int] = None
) -> Tuple[str, Optional[str]]:
    """Render the SQL expression that finds a related row's handle from the
    current row, plus the name of the column to guard with `>= 0` if
    `handle_ref` uses a dynamic `ColumnIndex` segment (`None` for a direct
    foreign key -- a `NULL` handle already fails the equality comparison
    naturally, confirmed live, no guard needed).
    """
    if isinstance(handle_ref, str):
        return f"{outer_table}.{_quote_column(handle_ref, dialect)}", None
    if isinstance(handle_ref, CollectionPick):
        raise QueryError("a picked collection entry renders with its parameters")
    if isinstance(handle_ref, JsonPath):
        index_columns = [
            segment.column
            for segment in handle_ref.segments
            if isinstance(segment, ColumnIndex)
        ]
        if len(index_columns) > 1:
            raise QueryError(
                "a handle reference supports at most one dynamic index segment"
            )
        guard_column = index_columns[0] if index_columns else None
        if dialect == Dialect.SQLITE:
            path_expr = _sqlite_handle_ref_path_sql(handle_ref.segments, outer_table)
            return f"json_extract({outer_table}.json_data, {path_expr})", guard_column
        if dialect == Dialect.POSTGRESQL:
            return (
                _postgresql_handle_ref_path_sql(handle_ref.segments, outer_table),
                guard_column,
            )
        raise QueryError(f"unsupported dialect: {dialect!r}")
    raise QueryError(f"invalid handle reference: {handle_ref!r}")


def _guarded_handle_ref_sql(
    handle_ref: ColumnRef, outer_table: str, dialect: Dialect
) -> str:
    """`_render_handle_ref`'s SQL expression, with the dynamic-index `>= 0`
    guard already applied when needed -- see `_render_related_object`.
    (A `CollectionPick` handle carries parameters, so it goes through
    `_handle_ref_sql_and_params` instead.)
    """
    handle_sql, guard_column = _render_handle_ref(handle_ref, outer_table, dialect)
    if guard_column is not None:
        handle_sql = (
            f"CASE WHEN {outer_table}.{guard_column} >= 0 THEN {handle_sql} ELSE NULL END"
        )
    return handle_sql


def _handle_ref_sql_and_params(
    handle_ref: ColumnRef,
    outer_table: str,
    dialect: Dialect,
    treeid: Optional[int],
    collection_depth: int = 0,
) -> Tuple[str, list]:
    """`_guarded_handle_ref_sql`, plus a `CollectionPick`'s subquery, which
    (unlike every other handle reference) binds parameters.
    `collection_depth`: how many collection loops enclose it (see
    `_render_collection_pick`)."""
    if isinstance(handle_ref, CollectionPick):
        return _render_collection_pick(handle_ref, outer_table, dialect, treeid, collection_depth)
    return _guarded_handle_ref_sql(handle_ref, outer_table, dialect), []


def _render_related_object(
    related: RelatedObject,
    outer_table: str,
    dialect: Optional[Dialect],
    treeid: Optional[int],
    value: Any = None,
    _depth: int = 0,
    collection_depth: int = 0,
) -> Tuple[str, list]:
    """Render a `RelatedObject` as a correlated scalar subquery.

    ```sql
    (SELECT <field extraction> FROM <target.table> AS <target.table>__hop<depth>
     WHERE <target.table>__hop<depth>.handle = <handle_ref, CASE-guarded if dynamic>
       AND <target.table>__hop<depth>.treeid = ?     -- when treeid is given
     LIMIT 1)
    ```

    Not a `JOIN` -- a self-contained SQL scope with its own `FROM`,
    correlated back to `outer_table` by name. Confirmed live this composes
    correctly at any depth: sibling subqueries referencing the same table
    (father vs. mother, both targeting `person`) don't collide with each
    other, and a chain (nested `SELECT`s, for a path like `birth.place.title`)
    correlates correctly across levels -- each `RelatedObject`'s subquery is
    an independent scope regardless of how deep it's nested.

    **Every level is aliased unconditionally** (`_depth` increments by one
    per level of `RelatedObject` chaining), not just when a same-table
    collision is detected -- confirmed *necessary*, not just defensive, for
    a self-referencing relationship (`Place.enclosed_by` -> `Place`, the
    first one registered): without an alias, a nested subquery's own
    `FROM place` shadows any ancestor scope that also happens to be
    `place`, so a bare `place.enclosed_by` reference inside the subquery's
    own `WHERE` resolves to the *subquery's own* row, not the correlated
    ancestor's -- silently making `place.handle = place.enclosed_by` true
    only for a (nonexistent) place that encloses itself, so the whole
    relationship matches nothing, for every row, regardless of real data.
    Confirmed empirically before fixing (`enclosed_by.title == 'Cook
    County'` matched zero rows against a real 3-level place hierarchy where
    it should have matched one) -- the same class of bug as `Collection`
    self-reference (`Person.associations`, see Done above), just one level
    more subtle since `RelatedObject` nests arbitrarily deep rather than
    being a single flat subquery, so a *fixed* alias suffix (which was
    sufficient there) isn't enough here -- two nested self-referencing hops
    (`enclosed_by.enclosed_by`) would still collide with each other under a
    fixed suffix; only a depth-varying one guarantees every level distinct.

    `treeid` scoping applies to *this* subquery's own row, not the outer
    query -- a related row in another tree makes this field come back
    `null`, not exclude the outer row from the results entirely. This
    compiler carries no privacy predicate at all: it only ever runs
    against an unproxied database (see `object_query.py`'s dispatch), so
    there is nothing to guard here that the caller isn't already permitted
    to see, at any depth.

    `value` (a `where`-comparison's right-hand value, `None` for `select`)
    only affects rendering when `field` is a `JsonPath` -- forwarded to
    `_render_json_path` for the same numeric/boolean cast selection
    already used for a plain `JsonPath` column. A `field` that's a plain
    column ignores it (no text-vs-numeric ambiguity for a real column); a
    `field` that's another (chained) `RelatedObject` forwards it one more
    level down to wherever the leaf comparison actually happens.
    """
    if dialect is None:
        raise QueryError(
            f"a dialect is required to compile a relationship path ({related.name!r}), "
            "but none was given"
        )
    target_table = related.target.table
    target_alias = f"{target_table}__hop{_depth}"

    handle_sql, handle_params = _handle_ref_sql_and_params(
        related.handle_ref, outer_table, dialect, treeid, collection_depth
    )

    if isinstance(related.field, RelatedObject):
        field_sql, field_params = _render_related_object(
            related.field, target_alias, dialect, treeid, value, _depth=_depth + 1,
            collection_depth=collection_depth,
        )
    elif isinstance(related.field, JsonPath):
        field = related.field
        if dialect == Dialect.POSTGRESQL and field.base_column == "json_data":
            # The hop's own row, not the main row (see `_pg_jsonb`).
            field = replace(field, base_column=f"{target_alias}.json_data")
        field_sql, field_params = _render_json_path(field, dialect, value)
    elif isinstance(related.field, Length):
        field = related.field
        if (
            dialect == Dialect.POSTGRESQL
            and isinstance(field.inner, JsonPath)
            and field.inner.base_column == "json_data"
        ):
            field = replace(field, inner=replace(field.inner, base_column=f"{target_alias}.json_data"))
        field_sql, field_params = _render_length(field, dialect)
    else:
        _check_column(related.field, related.target.columns)
        field_sql, field_params = _quote_column(related.field, dialect), []

    subquery_where = [f"{target_alias}.handle = ({handle_sql})"]
    where_params: list = []
    if treeid is not None:
        subquery_where.append(f"{target_alias}.treeid = ?")
        where_params.append(treeid)

    subquery = (
        f"(SELECT {field_sql} FROM {target_table} AS {target_alias} "
        f"WHERE {' AND '.join(subquery_where)} LIMIT 1)"
    )
    # Placeholders in text order: the field's (SELECT list), then the
    # handle's and the tree's (WHERE).
    return subquery, field_params + handle_params + where_params


def _check_bindings(sql: str, params: Sequence[Any], what: str) -> None:
    """Every `?` in `sql` must have exactly one value in `params`.

    A structural invariant, checked rather than assumed. SQL text and bound
    values are assembled as two separate lists that are matched up by
    position at execution time, so any drift between them is a real class
    of bug -- and one that only *sometimes* announces itself: a count
    mismatch is caught by the driver, but a same-length mis-ordering can
    execute happily and return plausible, wrong rows.

    This can't catch a mis-ordering (both lists still have the same
    length); it catches the drift that causes most of them, at the moment
    it happens, naming the fragment rather than surfacing as the driver's
    context-free "Incorrect number of bindings supplied" later on. The
    semantic half of this guard is the SQL-vs-evaluator parity matrix in
    `test_proxied_query.py`, which re-derives every result a second way.

    Safe as written because no literal `?` is ever emitted into SQL text:
    every value reaches the query as a bound parameter, and the only
    inlined literals are internally-generated JSONPath fragments (see
    `_sqlite_handle_ref_path_sql`).

    Nor may SQL text hold a literal `%`, on either dialect: the PostgreSQL
    drivers turn each `?` into psycopg2's `%s`, and psycopg2 then reads any
    other `%` as a placeholder too, failing with "list index out of range".
    A `%` a query needs (a substring test's wildcards) is bound instead.
    """
    if "%" in sql:
        raise QueryError(f"internal error: {what} has a literal % in its SQL -- bind it instead: {sql!r}")
    expected = sql.count("?")
    if expected != len(params):
        raise QueryError(
            f"internal error: {what} has {expected} placeholder(s) but "
            f"{len(params)} bound value(s) -- SQL: {sql!r} params: {params!r}"
        )


def _qualify_json_path(path: JsonPath, spec: ObjectTypeSpec) -> JsonPath:
    """`path` rendered against `spec.sql_alias.json_data` instead of a bare
    `json_data` when `spec` is a `Collection`'s joined target row (see
    `ObjectTypeSpec.sql_alias`) -- left bare otherwise, including an
    array-element path (`je.value`), already unambiguous."""
    if spec.sql_alias and path.base_column == "json_data":
        return replace(path, base_column=f"{spec.sql_alias}.json_data")
    return path


def _render_column(
    column: ColumnRef,
    spec: ObjectTypeSpec,
    dialect: Optional[Dialect],
    value: Any = None,
    treeid: Optional[int] = None,
) -> Tuple[str, list]:
    """Render a column reference (plain name, `JsonPath`, or `RelatedObject`).

    Used for both `SELECT` list entries (no right-hand value to bind,
    `value` stays `None`) and `WHERE` comparisons. `value`, when given, is
    the comparison's right-hand Python value -- used only to pick a
    `JsonPath`/`RelatedObject` cast (see `_render_json_path`/
    `_render_related_object`); ignored for plain column names. `treeid` is
    only used by `RelatedObject`, whose correlated subquery needs its own
    tree-scoping independent of the outer query's.
    """
    if isinstance(column, RelatedObject):
        sql, params = _render_related_object(
            column, _sql_table(spec), dialect, treeid, value,
            collection_depth=spec.collection_depth,
        )
    elif isinstance(column, JsonPath):
        column = _qualify_json_path(column, spec)
        sql, params = _render_json_path(column, _require_dialect(dialect, column), value)
    elif isinstance(column, CollectionCount):
        sql, params = _render_collection_count(column, spec, dialect, treeid)
    elif isinstance(column, Length):
        if isinstance(column.inner, JsonPath):
            column = replace(column, inner=_qualify_json_path(column.inner, spec))
        sql, params = _render_length(column, dialect)
    elif isinstance(column, JsonArrayCount):
        sql, params = _render_json_array_count(column, spec, dialect, treeid)
    elif isinstance(column, JsonArrayPick):
        sql, params = _render_json_array_pick(column, spec, dialect, treeid, value)
    elif isinstance(column, Referrer):
        # `spec` is the branch's referrer row (see `_referring_bodies`).
        field = column.field_for(spec.table)
        if field is None:
            sql, params = "NULL", []
        else:
            sql, params = _render_column(field, spec, dialect, value, treeid)
    elif isinstance(column, LinkPick):
        sql, params = _render_link_pick(column, spec, dialect, treeid, value)
    elif isinstance(column, Arithmetic):
        sql, params = _render_arithmetic(column, spec, dialect, treeid)
    elif isinstance(column, Concat):
        sql, params = _render_concat(column, spec, dialect, treeid)
    elif isinstance(column, Coalesce):
        sql, params = _render_coalesce(column, spec, dialect, treeid)
    else:
        if isinstance(column, FlatColumnRef):
            column = column.name
        _check_column(column, spec.columns)
        sql, params = _quote_column(column, dialect), []
        if spec.sql_alias:
            sql = f"{spec.sql_alias}.{sql}"
    # Checked per fragment, not only on the finished query: a column
    # reference is re-rendered in up to four places for a paged sort
    # (select list, both seek branches, ORDER BY), so catching drift here
    # names the reference that caused it.
    _check_bindings(sql, params, f"column reference {order_by_key(column)}")
    return sql, params


# --- WHERE: comparison leaves -----------------------------------------------


#: Operators for which a field-vs-field comparison gets a numeric-cast hint
#: (see `Comparison.compile`) -- ordering only, not equality.
_ORDERING_OPS = frozenset({"<", "<=", ">", ">="})

#: `=`/`!=` render as `IS [NOT] DISTINCT FROM` instead -- NULL-safe
#: equality, so a missing value is treated as a distinct, comparable value
#: rather than "unknown" (SQL's default three-valued-logic behavior for
#: `=`/`!=`, which silently drops any row where either side is NULL from
#: *both* an `eq` and an `ne` count). This matters most for field-vs-field
#: comparisons -- "born and died in different places" should include
#: "died in an unknown place", not silently exclude it -- but applies
#: uniformly to literal comparisons too, for the same reason. Requires
#: SQLite 3.39+ (2022-06-25); standard, unconditionally supported on
#: PostgreSQL.
_NULL_SAFE_OPS = {"=": "IS NOT DISTINCT FROM", "!=": "IS DISTINCT FROM"}


def _like_op(dialect: Optional[Dialect]) -> str:
    """The case-insensitive `LIKE` operator for `dialect`.

    SQLite's plain `LIKE` is already case-insensitive; PostgreSQL's `LIKE`
    is case-*sensitive*, so the same `like(...)`/substring-`in` condition
    would match different rows there without `ILIKE`. One residual gap
    remains: SQLite only folds the 26 ASCII letters, while PostgreSQL's
    `ILIKE` and `evaluator.py`'s `re.IGNORECASE`/`.lower()` fold non-ASCII
    letters too -- `like(surname, 'é%')` matches `"Élise"` on PostgreSQL and
    in the evaluator, but not on SQLite.
    """
    return "ILIKE" if dialect == Dialect.POSTGRESQL else "LIKE"


def _validate_like_pattern(pattern: str) -> None:
    """Reject a `like(...)` pattern ending in a lone, unescaped `\\`.

    `Like` renders `ESCAPE '\\'`, so `\\` escapes the character after it --
    a trailing one escapes nothing. PostgreSQL raises an error for that
    ("LIKE pattern must not end with escape character") while SQLite just
    matches nothing, so it's rejected up front instead of diverging.

    The only place a `like(...)` pattern is checked: called from
    `Like.__init__`, which every route builds before anything runs -- a
    `where_expr` string, a raw `where` JSON body (both via
    `query_lang.where_list_to_ast`), and direct Python API use. Add any
    future pattern rule here, not in the parser.
    """
    trailing = len(pattern) - len(pattern.rstrip("\\"))
    if trailing % 2:
        raise QueryError(
            f"like(...) pattern must not end with an unescaped '\\' "
            f"(use '\\\\' for a literal backslash): {pattern!r}"
        )


def _validate_regex_pattern(pattern: str) -> None:
    """Reject a `regex(...)` pattern Python's `re` can't compile, before it
    reaches a backend that would raise mid-query (SQLite's `regexp` UDF and
    `evaluator.py` both use `re`; PostgreSQL raises its own error).

    Called from `Regex.__init__`, the counterpart to `_validate_like_pattern`.
    PostgreSQL's POSIX regex dialect still rejects some patterns `re`
    accepts (lookbehind, named groups) -- see `Regex`'s docstring.
    """
    try:
        re.compile(pattern)
    except re.error as error:
        raise QueryError(f"invalid regex pattern {pattern!r}: {error}") from error


def _coerce_bool_literal(column: ColumnRef, value: Any, spec: ObjectTypeSpec) -> Any:
    """`value`, with a Python `bool` converted to `int` if `column` is a flat
    (non-JSON) secondary column of `boolean` schema type -- e.g. `private`.

    Those columns are physically `INTEGER` (0/1) on every backend (Gramps'
    own SQLite dbapi backend and every other dbapi addon derive column DDL
    the same way: `boolean` schema type -> `INTEGER`, since SQLite has no
    native boolean type), never a real SQL `BOOLEAN`. SQLite tolerates a
    Python `bool` param against an `INTEGER` column (it coerces `True`/
    `False` to `1`/`0` itself), but PostgreSQL is strictly typed and raises
    `operator does not exist: integer = boolean`. A `JsonPath` reaches into
    `json_data` instead, where a JSON boolean round-trips correctly (see
    `_render_json_path`'s own bool handling) and needs no coercion here. A
    `RelatedObject` is followed to whatever it ends in: `birth.private` is
    the target table's own flat `private` column, so it is coerced against
    that table's spec, at any depth (`birth.place.private`).
    """
    if not isinstance(value, bool):
        return value
    column, spec = unwrap_ref(column, spec)
    name = column.name if isinstance(column, FlatColumnRef) else column
    if isinstance(name, str) and name in spec.bool_columns:
        return int(value)
    return value


#: What a comparison's right-hand `value` can be besides a literal: another
#: field, or a computed value -- compared field-vs-field.
_FIELD_VALUE_TYPES = (
    JsonPath, RelatedObject, FlatColumnRef, Arithmetic, Concat, Coalesce, CollectionCount, JsonArrayCount,
    Length, JsonArrayPick, Referrer, LinkPick,
)

#: Computed values that are always numbers, so the other side of a
#: comparison is read as a number too (PostgreSQL's cast).
_NUMBER_TYPES = (Arithmetic, CollectionCount, JsonArrayCount, Length)


def is_computed_number(value: Any) -> bool:
    """A computed value that is always a number: a count, arithmetic, or
    an `or` between numbers."""
    return isinstance(value, _NUMBER_TYPES) or (isinstance(value, Coalesce) and value.kind == "number")


class Comparison:
    """Base class for single-column comparison leaves (`Eq`, `Lt`, ...).

    `value` is normally a literal, always bound as a `?` parameter. It can
    also be another `JsonPath`/`RelatedObject`/`FlatColumnRef` -- a
    *field-vs-field* comparison, e.g. "families where the mother's death
    date is before the father's" (`Lt(mother_death_sortval,
    father_death_sortval)`). Plain `str` is deliberately never treated as a
    field reference here (only `JsonPath`/`RelatedObject`/`FlatColumnRef`
    are) -- a bare string is exactly as likely to be a literal value
    (`Eq("surname", "Smith")`) as a column name, and there's no way to tell
    which was meant; a same-table flat column being compared as a field
    (not a literal) has to be wrapped in `FlatColumnRef` for exactly this
    reason -- see its docstring. `JsonPath`/`RelatedObject`/`FlatColumnRef`
    carry no such ambiguity; nothing constructs a bare `str` to represent a
    field reference.
    """

    op: str

    def __init__(self, column: ColumnRef, value: Any):
        self.column = column
        self.value = value

    def compile(
        self,
        spec: ObjectTypeSpec,
        dialect: Optional[Dialect] = None,
        treeid: Optional[int] = None,
        collation: Optional[str] = None,
    ) -> Tuple[str, list]:
        is_field_comparison = isinstance(self.value, _FIELD_VALUE_TYPES)
        # A field-vs-field comparison has no literal runtime value to infer
        # a numeric/boolean cast from (unlike field-vs-value) -- pick it
        # structurally instead: an *ordering* comparison between two paths
        # is overwhelmingly a numeric/date comparison in practice (e.g. two
        # `sortval`s), so hint numeric via a dummy int (only its *type* is
        # inspected by `_render_json_path`/`_render_related_object`, never
        # its value). Equality doesn't need this: an exact TEXT match is
        # correct whether the underlying value is numeric or textual, as
        # long as both sides extract the same way -- which they do, so
        # `cast_hint` naturally falls back to `self.value` there (a
        # JsonPath/RelatedObject instance, neither bool nor numeric, so it
        # still renders as TEXT on both sides via the existing type checks).
        # A computed side (`a + b`) is always a number, so the other side
        # is read as one too, for `==` as much as for `<`.
        # On PostgreSQL two text fields (`given_name < surname`) compare as
        # text: cast to numbers, they'd fail. (SQLite needs no cast either way.)
        pg_text_pair = (
            dialect == Dialect.POSTGRESQL
            and is_field_comparison
            and _may_hold_text(self.column, spec)
            and _may_hold_text(self.value, spec)
        )
        numeric = (
            (self.op in _ORDERING_OPS and not pg_text_pair)
            or is_computed_number(self.value)
            or is_computed_number(self.column)
        )
        cast_hint = 0 if is_field_comparison and numeric else self.value
        sql_op = self._sql_op(dialect)
        column_sql, column_params = _render_column(
            self.column, spec, dialect, value=cast_hint, treeid=treeid
        )
        if (
            dialect == Dialect.POSTGRESQL
            and self.op in _ORDERING_OPS
            and not collation
            and (pg_text_pair or (not is_field_comparison and isinstance(self.value, str)))
        ):
            return self._compile_postgresql_text_order(
                spec, column_sql, column_params, dialect, treeid, cast_hint
            )
        # `<`/`<=`/`>`/`>=` against a text column only means what it says
        # about that column's `ORDER BY` position if it's evaluated under
        # the exact same collation `ORDER BY` itself would use -- see
        # `_collate_suffix`'s own docstring for the bug this fixes (a
        # client-computed "rows before this one" rank, used to know which
        # row to highlight, silently landing on a different row than the
        # one actually selected). `=`/`!=` are deliberately left alone: a
        # case-insensitive equality would change *matching* semantics, not
        # just ordering, which nothing here asks for.
        if self.op in _ORDERING_OPS and not is_field_comparison:
            column_sql += _collate_suffix(_is_text_ref(self.column, spec), collation, dialect)
        if is_field_comparison:
            value_sql, value_params = _render_column(
                self.value, spec, dialect, value=cast_hint, treeid=treeid
            )
            if self.op in _ORDERING_OPS:
                column_sql += _collate_suffix(_is_text_ref(self.column, spec), collation, dialect)
                value_sql += _collate_suffix(_is_text_ref(self.value, spec), collation, dialect)
            comparison_sql = f"{column_sql} {sql_op} {value_sql}"
            comparison_params = column_params + value_params
        else:
            comparison_sql = f"{column_sql} {sql_op} ?"
            literal = _coerce_bool_literal(self.column, self.value, spec)
            comparison_params = column_params + [literal]
        return comparison_sql, comparison_params

    def _compile_postgresql_text_order(
        self, spec, column_sql, column_params, dialect, treeid, cast_hint
    ) -> Tuple[str, list]:
        """`<`/`>`/... on text on PostgreSQL, meaning what it means on SQLite
        and in the evaluator: ignoring case where SQLite's `NOCASE` applies
        (`ordering_ignores_case`, the same ASCII-only fold), and in byte
        order (`COLLATE "C"`), not the database's own collation."""
        fold = ordering_ignores_case(self, spec)

        def text(sql: str) -> str:
            return _fold_postgresql(sql) if fold else f'{sql} COLLATE "C"'

        if isinstance(self.value, _FIELD_VALUE_TYPES):
            value_sql, value_params = _render_column(
                self.value, spec, dialect, value=cast_hint, treeid=treeid
            )
            return f"{text(column_sql)} {self.op} {text(value_sql)}", column_params + value_params
        literal = nocase_key(self.value) if fold else self.value
        return f"{text(column_sql)} {self.op} ?", column_params + [literal]

    def _sql_op(self, dialect: Optional[Dialect]) -> str:
        return _NULL_SAFE_OPS.get(self.op, self.op)

    def __eq__(self, other: object) -> bool:
        return (
            type(self) is type(other)
            and self.column == other.column  # type: ignore[attr-defined]
            and self.value == other.value  # type: ignore[attr-defined]
        )

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.column!r}, {self.value!r})"


class Eq(Comparison):
    op = "="


class Ne(Comparison):
    op = "!="


class Lt(Comparison):
    op = "<"


class Lte(Comparison):
    op = "<="


class Gt(Comparison):
    op = ">"


class Gte(Comparison):
    op = ">="


class Like(Comparison):
    """WHERE column LIKE <pattern> ESCAPE '\\' (SQLite) / column ILIKE
    <pattern> ESCAPE '\\' (PostgreSQL) -- case-insensitive on both; see
    `_like_op`.

    `\\` escapes the next character (`'100\\%'` matches a literal `100%`), on
    every backend: PostgreSQL treats `\\` as the escape character by default,
    SQLite only with an explicit `ESCAPE` clause, so it's spelled out on
    both, and `evaluator.py`'s `_like_to_regex` follows the same rule.
    """

    op = "LIKE"

    def __init__(self, column: ColumnRef, value: Any):
        if isinstance(value, str):
            _validate_like_pattern(value)
        super().__init__(column, value)

    def compile(
        self,
        spec: ObjectTypeSpec,
        dialect: Optional[Dialect] = None,
        treeid: Optional[int] = None,
        collation: Optional[str] = None,
    ) -> Tuple[str, list]:
        sql, params = super().compile(spec, dialect, treeid, collation)
        return f"{sql} ESCAPE '\\'", params

    def _sql_op(self, dialect: Optional[Dialect]) -> str:
        return _like_op(dialect)


class Regex(Comparison):
    """WHERE column REGEXP <pattern> (SQLite) / column ~ <pattern> (PostgreSQL)
    -- an unanchored, case-sensitive regex search (`re.search` semantics, not
    `re.fullmatch`), not a plain SQL operator, so it needs a dialect to
    compile at all (like `JsonPath`/`RelatedObject`).

    SQLite has no built-in `REGEXP` operator, but gramps core's
    `dbapi/sqlite.py` `Connection.__init__` already registers one as a UDF
    on every connection it opens (`regexp(expr, value)`, calling Python's
    `re.search(expr, value, re.MULTILINE)`), so `column REGEXP ?` works
    there for free -- no schema/connection change needed by this module.
    PostgreSQL's native `~` operator has the same unanchored, case-sensitive
    substring-search semantics, so no extension is needed there either.

    The two engines don't speak the same regex dialect, though: SQLite's UDF
    is literally Python's `re` (so it agrees exactly with `evaluator.py`'s
    in-memory `_compare`), while PostgreSQL uses POSIX ARE -- no
    lookahead/lookbehind, no `(?P<name>...)` named groups. A pattern meant
    to behave identically on both backends should stick to the intersection
    (character classes, `\\d`/`\\w`/`\\s`, quantifiers, alternation, plain
    groups, anchors).

    SQLite's UDF is also not NULL-safe, unlike every native operator this
    module otherwise relies on: `re.search(None, ...)`/`re.search(..., None)`
    both raise `TypeError` in plain Python, which `sqlite3` surfaces as a
    hard `OperationalError: user-defined function raised exception` instead
    of SQL's usual "NULL propagates to NULL" -- confirmed live against
    gramps core's registered `regexp()` UDF. `compile()` guards both
    operands with a `CASE` on SQLite so a missing haystack or (field-vs-field)
    pattern comes back `NULL`/`UNKNOWN`, same as every other operator here,
    rather than crashing the query outright. PostgreSQL's native `~`
    NULL-propagates correctly on its own, so no guard is needed there.
    """

    op = "REGEXP"

    def __init__(self, column: ColumnRef, value: Any):
        if isinstance(value, str):
            _validate_regex_pattern(value)
        super().__init__(column, value)

    def compile(
        self,
        spec: ObjectTypeSpec,
        dialect: Optional[Dialect] = None,
        treeid: Optional[int] = None,
        collation: Optional[str] = None,
    ) -> Tuple[str, list]:
        # `collation` is accepted, not used -- REGEXP/`~` has no
        # collation-sensitive form on either dialect, but every leaf
        # reachable from `And`/`Or`'s generic `expr.compile(...)` (see
        # there) has to accept the same call shape.
        if dialect == Dialect.SQLITE:
            sql_op = "REGEXP"
        elif dialect == Dialect.POSTGRESQL:
            sql_op = "~"
        else:
            raise QueryError(
                f"a dialect is required to compile a Regex, but got {dialect!r}"
            )
        # Always a TEXT extraction -- same reasoning as Contains, just below:
        # there's no numeric/boolean form of a regex match.
        column_sql, column_params = _render_column(
            self.column, spec, dialect, value="", treeid=treeid
        )
        if isinstance(self.value, (JsonPath, RelatedObject, FlatColumnRef)):
            value_sql, value_params = _render_column(
                self.value, spec, dialect, value="", treeid=treeid
            )
        else:
            value_sql, value_params = "?", [self.value]
        if dialect == Dialect.SQLITE:
            sql = (
                f"(CASE WHEN {column_sql} IS NULL OR {value_sql} IS NULL "
                f"THEN NULL ELSE {column_sql} {sql_op} {value_sql} END)"
            )
            return sql, (column_params + value_params) * 2
        return f"{column_sql} {sql_op} {value_sql}", column_params + value_params


class Contains(Comparison):
    """WHERE column LIKE '%<value>%' ESCAPE '\\' -- a plain substring test
    (`'Jan' in given_name`), as opposed to `Like`'s user-authored SQL pattern
    with real `%`/`_` wildcards. `value` is normally the literal substring
    being searched for -- any `%`, `_`, or `\\` it contains is escaped here
    so it matches literally instead of being reinterpreted as a wildcard.

    `value` can also be a `JsonPath`/`RelatedObject`/`FlatColumnRef` -- a
    *field-vs-field* substring test (`other_field in field`). The substring
    is then only known at query *execution* time, not compile time, so the
    escaping that Python's `.replace(...)` does up front for a literal has
    to happen in SQL instead, via nested `REPLACE(...)` in the same order
    (backslash first, so it doesn't double-escape the `%`/`_` replacements
    that follow it) -- both dialects support `REPLACE`/`||` identically, so
    there's no per-dialect branch needed here, unlike most of this module's
    other field-crossing rendering.

    Rendered as `ILIKE` on PostgreSQL, so the test is case-insensitive on
    both dialects, same as `Like` -- see `_like_op`.
    """

    op = "LIKE"

    def compile(
        self,
        spec: ObjectTypeSpec,
        dialect: Optional[Dialect] = None,
        treeid: Optional[int] = None,
        collation: Optional[str] = None,
    ) -> Tuple[str, list]:
        # `collation` is accepted, not used -- a substring test has no
        # collation-sensitive form; see Regex.compile's own note on why
        # every leaf still has to accept it.
        like_op = self._sql_op(dialect)
        if isinstance(self.value, (JsonPath, RelatedObject, FlatColumnRef)):
            # Any string content works as the cast hint here -- Contains
            # always wants a TEXT extraction (LIKE has no numeric/boolean
            # form), never the numeric/boolean cast `_render_json_path`
            # would otherwise pick for an ordering comparison.
            column_sql, column_params = _render_column(
                self.column, spec, dialect, value="", treeid=treeid
            )
            value_sql, value_params = _render_column(
                self.value, spec, dialect, value="", treeid=treeid
            )
            # Every `%` is bound, never written into the SQL text: the
            # PostgreSQL drivers turn `?` into psycopg2's `%s`, which then
            # reads a literal `%` as a placeholder of its own.
            escaped = (
                f"REPLACE(REPLACE(REPLACE({value_sql}, '\\', '\\\\'), "
                f"?, ?), '_', '\\_')"
            )
            return (
                f"{column_sql} {like_op} ? || {escaped} || ? ESCAPE '\\'",
                column_params + ["%"] + value_params + ["%", "\\%", "%"],
            )
        escaped = (
            self.value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        pattern = f"%{escaped}%"
        column_sql, column_params = _render_column(
            self.column, spec, dialect, value=pattern, treeid=treeid
        )
        return f"{column_sql} {like_op} ? ESCAPE '\\'", column_params + [pattern]

    def _sql_op(self, dialect: Optional[Dialect]) -> str:
        return _like_op(dialect)


class In:
    """WHERE column IN (values...)."""

    def __init__(self, column: ColumnRef, values: Sequence[Any]):
        # An empty list is allowed (query_lang.py only produces one from an
        # empty `Env` list): it matches nothing, as SQL's own `x IN ()`
        # would if that were valid syntax -- compiled as a plain FALSE.
        self.column = column
        self.values = list(values)

    def compile(
        self,
        spec: ObjectTypeSpec,
        dialect: Optional[Dialect] = None,
        treeid: Optional[int] = None,
        collation: Optional[str] = None,
    ) -> Tuple[str, list]:
        # `collation` is accepted, not used -- `IN` is exact-match
        # membership, not an ordering comparison; see Regex.compile's own
        # note on why every leaf still has to accept it.
        if not self.values:
            return "1 = 0", []
        column_sql, column_params = _render_column(
            self.column, spec, dialect, value=self.values[0], treeid=treeid
        )
        placeholders = ", ".join(["?"] * len(self.values))
        literals = [_coerce_bool_literal(self.column, v, spec) for v in self.values]
        return f"{column_sql} IN ({placeholders})", column_params + literals

    def __eq__(self, other: object) -> bool:
        return (
            type(self) is type(other)
            and self.column == other.column  # type: ignore[attr-defined]
            and self.values == other.values  # type: ignore[attr-defined]
        )

    def __repr__(self) -> str:
        return f"In({self.column!r}, {self.values!r})"


# --- WHERE: boolean combinators ---------------------------------------------


class And:
    def __init__(self, *exprs: Any):
        if not exprs:
            raise QueryError("And() requires at least one expression")
        self.exprs = exprs

    def compile(
        self,
        spec: ObjectTypeSpec,
        dialect: Optional[Dialect] = None,
        treeid: Optional[int] = None,
        collation: Optional[str] = None,
    ) -> Tuple[str, list]:
        parts = []
        params: list = []
        for expr in self.exprs:
            sql, p = expr.compile(spec, dialect, treeid, collation)
            parts.append(f"({sql})")
            params.extend(p)
        return " AND ".join(parts), params

    def __repr__(self) -> str:
        return f"And{self.exprs!r}"


class Or:
    def __init__(self, *exprs: Any):
        if not exprs:
            raise QueryError("Or() requires at least one expression")
        self.exprs = exprs

    def compile(
        self,
        spec: ObjectTypeSpec,
        dialect: Optional[Dialect] = None,
        treeid: Optional[int] = None,
        collation: Optional[str] = None,
    ) -> Tuple[str, list]:
        parts = []
        params: list = []
        for expr in self.exprs:
            sql, p = expr.compile(spec, dialect, treeid, collation)
            parts.append(f"({sql})")
            params.extend(p)
        return " OR ".join(parts), params

    def __repr__(self) -> str:
        return f"Or{self.exprs!r}"


class Not:
    def __init__(self, expr: Any):
        self.expr = expr

    def compile(
        self,
        spec: ObjectTypeSpec,
        dialect: Optional[Dialect] = None,
        treeid: Optional[int] = None,
        collation: Optional[str] = None,
    ) -> Tuple[str, list]:
        sql, params = self.expr.compile(spec, dialect, treeid, collation)
        return f"NOT ({sql})", params

    def __repr__(self) -> str:
        return f"Not({self.expr!r})"


# --- EXISTS (one-to-many membership) -----------------------------------------


def _collection_source_sqlite(
    collection: Collection, outer_table: str, alias: str = "je"
) -> Tuple[str, str, list]:
    """`(from_fragment, handle_expr, params)` for iterating `collection` on
    SQLite, via `json_each` as a table-valued function.

    `json_each`'s own `value` column already holds a plain string for a
    flat-handle-list element (`note_list`) -- no extraction needed -- and the
    serialized JSON text of the element for a ref-object one (`child_ref_list`),
    which `json_extract` then reads `ref_field` out of directly, the same way
    it would against a real `json_data` column.
    """
    (key,) = collection.list_path.segments
    source = f"json_each({outer_table}.json_data, ?) AS {alias}"
    if collection.ref_field:
        handle_expr = f"json_extract({alias}.value, '$.{collection.ref_field}')"
    else:
        handle_expr = f"{alias}.value"
    return source, handle_expr, [f"$.{key}"]


def _collection_source_postgresql(
    collection: Collection, outer_table: str, ordered: bool = False, alias: str = "je"
) -> Tuple[str, str, list]:
    """`(from_fragment, handle_expr, params)` for iterating `collection` on
    PostgreSQL.

    A ref-object list uses `jsonb_array_elements` (keeps each element as
    `jsonb`, so `->> ref_field` can pull the handle back out); a flat-handle
    list uses `jsonb_array_elements_text` instead -- `->>` has no meaning
    against a bare jsonb scalar, but `_text` already unwraps each element to
    plain SQL text directly.
    """
    (key,) = collection.list_path.segments
    # `ordered`: number the entries (`je.ord`), for picking the n-th.
    columns = f"{alias}(value, ord)" if ordered else f"{alias}(value)"
    ordinality = " WITH ORDINALITY" if ordered else ""
    if collection.ref_field:
        source = (
            f"jsonb_array_elements({outer_table}.json_data::jsonb -> '{key}')"
            f"{ordinality} AS {columns}"
        )
        handle_expr = f"{alias}.value ->> '{collection.ref_field}'"
    else:
        source = (
            f"jsonb_array_elements_text({outer_table}.json_data::jsonb -> '{key}')"
            f"{ordinality} AS {columns}"
        )
        handle_expr = f"{alias}.value"
    return source, handle_expr, []


def _self_link_source_sqlite(collection: Collection, target_alias: str) -> Tuple[str, str]:
    """`(source, correlation_expr)` for a self-linked collection's *second*
    unnest stage on SQLite -- iterates `target_alias`'s own
    `self_link_field` array (aliased `link`, distinct from the first
    unnest's own `je`, since both can appear in the same `FROM`),
    extracting `self_link_ref_field` from each entry so the caller can
    correlate it back to the outer row (`Person.child_refs`: `target_alias`
    is the joined `Family`, `link` unnests its own `child_ref_list`,
    correlated by `ref` matching the outer `Person`'s own handle).
    """
    return (
        f"json_each({target_alias}.json_data, '$.{collection.self_link_field}') AS link",
        f"json_extract(link.value, '$.{collection.self_link_ref_field}')",
    )


def _self_link_source_postgresql(
    collection: Collection, target_alias: str, ordered: bool = False
) -> Tuple[str, str]:
    """`_self_link_source_sqlite`'s PostgreSQL counterpart. `ordered`
    numbers the entries (`link.ord`), for picking the n-th."""
    columns = "link(value, ord)" if ordered else "link(value)"
    ordinality = " WITH ORDINALITY" if ordered else ""
    return (
        f"jsonb_array_elements({target_alias}.json_data::jsonb -> "
        f"'{collection.self_link_field}'){ordinality} AS {columns}",
        f"link.value ->> '{collection.self_link_ref_field}'",
    )


def _collection_subquery_body(
    collection: Collection,
    outer_spec: ObjectTypeSpec,
    condition: Optional[Any],
    dialect: Dialect,
    treeid: Optional[int],
    collation: Optional[str] = None,
    ordered: bool = False,
) -> Tuple[str, list]:
    """`<target_table> AS <alias>, <source>[, <self-link source>] WHERE
    <handle correlation>[ AND <self-link correlation>][ AND (<condition>)]
    [ AND <alias>.treeid = ?]` -- the subquery body shared by `Exists`
    (`EXISTS (SELECT 1 FROM <body>)`) and `CollectionCount`
    (`(SELECT COUNT(*) FROM <body>)`) alike; only the wrapper differs.

    The bracketed self-link pieces only apply when `collection.
    self_link_field` is set (see `Collection`'s own docstring) -- a second,
    correlated unnest of the *joined* row's own array, aliased `link`, with
    `condition`'s own `JsonPath`s already carrying `base_column=
    "link.value"` from parse time (`query_lang.py`), so `condition.compile()`
    needs no special handling here at all -- the same reason `any()`'s own
    `base_column="je.value"` (`je1.value`, ... when nested) trick needed no
    new rendering code either.

    The target row is *always* aliased, even when `target_table !=
    outer_table` (the common case) -- a self-referencing collection (e.g.
    `Person`'s own `associations`, `Person` -> `PersonRef` -> `Person`)
    would otherwise reintroduce the very same bare table name already bound
    to the outer, correlated row, inside this same `FROM` clause, shadowing
    it: `source`'s `json_each(<outer_table>.json_data, ...)`/
    `jsonb_array_elements(<outer_table>.json_data, ...)` would then resolve
    against the newly-introduced *local* binding instead of the outer row,
    silently breaking correlation -- confirmed empirically: `Person
    "exists(associations, ...)"` matched zero rows for every person, even
    ones with a real matching association, before this alias was added.
    Aliasing unconditionally (not just when the names happen to collide)
    keeps this one code path correct regardless of which collection targets
    its own table, rather than needing a separate self-reference check.

    For the same reason, a collection nested in another one's condition
    gets a depth-suffixed alias (`place__target1` inside `place__target`,
    from `outer_spec.collection_depth`): reusing the parent's alias would
    shadow the parent's row, the very row `source` must unnest -- so
    `any(enclosing_places, any(enclosing_places))` would ask whether a
    place encloses itself.
    """
    from_parts, from_params, where_parts, where_params = _collection_subquery_parts(
        collection, outer_spec, condition, dialect, treeid, collation, ordered
    )
    body = f"{', '.join(from_parts)} WHERE {' AND '.join(where_parts)}"
    return body, from_params + where_params


def _collection_subquery_parts(
    collection: Collection,
    outer_spec: ObjectTypeSpec,
    condition: Optional[Any],
    dialect: Dialect,
    treeid: Optional[int],
    collation: Optional[str] = None,
    ordered: bool = False,
    source_alias: str = "je",
) -> Tuple[List[str], list, List[str], list]:
    """`_collection_subquery_body`'s pieces, unjoined: `(from_parts,
    from_params, where_parts, where_params)` -- so a count over several
    collections in a row (`CollectionCount.via`) can join each level's
    pieces into one subquery."""
    outer_table = _sql_table(outer_spec)
    depth = outer_spec.collection_depth
    target = collection.target
    target_table = target.table
    target_alias = _collection_target_alias(collection, outer_spec)

    if dialect not in (Dialect.SQLITE, Dialect.POSTGRESQL):
        raise QueryError(f"unsupported dialect: {dialect!r}")
    if collection.backlink_class is not None:
        # `backlinks['Person']`: the rows `reference` says point here.
        references = (
            f"SELECT reference.obj_handle FROM reference WHERE reference.ref_handle = "
            f"{outer_table}.handle AND reference.obj_class = ?"
        )
        params = [collection.backlink_class]
        if treeid is not None:
            references += " AND reference.treeid = ?"
            params.append(treeid)
        where_parts = [f"{target_alias}.handle IN ({references})"]
        from_parts = [f"{target_table} AS {target_alias}"]
        from_params: list = []
    elif collection.via_chain:
        # `siblings`: the rows the chain reaches, by handle (so each once),
        # less the current row.
        chain_from: List[str] = []
        chain_from_params: list = []
        chain_where: List[str] = []
        chain_where_params: list = []
        level_spec = outer_spec
        for index, link in enumerate(collection.via_chain):
            parts = _collection_subquery_parts(
                link, level_spec, None, dialect, treeid, source_alias=f"je_s{index}"
            )
            chain_from += parts[0]
            chain_from_params += parts[1]
            chain_where += parts[2]
            chain_where_params += parts[3]
            level_spec = replace(
                link.target,
                sql_alias=_collection_target_alias(link, level_spec),
                collection_depth=level_spec.collection_depth + 1,
            )
        reached = (
            f"SELECT {_sql_table(level_spec)}.handle FROM {', '.join(chain_from)} "
            f"WHERE {' AND '.join(chain_where)}"
        )
        where_parts = [
            f"{target_alias}.handle IN ({reached})",
            f"{target_alias}.handle != {outer_table}.handle",
        ]
        params = chain_from_params + chain_where_params
        from_parts = [f"{target_table} AS {target_alias}"]
        from_params = []
    else:
        if dialect == Dialect.SQLITE:
            source, handle_expr, source_params = _collection_source_sqlite(
                collection, outer_table, source_alias
            )
        else:
            source, handle_expr, source_params = _collection_source_postgresql(
                collection, outer_table, ordered, source_alias
            )
        where_parts = [f"{target_alias}.handle = {handle_expr}"]
        from_params = list(source_params)
        params = []
        from_parts = [f"{target_table} AS {target_alias}", source]
    if collection.self_link_field:
        if dialect == Dialect.SQLITE:
            link_source, link_correlation = _self_link_source_sqlite(collection, target_alias)
        elif dialect == Dialect.POSTGRESQL:
            link_source, link_correlation = _self_link_source_postgresql(collection, target_alias)
        else:
            raise QueryError(f"unsupported dialect: {dialect!r}")
        from_parts.append(link_source)
        where_parts.append(f"{link_correlation} = {outer_table}.handle")
    if condition is not None:
        # Compiled against the alias, not `target.table`: anything in the
        # condition that names its row (a nested collection's unnest, a
        # relationship hop's handle) must reach `target_alias`, the only
        # name that row has in this FROM clause.
        cond_sql, cond_params = condition.compile(
            replace(target, sql_alias=target_alias, collection_depth=depth + 1),
            dialect,
            treeid,
            collation,
        )
        where_parts.append(f"({cond_sql})")
        params.extend(cond_params)
    if treeid is not None:
        where_parts.append(f"{target_alias}.treeid = ?")
        params.append(treeid)
    return from_parts, from_params, where_parts, params


def _backlinks_subquery_body(
    outer_table: str,
    condition: Optional["BacklinkClassFilter"],
    treeid: Optional[int],
) -> Tuple[str, list]:
    """`reference WHERE reference.ref_handle = <outer_table>.handle
    [ AND reference.obj_class {=,!=,IN} (?[, ?...])][ AND reference.treeid
    = ?]` -- the `EXISTS`/`COUNT` body for `Backlinks`, parallel to
    `_collection_subquery_body` but against a real relational table
    instead of a JSON array unnested out of the current row -- identical
    on both backends (`reference`'s columns are plain SQL columns, not
    JSON), so (unlike every `Collection`) this needs no per-dialect source
    function and no `dialect` argument at all. No table alias either:
    `reference` never collides with `outer_table` (always one of the ten
    primary tables, never literally "reference" itself), so there's
    nothing to disambiguate.
    """
    where_parts = [f"reference.ref_handle = {outer_table}.handle"]
    params: list = []
    if condition is not None:
        if condition.op == "in":
            placeholders = ", ".join("?" for _ in condition.value)
            where_parts.append(f"reference.obj_class IN ({placeholders})")
            params.extend(condition.value)
        else:
            sql_op = "=" if condition.op == "eq" else "!="
            where_parts.append(f"reference.obj_class {sql_op} ?")
            params.append(condition.value)
    if treeid is not None:
        # Only meaningful under the `SharedPostgreSQL` addon, whose
        # `reference` table (unlike the single-tree `dbapi` backend's) is
        # itself tenant-scoped by a `treeid` column -- confirmed against
        # that addon's own `shareddbapi.py` (`CREATE TABLE reference`, and
        # its own `find_backlink_handles` filtering `... AND treeid = ?`).
        where_parts.append("reference.treeid = ?")
        params.append(treeid)
    body = f"reference WHERE {' AND '.join(where_parts)}"
    return body, params


def _referring_bodies(
    collection: Collection,
    outer_spec: ObjectTypeSpec,
    condition: Optional[Any],
    dialect: Dialect,
    treeid: Optional[int],
    collation: Optional[str] = None,
    ordered: bool = False,
) -> List[Tuple[str, list, ObjectTypeSpec]]:
    """One `(body, params, row_spec)` per referrer type of a reverse
    self-linked collection (`Event.event_refs`, see `Collection.referrers`):

    `person AS person__target, <unnest of its event_ref_list> AS link
    WHERE person__target.handle IN (SELECT reference.obj_handle FROM
    reference WHERE reference.ref_handle = event.handle AND
    reference.obj_class = 'Person') AND link.ref = event.handle [AND
    (<condition>)] [AND person__target.treeid = ?]`

    `reference` finds the records pointing here (indexed, unlike a scan of
    every person's list); `IN` keeps a record listed twice there from
    being counted twice. `condition` is compiled against `row_spec`, the
    referrer row's alias, so a `Referrer` in it renders that type's path.
    The caller combines the bodies (`EXISTS ... OR EXISTS ...`, a
    `UNION ALL`)."""
    outer_table = _sql_table(outer_spec)
    depth = outer_spec.collection_depth
    bodies = []
    for referrer in collection.referrers:
        alias = f"{referrer.table}__target{depth or ''}"
        if dialect == Dialect.SQLITE:
            link_source, link_ref = _self_link_source_sqlite(collection, alias)
        elif dialect == Dialect.POSTGRESQL:
            link_source, link_ref = _self_link_source_postgresql(collection, alias, ordered)
        else:
            raise QueryError(f"unsupported dialect: {dialect!r}")
        references = (
            f"SELECT reference.obj_handle FROM reference WHERE reference.ref_handle = "
            f"{outer_table}.handle AND reference.obj_class = ?"
        )
        params: list = [referrer.cls.__name__]
        if treeid is not None:
            references += " AND reference.treeid = ?"
            params.append(treeid)
        where_parts = [f"{alias}.handle IN ({references})", f"{link_ref} = {outer_table}.handle"]
        row_spec = replace(referrer, sql_alias=alias, collection_depth=depth + 1)
        if condition is not None:
            cond_sql, cond_params = condition.compile(row_spec, dialect, treeid, collation)
            where_parts.append(f"({cond_sql})")
            params.extend(cond_params)
        if treeid is not None:
            where_parts.append(f"{alias}.treeid = ?")
            params.append(treeid)
        body = f"{referrer.table} AS {alias}, {link_source} WHERE {' AND '.join(where_parts)}"
        bodies.append((body, params, row_spec))
    return bodies


def _render_referring_count(
    count: "CollectionCount", outer_spec: ObjectTypeSpec, dialect: Dialect, treeid: Optional[int]
) -> Tuple[str, list]:
    """`len(event_refs[, ...])`: the entries of every referrer type, counted
    together (`COUNT` over a `UNION ALL`, so `distinct` sees them all)."""
    parts, params = [], []
    for body, body_params, row_spec in _referring_bodies(
        count.collection, outer_spec, count.condition, dialect, treeid
    ):
        if count.projection is None:
            value_sql, value_params = "1", []
        else:
            value_sql, value_params = _render_column(count.projection, row_spec, dialect, None, treeid)
            if dialect == Dialect.POSTGRESQL:
                value_sql = f"CAST({value_sql} AS TEXT)"
            value_sql = f"NULLIF({value_sql}, '')"
        parts.append(f"SELECT {value_sql} AS v FROM {body}")
        params += value_params + body_params
    keyword = "DISTINCT " if count.distinct else ""
    counted = "*" if count.projection is None else f"{keyword}goql_entries.v"
    return f"(SELECT COUNT({counted}) FROM ({' UNION ALL '.join(parts)}) AS goql_entries)", params


def _render_link_pick(
    pick: "LinkPick",
    outer_spec: ObjectTypeSpec,
    dialect: Optional[Dialect],
    treeid: Optional[int],
    value: Any = None,
) -> Tuple[str, list]:
    """`(SELECT v FROM (<one branch per referrer type> UNION ALL ...) ORDER
    BY <type>, <referrer handle>, <position> LIMIT 1 OFFSET <index>)` --
    `LinkPick`'s rendering. Handles sort byte-wise on both dialects (and
    in Python), whatever the database's collation."""
    if dialect is None:
        raise QueryError("a dialect is required to compile an entry of a list, but none was given")
    _check_pick_index(pick.index)
    collate = "BINARY" if dialect == Dialect.SQLITE else '"C"'
    parts, params = [], []
    for rank, (body, body_params, row_spec) in enumerate(
        _referring_bodies(pick.collection, outer_spec, pick.condition, dialect, treeid, ordered=True)
    ):
        if pick.field is None:
            field_sql, field_params = "link.value", []
        else:
            field_sql, field_params = _render_column(pick.field, row_spec, dialect, value, treeid)
        parts.append(
            f"SELECT {field_sql} AS v, {rank} AS goql_rank, {row_spec.sql_alias}.handle AS goql_handle, "
            f"{_entry_order('link', dialect)} AS goql_position FROM {body}"
        )
        params += field_params + body_params
    return (
        f"(SELECT goql_entries.v FROM ({' UNION ALL '.join(parts)}) AS goql_entries "
        f"ORDER BY goql_entries.goql_rank, goql_entries.goql_handle COLLATE {collate}, "
        f"goql_entries.goql_position LIMIT 1 OFFSET {pick.index})",
        params,
    )


def _collection_target_alias(collection: Collection, outer_spec: ObjectTypeSpec) -> str:
    """The alias `_collection_subquery_body` gives `collection`'s target
    row (see its docstring for the depth suffix)."""
    depth = outer_spec.collection_depth
    return f"{collection.target.table}__target{depth or ''}"


def _count_expression(
    projection: Optional["ColumnRef"],
    distinct: bool,
    row_spec: ObjectTypeSpec,
    dialect: Dialect,
    treeid: Optional[int],
) -> Tuple[str, list]:
    """What a count subquery selects: `COUNT(*)`, or for a projected count
    (`len([f.father for f in ...])`) `COUNT([DISTINCT ]NULLIF(<field>,
    ''))`. `COUNT(x)` skips NULLs on its own, and `NULLIF` makes an empty
    string count as missing too -- "the fathers of these families" leaves
    out the families with no father, whether that's stored as null or "".
    PostgreSQL compares as text so a number or True/False field can't make
    `NULLIF(..., '')` fail; `row_spec` is the spec the projection resolves
    against, already carrying the subquery row's alias."""
    if projection is None:
        return "COUNT(*)", []
    sql, params = _render_column(projection, row_spec, dialect, None, treeid)
    if dialect == Dialect.POSTGRESQL:
        sql = f"CAST({sql} AS TEXT)"
    keyword = "DISTINCT " if distinct else ""
    return f"COUNT({keyword}NULLIF({sql}, ''))", params


def _counts_stored_handles(collection: Any, condition: Any) -> bool:
    """Whether a loop's `condition` is only an `in` on the entry itself,
    over a list stored on the row -- what `_stored_handle_body` can read
    without the target table."""
    return (
        isinstance(collection, Collection)
        and collection.backlink_class is None
        and not collection.via_chain
        and not collection.self_link_field
        and not collection.referrers
        and isinstance(condition, In)
        and condition.column == "handle"
        and bool(condition.values)
    )


def _stored_handle_body(
    collection: "Collection", condition: "In", outer_spec: ObjectTypeSpec, dialect: Dialect
) -> Tuple[str, list]:
    """`<list> WHERE <entry's stored handle> IN (...)`: the subquery body of
    a loop testing only whether each entry is one of some records that exist
    (`any(c in ancestors(...) for c in children)`), read from the stored
    list alone, with no join to the target table. The answer is the same as
    the join's: an entry naming a missing record can't match such a list
    either way -- see `stored_handle_ref`."""
    outer_table = _sql_table(outer_spec)
    if dialect == Dialect.SQLITE:
        source, handle_expr, params = _collection_source_sqlite(collection, outer_table)
    elif dialect == Dialect.POSTGRESQL:
        source, handle_expr, params = _collection_source_postgresql(collection, outer_table)
    else:
        raise QueryError(f"unsupported dialect: {dialect!r}")
    placeholders = ", ".join(["?"] * len(condition.values))
    return f"{source} WHERE {handle_expr} IN ({placeholders})", list(params) + list(condition.values)


def _render_collection_count(
    count: "CollectionCount",
    outer_spec: ObjectTypeSpec,
    dialect: Optional[Dialect],
    treeid: Optional[int],
) -> Tuple[str, list]:
    """`(SELECT COUNT(*) FROM <body>)` -- `CollectionCount`'s rendering,
    dispatched from `_render_column` the same way `RelatedObject`/`JsonPath`
    dispatch to their own renderers. A projected count selects
    `_count_expression` instead of `COUNT(*)`, its field read from the same
    aliased row the condition is.
    """
    if isinstance(count.collection, Backlinks):
        if count.projection is not None:
            raise QueryError("can't count a field of backlinks")
        body, params = _backlinks_subquery_body(_sql_table(outer_spec), count.condition, treeid)
        return f"(SELECT COUNT(*) FROM {body})", params
    if dialect is None:
        raise QueryError(
            f"a dialect is required to compile count({count.collection.name!r}, ...), "
            "but none was given"
        )
    if count.collection.referrers:
        return _render_referring_count(count, outer_spec, dialect, treeid)
    if count.via:
        return _render_chained_count(count, outer_spec, dialect, treeid)
    if (
        count.stored_handles
        and count.projection is None
        and _counts_stored_handles(count.collection, count.condition)
    ):
        body, params = _stored_handle_body(count.collection, count.condition, outer_spec, dialect)
        return f"(SELECT COUNT(*) FROM {body})", params
    row_spec = replace(
        count.collection.target,
        sql_alias=_collection_target_alias(count.collection, outer_spec),
        collection_depth=outer_spec.collection_depth + 1,
    )
    select, select_params = _count_expression(
        count.projection, count.distinct, row_spec, dialect, treeid
    )
    body, params = _collection_subquery_body(
        count.collection, outer_spec, count.condition, dialect, treeid
    )
    return f"(SELECT {select} FROM {body})", select_params + params


def _render_chained_count(
    count: "CollectionCount",
    outer_spec: ObjectTypeSpec,
    dialect: Dialect,
    treeid: Optional[int],
) -> Tuple[str, list]:
    """A count over several collections in a row (`count.via`, then
    `count.collection`): one subquery joining every level, each level's
    rows read from the previous level's aliased row."""
    from_parts: List[str] = []
    from_params: list = []
    where_parts: List[str] = []
    where_params: list = []
    level_spec = outer_spec
    levels = (*count.via, (count.collection, count.condition))
    for index, (collection, condition) in enumerate(levels):
        # Every level's unnest is in the same FROM, so each needs its own name.
        parts = _collection_subquery_parts(
            collection, level_spec, condition, dialect, treeid, source_alias=f"je_c{index}"
        )
        from_parts += parts[0]
        from_params += parts[1]
        where_parts += parts[2]
        where_params += parts[3]
        level_spec = replace(
            collection.target,
            sql_alias=_collection_target_alias(collection, level_spec),
            collection_depth=level_spec.collection_depth + 1,
        )
    select, select_params = _count_expression(
        count.projection, count.distinct, level_spec, dialect, treeid
    )
    sql = f"(SELECT {select} FROM {', '.join(from_parts)} WHERE {' AND '.join(where_parts)})"
    return sql, select_params + from_params + where_params


def _resolve_array_location(
    array: "ColumnRef",
    outer_table: str,
    dialect: Dialect,
    treeid: Optional[int],
    element_column: Optional[str] = None,
    _depth: int = 0,
) -> Tuple[List[str], List[str], list, str, Tuple[Union[str, int], ...]]:
    """Peel `array`'s (possibly relationship-crossing) `RelatedObject` chain
    into flat `FROM`-clause join entries + `WHERE`-clause handle
    correlations, the shape `_collection_subquery_body` already builds for
    one hop, generalized to N -- bottoms out at the terminal `JsonPath`,
    whose segments name the array field on whichever row (the outer row, or
    the innermost joined target) it actually lives on.

    Returns `(from_parts, where_parts, params, json_data_ref, segments)`.
    `from_parts`/`where_parts`/`params` are all empty for a same-row array
    (`attribute_list`) -- no join needed at all, just unnest the outer row's
    own `json_data` directly. Each `RelatedObject` hop
    (`father.attribute_list`) instead adds one `<table> AS <alias>` join
    entry and one `<alias>.handle = (...)` correlation (plus, if `treeid`
    is given, one `<alias>.treeid = ?`) -- mirroring
    `_collection_subquery_body`'s own single-hop join exactly, just
    correlated to `outer_table` instead of unnesting a `Collection`'s
    `list_path`.

    `element_column` is the enclosing `any()`'s own element alias
    (`je.value`) when this `any()` sits in its condition -- an array on
    that element is unnested from it directly, unqualified (it's already
    unambiguous, and there's no table to qualify it with); any other base
    column is a real column of `outer_table`'s row and is qualified.
    """
    if isinstance(array, JsonPath):
        if element_column is not None and array.base_column == element_column:
            return [], [], [], array.base_column, array.segments
        return [], [], [], f"{outer_table}.{array.base_column}", array.segments
    if isinstance(array, RelatedObject):
        target_table = array.target.table
        target_alias = f"{target_table}__any{_depth}"
        handle_sql, handle_params = _handle_ref_sql_and_params(
            array.handle_ref, outer_table, dialect, treeid
        )
        from_parts = [f"{target_table} AS {target_alias}"]
        where_parts = [f"{target_alias}.handle = ({handle_sql})"]
        params: list = list(handle_params)
        if treeid is not None:
            where_parts.append(f"{target_alias}.treeid = ?")
            params.append(treeid)
        inner_from, inner_where, inner_params, json_data_ref, segments = _resolve_array_location(
            array.field, target_alias, dialect, treeid, _depth=_depth + 1
        )
        return (
            from_parts + inner_from,
            where_parts + inner_where,
            params + inner_params,
            json_data_ref,
            segments,
        )
    raise QueryError(f"any(...)/len(...) requires a JSON array path, got {array!r}")


def _json_array_source_sqlite(
    json_data_ref: str, segments: Tuple[Union[str, int], ...], alias: str
) -> Tuple[str, list]:
    """`(source, params)` for unnesting a JSON array on SQLite -- reuses
    `_render_json_path`'s own JSONPath-string construction verbatim
    (`json_each` takes the identical path syntax `json_extract` does), just
    passed to `json_each` instead so each element is its own row.
    """
    jsonpath = "$" + "".join(
        f"[{segment}]" if isinstance(segment, int) else f".{segment}" for segment in segments
    )
    return f"json_each({json_data_ref}, ?) AS {alias}", [jsonpath]


def _json_array_source_postgresql(
    json_data_ref: str, segments: Tuple[Union[str, int], ...], alias: str, ordered: bool = False
) -> str:
    """The `->` chain for unnesting a JSON array on PostgreSQL --
    `jsonb_array_elements` needs the full chain built out (reusing
    `_postgresql_handle_ref_path_sql`'s inlining pattern, not
    `_collection_source_postgresql`'s single-key shortcut), since `array`
    can be arbitrarily nested (`primary_name.surname_list`), unlike a
    `Collection.list_path` (always a single top-level key). Segments are
    inlined, not bound as `?` parameters, the same deliberate exception
    `_postgresql_handle_ref_path_sql` already makes and for the same
    reason: PostgreSQL's `->` needs a real typed int/text literal to pick
    the right operator overload (array-index vs. object-key), which a bound
    parameter can't reliably guarantee -- safe here because every segment
    is schema-validated (via `walk_schema`, see `resolve_any_path`), never
    raw, unchecked user text.
    """
    expr = f"{json_data_ref}::jsonb"
    for segment in segments:
        if isinstance(segment, int):
            expr += f" -> {segment}"
        else:
            expr += f" -> '{segment}'"
    if ordered:
        return f"jsonb_array_elements({expr}) WITH ORDINALITY AS {alias}(value, ord)"
    return f"jsonb_array_elements({expr}) AS {alias}(value)"


def _json_array_subquery_body(
    array: "ColumnRef",
    condition: Optional[Any],
    element_spec: ObjectTypeSpec,
    outer_spec: ObjectTypeSpec,
    dialect: Dialect,
    treeid: Optional[int],
    collation: Optional[str] = None,
    ordered: bool = False,
) -> Tuple[str, list]:
    """`<join entries>, <unnest source> [WHERE <join correlation>[ AND
    (<condition>)]]` -- the subquery body shared by `JsonArrayExists`
    (`EXISTS (SELECT 1 FROM <body>)`) and `JsonArrayCount`
    (`(SELECT COUNT(*) FROM <body>)`), mirroring how `_collection_subquery_
    body` is shared by `Exists`/`CollectionCount` -- just over an
    intra-record JSON array instead of a cross-table `Collection`, so a
    same-row array needs no join at all (no target table to alias), only a
    relationship-crossing one does.

    `condition`'s own `JsonPath`s already carry `base_column` set to
    `element_spec`'s unnest alias (`je.value`, or `je<n>.value` at nesting
    depth `n` -- see `resolve_any_path`/`_next_element_depth`), which is
    also the alias the unnest below is declared under, so it compiles via the
    ordinary `Comparison`/`And`/`Or`/`Not.compile()` every other condition
    uses, with no special-casing here -- `element_spec` is passed through
    only because `.compile()` requires *some* `ObjectTypeSpec`; it's
    otherwise inert for a condition built entirely of `JsonPath`s (see
    `JsonArrayExists`'s own docstring).
    """
    from_parts, where_parts, join_params, json_data_ref, segments = _resolve_array_location(
        array, _sql_table(outer_spec), dialect, treeid, outer_spec.element_base_column
    )
    alias = _element_alias(element_spec.element_depth)
    if dialect == Dialect.SQLITE:
        source, source_params = _json_array_source_sqlite(json_data_ref, segments, alias)
    elif dialect == Dialect.POSTGRESQL:
        source, source_params = (
            _json_array_source_postgresql(json_data_ref, segments, alias, ordered),
            [],
        )
    else:
        raise QueryError(f"unsupported dialect: {dialect!r}")
    # Placeholders in text order: the unnest source sits in FROM, before
    # the joins' WHERE correlations.
    params = list(source_params) + list(join_params)
    where_parts = list(where_parts)
    if condition is not None:
        cond_sql, cond_params = condition.compile(element_spec, dialect, treeid, collation)
        where_parts.append(f"({cond_sql})")
        params.extend(cond_params)
    from_clause = ", ".join(from_parts + [source])
    body = f"{from_clause} WHERE {' AND '.join(where_parts)}" if where_parts else from_clause
    return body, params


def _render_json_array_count(
    count: "JsonArrayCount",
    outer_spec: ObjectTypeSpec,
    dialect: Optional[Dialect],
    treeid: Optional[int],
) -> Tuple[str, list]:
    """`(SELECT COUNT(*) FROM <body>)` -- `JsonArrayCount`'s rendering,
    dispatched from `_render_column` the same way `CollectionCount` is.
    """
    if dialect is None:
        raise QueryError(
            "a dialect is required to compile len(..., condition) over a JSON "
            "array, but none was given"
        )
    select, select_params = _count_expression(
        count.projection, count.distinct, count.element_spec, dialect, treeid
    )
    body, params = _json_array_subquery_body(
        count.array, count.condition, count.element_spec, outer_spec, dialect, treeid
    )
    return f"(SELECT {select} FROM {body})", select_params + params


def _is_date_object(spec: ObjectTypeSpec, segments: Sequence[Union[str, int]]) -> bool:
    try:
        schema = walk_schema(spec, segments) if segments else {}
    except QueryError:
        return False
    enum = schema.get("properties", {}).get("_class", {}).get("enum") or []
    return "Date" in enum


def undated_guard(ref: Any, spec: ObjectTypeSpec) -> Optional["ColumnRef"]:
    """For a number read from inside a Gramps `Date` -- its `sortval`, or an
    item of its `dateval` (`birth.date.dateval[2]`, the year) -- the same
    date's `sortval`, reached the same way; `None` for anything else.

    Arithmetic treats such a number as missing when that `sortval` is 0:
    Gramps stores a date that has no value (an event entered without one,
    or a text-only date) as `sortval` 0 with zeros in `dateval`, so without
    this an undated birth reads as year 0 and a lifespan comes out near
    2,000 years. Comparisons are left alone (`birth.date.sortval == 0` still
    finds undated births)."""
    if isinstance(ref, RelatedObject):
        inner = undated_guard(ref.field, ref.target)
        return None if inner is None else replace(ref, field=inner)
    if isinstance(ref, Referrer):
        guards = tuple(
            (target, None if field is None else undated_guard(field, target))
            for target, field in ref.fields
        )
        if all(guard is None for _, guard in guards):
            return None
        return Referrer(guards)
    if isinstance(ref, LinkPick):
        if ref.field is None:
            return None
        inner = undated_guard(ref.field, ref.element_spec)
        return None if inner is None else replace(ref, field=inner)
    if isinstance(ref, JsonArrayPick):
        if ref.field is None:
            return None
        inner = undated_guard(ref.field, ref.element_spec)
        return None if inner is None else replace(ref, field=inner)
    if not isinstance(ref, JsonPath):
        return None
    segments = ref.segments
    if segments and segments[-1] == "sortval":
        prefix = segments[:-1]
    elif len(segments) >= 2 and segments[-2] == "dateval" and isinstance(segments[-1], int):
        prefix = segments[:-2]
    else:
        return None
    if any(isinstance(segment, ColumnIndex) for segment in prefix):
        return None
    if not _is_date_object(spec, prefix):
        return None
    return JsonPath((*prefix, "sortval"), ref.base_column)


def _render_arithmetic(
    arithmetic: Arithmetic,
    spec: ObjectTypeSpec,
    dialect: Optional[Dialect],
    treeid: Optional[int],
) -> Tuple[str, list]:
    """`Arithmetic` as SQL. Each side renders as a number (PostgreSQL casts
    a JSON value to NUMERIC, as for a numeric comparison); a literal side
    is bound. A zero divisor becomes NULL (`NULLIF`), since PostgreSQL would
    otherwise fail the whole query. A number from an undated date is NULL
    too (`undated_guard`). `//` floors the quotient: SQLite has no
    guaranteed `floor()`, so it truncates and steps down for a negative
    non-whole quotient, computing that quotient once in a FROM subquery."""
    if dialect is None:
        raise QueryError("a dialect is required to compile arithmetic, but none was given")

    def side(operand: Any) -> Tuple[str, list]:
        if isinstance(operand, (int, float)) and not isinstance(operand, bool):
            return "?", [operand]
        sql, params = _render_column(operand, spec, dialect, value=0, treeid=treeid)
        guard = undated_guard(operand, spec)
        if guard is None:
            return sql, params
        if guard == operand:
            # The date's own sortval: 0 means no date.
            return f"NULLIF({sql}, 0)", params
        guard_sql, guard_params = _render_column(guard, spec, dialect, value=0, treeid=treeid)
        return f"(CASE WHEN {guard_sql} = 0 THEN NULL ELSE {sql} END)", guard_params + params

    left_sql, left_params = side(arithmetic.left)
    right_sql, right_params = side(arithmetic.right)
    params = left_params + right_params
    op = arithmetic.op
    if dialect == Dialect.SQLITE:
        if op == "/":
            return f"({left_sql} * 1.0 / NULLIF({right_sql}, 0))", params
        if op == "//":
            return (
                "(SELECT CAST(goql_div.x AS INTEGER) - (goql_div.x < CAST(goql_div.x AS INTEGER)) "
                f"FROM (SELECT {left_sql} * 1.0 / NULLIF({right_sql}, 0) AS x) AS goql_div)",
                params,
            )
        return f"({left_sql} {op} {right_sql})", params
    if dialect == Dialect.POSTGRESQL:
        if op == "/":
            sql = f"CAST({left_sql} AS DOUBLE PRECISION) / NULLIF({right_sql}, 0)"
        elif op == "//":
            sql = f"FLOOR(CAST({left_sql} AS NUMERIC) / NULLIF({right_sql}, 0))"
        else:
            sql = f"{left_sql} {op} {right_sql}"
        cast = "BIGINT" if arithmetic.integral else "DOUBLE PRECISION"
        return f"CAST(({sql}) AS {cast})", params
    raise QueryError(f"unsupported dialect: {dialect!r}")


def _render_concat(
    concat: Concat,
    spec: ObjectTypeSpec,
    dialect: Optional[Dialect],
    treeid: Optional[int],
) -> Tuple[str, list]:
    """`Concat` as SQL: the parts joined with `||`, which gives NULL when
    any part is NULL, as the evaluator does. A field renders as text (the
    `''` hint); a literal is bound, cast to TEXT on PostgreSQL, which can't
    infer a type for a bare parameter on either side of `||`."""
    if dialect is None:
        raise QueryError("a dialect is required to compile joined text, but none was given")
    pieces: List[str] = []
    params: list = []
    for part in concat.parts:
        if isinstance(part, str):
            pieces.append("CAST(? AS TEXT)" if dialect == Dialect.POSTGRESQL else "?")
            params.append(part)
        else:
            sql, part_params = _render_column(part, spec, dialect, value="", treeid=treeid)
            pieces.append(sql)
            params.extend(part_params)
    return "(" + " || ".join(pieces) + ")", params


def _render_coalesce(
    coalesce: Coalesce,
    spec: ObjectTypeSpec,
    dialect: Optional[Dialect],
    treeid: Optional[int],
) -> Tuple[str, list]:
    """`Coalesce` as SQL: `COALESCE(NULLIF(a, ''), NULLIF(b, ''), c)` --
    every part but the last becomes NULL when empty, so the first non-empty
    one wins and the last is taken as it is, as Python's `or` does. Text
    renders as text (a literal cast to TEXT on PostgreSQL, as in
    `_render_concat`); numbers as numbers, cast back on PostgreSQL to a
    whole or a floating-point number as `_render_arithmetic` does."""
    if dialect is None:
        raise QueryError("a dialect is required to compile 'or', but none was given")
    text = coalesce.kind == "text"
    empty = COALESCE_EMPTY[coalesce.kind]
    pieces: List[str] = []
    params: list = []
    for position, part in enumerate(coalesce.parts):
        if isinstance(part, (str, int, float)) and not isinstance(part, bool):
            sql = "CAST(? AS TEXT)" if text and dialect == Dialect.POSTGRESQL else "?"
            part_params = [part]
        else:
            sql, part_params = _render_column(part, spec, dialect, value="" if text else 0, treeid=treeid)
        params.extend(part_params)
        if position < len(coalesce.parts) - 1:
            sql = f"NULLIF({sql}, ?)"
            params.append(empty)
        pieces.append(sql)
    sql = "COALESCE(" + ", ".join(pieces) + ")"
    if dialect == Dialect.POSTGRESQL and not text:
        sql = f"CAST({sql} AS {'BIGINT' if coalesce.integral else 'DOUBLE PRECISION'})"
    return sql, params


def _entry_order(alias: str, dialect: Dialect) -> str:
    """An unnested array entry's position: SQLite's `json_each` gives it as
    `key`, PostgreSQL's `WITH ORDINALITY` as `ord` (see the `ordered`
    sources)."""
    return f"{alias}.key" if dialect == Dialect.SQLITE else f"{alias}.ord"


def _check_pick_index(index: int) -> None:
    # Inlined into OFFSET, so it must be a real non-negative int.
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise QueryError(f"invalid list index: {index!r}")


def _render_collection_pick(
    pick: CollectionPick,
    outer_table: str,
    dialect: Dialect,
    treeid: Optional[int],
    collection_depth: int = 0,
) -> Tuple[str, list]:
    """`(SELECT <target>.handle FROM <collection body> ORDER BY <entry
    position> LIMIT 1 OFFSET <index>)` -- `CollectionPick`'s handle, the
    same body `CollectionCount` counts over, correlated to `outer_table`
    (the owner's own name, or a hop's alias when the pick is reached
    through one)."""
    _check_pick_index(pick.index)
    # At the enclosing loops' depth, so the picked row's alias can't hide
    # theirs (`[q for q in p.enclosing_places][0]` in a loop over
    # `enclosing_places`).
    owner = replace(pick.owner, sql_alias=outer_table, collection_depth=collection_depth)
    body, params = _collection_subquery_body(
        pick.collection, owner, pick.condition, dialect, treeid, ordered=True
    )
    depth = owner.collection_depth
    target_alias = f"{pick.collection.target.table}__target{depth or ''}"
    if pick.collection.backlink_class is not None or pick.collection.via_chain:
        # By handle, byte by byte, whatever the database's collation.
        collate = "BINARY" if dialect == Dialect.SQLITE else '"C"'
        order = f"{target_alias}.handle COLLATE {collate}"
    else:
        order = _entry_order("je", dialect)
    return (
        f"(SELECT {target_alias}.handle FROM {body} "
        f"ORDER BY {order} LIMIT 1 OFFSET {pick.index})",
        params,
    )


def _render_json_array_pick(
    pick: JsonArrayPick,
    outer_spec: ObjectTypeSpec,
    dialect: Optional[Dialect],
    treeid: Optional[int],
    value: Any = None,
) -> Tuple[str, list]:
    """`(SELECT <field of the entry> FROM <array body> ORDER BY <entry
    position> LIMIT 1 OFFSET <index>)` -- `JsonArrayPick`'s rendering, over
    the same body `JsonArrayCount` counts."""
    if dialect is None:
        raise QueryError(
            "a dialect is required to compile a list comprehension's entry, "
            "but none was given"
        )
    _check_pick_index(pick.index)
    body, params = _json_array_subquery_body(
        pick.array, pick.condition, pick.element_spec, outer_spec, dialect, treeid, ordered=True
    )
    alias = _element_alias(pick.element_spec.element_depth)
    if pick.field is None:
        field_sql, field_params = f"{alias}.value", []
    else:
        # `value` picks PostgreSQL's cast, as for any path (see
        # `_render_json_path`): numeric against a number.
        field_sql, field_params = _render_json_path(pick.field, dialect, value)
    order = _entry_order(alias, dialect)
    return (
        f"(SELECT {field_sql} FROM {body} ORDER BY {order} LIMIT 1 OFFSET {pick.index})",
        field_params + params,
    )


class Exists:
    """`EXISTS (SELECT 1 FROM <target> JOIN <list> ... WHERE ...)` -- a
    one-to-many membership test over a `Collection` (see there), optionally
    narrowed by a `condition` compiled against the collection's target type.
    Also covers `Backlinks` (see there), whose `EXISTS` body is rendered by
    `_backlinks_subquery_body` instead -- a real table join rather than a
    JSON-array unnest, since a backlink lives in Gramps' own `reference`
    table, not in this row's own `json_data`.

    Not a correlated *scalar* subquery like `RelatedObject` -- `handle_ref`
    there names a single related row; here there can be any number, so the
    subquery iterates the JSON array (`json_each`/`jsonb_array_elements`)
    joined against the target table by handle, and asks only whether at
    least one such row -- matching `condition`, if given -- exists.

    `condition=None` means "at least one related row at all," regardless of
    its fields (`exists(children)`).

    SQL's `EXISTS`/`NOT EXISTS` are never `UNKNOWN` the way an ordinary
    comparison against a missing value is -- a row that doesn't satisfy the
    inner `WHERE` just isn't returned by the subquery, it doesn't propagate a
    `NULL` outward. `evaluator.py` mirrors this: `Exists` always resolves to
    a definite `True`/`False`, never `None`, so `not exists(...)` needs no
    three-valued-logic special case at all.
    """

    def __init__(
        self,
        collection: Union[Collection, Backlinks],
        condition: Optional[Any] = None,
        stored_handles: bool = False,
    ):
        self.collection = collection
        self.condition = condition
        #: `condition` is an `In` on the entry's own `handle`, against
        #: handles of records that exist (`any(c in ancestors(...) for c in
        #: children)`): compared as the list stores them, without reading
        #: the target table -- see `stored_handle_ref` for when that's safe.
        self.stored_handles = stored_handles

    def compile(
        self,
        spec: ObjectTypeSpec,
        dialect: Optional[Dialect] = None,
        treeid: Optional[int] = None,
        collation: Optional[str] = None,
    ) -> Tuple[str, list]:
        if isinstance(self.collection, Backlinks):
            # `self.condition` here is a `BacklinkClassFilter`, not a WHERE
            # AST node -- no `.compile()` call, so no collation to forward.
            body, params = _backlinks_subquery_body(_sql_table(spec), self.condition, treeid)
            return f"EXISTS (SELECT 1 FROM {body})", params
        if dialect is None:
            raise QueryError(
                f"a dialect is required to compile exists({self.collection.name!r}, ...), "
                "but none was given"
            )
        if self.collection.referrers:
            parts, params = [], []
            for body, body_params, _row_spec in _referring_bodies(
                self.collection, spec, self.condition, dialect, treeid, collation
            ):
                parts.append(f"SELECT 1 FROM {body}")
                params += body_params
            return f"EXISTS ({' UNION ALL '.join(parts)})", params
        if self.stored_handles and _counts_stored_handles(self.collection, self.condition):
            body, params = _stored_handle_body(self.collection, self.condition, spec, dialect)
            return f"EXISTS (SELECT 1 FROM {body})", params
        body, params = _collection_subquery_body(
            self.collection, spec, self.condition, dialect, treeid, collation
        )
        return f"EXISTS (SELECT 1 FROM {body})", params

    def __repr__(self) -> str:
        return f"Exists({self.collection.name!r}, {self.condition!r})"


# --- ORDER BY ----------------------------------------------------------------


@dataclass(frozen=True)
class OrderBy:
    """One sort column and its direction.

    `column` is any `ColumnRef`: a flat column name, a path string
    (`"birth.date.sortval"`, resolved by `compile_query`/`run_query` the
    same way a `select` entry is), or an already-resolved
    `JsonPath`/`RelatedObject`/`CollectionCount`. Sorting on a non-flat
    column costs what selecting one costs -- a JSON extraction or a
    correlated subquery per row, with no index behind it -- so it is
    materially slower than sorting on a real SQL column, not merely
    different.
    """

    column: Any = "handle"
    direction: str = "asc"

    def __post_init__(self) -> None:
        if self.direction not in ("asc", "desc"):
            raise QueryError(f"invalid sort direction: {self.direction!r}")


def order_by_key(column: "ColumnRef") -> str:
    """A readable name for a sort column, for error messages and for
    `after_columns`' own reporting -- `default_ref_key` where one exists,
    `repr` otherwise (a `CollectionCount` has no path spelling).
    """
    try:
        return default_ref_key(column)
    except QueryError:
        return repr(column)


def resolve_order_by(
    spec: ObjectTypeSpec, order_by: Sequence[OrderBy]
) -> Tuple[OrderBy, ...]:
    """`order_by` with every string column resolved to a `ColumnRef`, the
    same way `compile_query` resolves a `select` entry -- so
    `OrderBy("birth.date.sortval")` means what it says, and a typo is
    caught here rather than sorting every row by NULL.

    Applied by both `compile_query` and `run_query`, so the two paths sort
    on the same resolved references.
    """
    return tuple(
        OrderBy(
            resolve_ref_string(spec, ob.column) if isinstance(ob.column, str) else ob.column,
            ob.direction,
        )
        for ob in order_by
    )


def effective_order_by(order_by: Sequence[OrderBy]) -> Tuple[OrderBy, ...]:
    """`order_by` with a trailing `handle` tiebreaker appended if not present.

    Guarantees a stable, fully-determined order for both `ORDER BY` emission
    and keyset pagination, even when the caller specifies no sort at all.
    Public (not underscore-prefixed) since `proxied_query.py`'s Python-side
    sort/seek needs the exact same effective order the SQL path compiles,
    not just the column names `after_columns()` exposes.
    """
    if any(ob.column == "handle" for ob in order_by):
        return tuple(order_by)
    return tuple(order_by) + (OrderBy("handle", "asc"),)


def after_columns(order_by: Sequence[OrderBy]) -> Tuple[Any, ...]:
    """Column references, in order, that a resolved `after` cursor tuple
    must supply.

    Wiring code turns a client-supplied `after=<handle>` into a `Query.after`
    tuple by looking up these columns for that row (one extra lookup) before
    compiling -- this module does no database access itself.

    Entries are `ColumnRef`s, not necessarily plain names: a sort on
    `birth.date.sortval` needs that path's value for the cursor row, which
    can't be read by interpolating a column name into SQL. Pass them
    straight to `compile_query` as a `select` against the cursor row's
    handle -- `compile_after_lookup` does exactly that.
    """
    return tuple(ob.column for ob in effective_order_by(order_by))


def compile_after_lookup(
    spec: ObjectTypeSpec,
    order_by: Sequence[OrderBy],
    handle: str,
    *,
    dialect: Optional[Dialect] = None,
    treeid: Optional[int] = None,
) -> Tuple[str, list]:
    """Compile the one-row lookup that turns a client-supplied
    `after=<handle>` cursor into the value tuple `Query.after` wants.

    Returns `(sql, params)` selecting `after_columns(order_by)` for that
    handle -- the row's own sort values, in sort order. Exists because a
    non-flat sort column can't be read by interpolating its name into a
    `SELECT`: `birth.date.sortval` is a correlated subquery with bound
    params, so resolving the cursor has to go through the same compiler the
    query itself does.
    """
    resolved = resolve_order_by(spec, order_by)
    return compile_query(
        spec,
        Query(select=list(after_columns(resolved)), where=Eq("handle", handle), limit=1),
        dialect=dialect,
        treeid=treeid,
    )


def check_columns(columns: Iterable[str], spec: ObjectTypeSpec) -> None:
    """Raise `QueryError` if any of `columns` is not in `spec.columns`.

    Exposed for wiring code that needs to validate columns before they can
    safely appear in a raw SQL fragment built outside `compile_query` --
    e.g. resolving an `after` cursor's row values, which necessarily happens
    before compilation.
    """
    for column in columns:
        _check_column(column, spec.columns)


# --- Top level ---------------------------------------------------------------


@dataclass(frozen=True)
class Query:
    """A structured query: what to return, which rows, in what order.

    `select` entries are `SelectRef`s -- a plain flat column name, an
    already-resolved `JsonPath`/`RelatedObject`/`CollectionCount`, or a
    dotted/bracketed *path string* (`"birth.place.title"`,
    `"primary_name.surname_list[0].surname"`), resolved by `compile_query`
    through the same `resolve_column_path` a `where_expr` path goes
    through. A single-segment string stays a strict flat-column reference
    -- see `resolve_ref_string`. Omitting `select` returns every flat
    column, sorted.

    `default_ref_key` gives each entry its canonical response key, and
    `query_lang.parse_select` parses a list of entry strings (with optional
    `as <key>` aliases) into `(ref, key)` pairs.
    """

    select: Optional[Sequence[SelectRef]] = None
    where: Optional[Any] = None
    order_by: Sequence[OrderBy] = ()
    limit: int = 50
    after: Optional[Sequence[Any]] = None

    def __post_init__(self) -> None:
        if self.limit is not None and self.limit <= 0:
            raise QueryError(f"limit must be positive: {self.limit!r}")


#: Cast hints for `_render_json_path`, keyed by the JSON type the schema
#: says a path lands on. `_render_json_path` picks PostgreSQL's cast from a
#: comparison's right-hand *value* (`Gt(path, 5)` -> `NUMERIC`), which works
#: because a comparison always has one in hand. An `ORDER BY` has no such
#: value, so the schema supplies a stand-in of the right Python type -- the
#: value itself is never bound, only its type is read. Without this,
#: PostgreSQL sorts `jsonb_extract_path_text`'s TEXT result
#: lexicographically, putting 10 before 9.
_CAST_HINT_BY_TYPE = {"boolean": False, "integer": 0, "number": 0.0}


def _cast_hint(value_type: Any) -> Any:
    """A representative value of `value_type`, for `_render_json_path`'s
    cast selection. `None` (no cast hint) for text and for anything the
    schema doesn't pin down -- including a nullable field, whose type is a
    list: `["integer", "null"]` is not reliably numeric, and guessing wrong
    is worse than sorting it as text.
    """
    if isinstance(value_type, str):
        return _CAST_HINT_BY_TYPE.get(value_type)
    return None


def _is_text_ref(ref: "ColumnRef", spec: ObjectTypeSpec) -> bool:
    """Is `ref` a text value, and so eligible for a locale `COLLATE` clause?

    Applying `COLLATE` to a non-text value is a SQL error on PostgreSQL, so
    this has to be right rather than permissive. A flat column is checked
    against `spec.text_columns` as before; a `JsonPath`/`RelatedObject` is
    checked against the schema type it lands on -- which is exactly what
    used to be unavailable, and why `JsonPath` sort columns were previously
    out of scope for collation.

    A `RelatedObject` is text when the field it ends in is
    (`father.surname`), and a field that may be empty is text when it's
    text whenever it's there (`["string", "null"]`).
    """
    if isinstance(ref, (RelatedObject, Referrer, LinkPick)):
        inner, inner_spec = unwrap_ref(ref, spec)
        if inner is not ref:
            return _is_text_ref(inner, inner_spec)
    value_type = ref_value_type(spec, ref)
    if isinstance(value_type, list):
        present = [kind for kind in value_type if kind != "null"]
        return bool(present) and all(kind == "string" for kind in present)
    if value_type is not None:
        return value_type == "string"
    if isinstance(ref, FlatColumnRef):
        ref = ref.name
    return isinstance(ref, str) and ref in spec.text_columns


_UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_LOWER = "abcdefghijklmnopqrstuvwxyz"
_ASCII_FOLD = str.maketrans(_UPPER, _LOWER)


def nocase_key(value: Any) -> Any:
    """`value` with its ASCII letters lower-cased, if it's a string: the
    folding SQLite's built-in `NOCASE` collation does."""
    return value.translate(_ASCII_FOLD) if isinstance(value, str) else value


def ordering_ignores_case(expr: Any, spec: ObjectTypeSpec) -> bool:
    """Does `<`/`<=`/`>`/`>=` in `expr` compare text ignoring case? It does
    wherever SQLite's SQL adds `COLLATE NOCASE` (`_collate_suffix`): when
    the field on either side is text (`_is_text_ref`). PostgreSQL
    (`Comparison._compile_postgresql_text_order`) and the evaluator ask
    this too, so all three agree. `==`/`!=`/`in` compare exactly."""
    if not isinstance(expr, Comparison) or expr.op not in _ORDERING_OPS:
        return False
    if _is_text_ref(expr.column, spec):
        return True
    return isinstance(expr.value, _FIELD_VALUE_TYPES) and _is_text_ref(expr.value, spec)


def _may_hold_text(ref: Any, spec: ObjectTypeSpec) -> bool:
    """Can `ref` hold a string, by its schema or column type?"""
    if isinstance(ref, (RelatedObject, Referrer, LinkPick)):
        inner, inner_spec = unwrap_ref(ref, spec)
        if inner is not ref:
            return _may_hold_text(inner, inner_spec)
    value_type = ref_value_type(spec, ref)
    if isinstance(value_type, list):
        return "string" in value_type
    if value_type is not None:
        return value_type == "string"
    return _is_text_ref(ref, spec)


def _collate_suffix(
    is_text: bool, collation: Optional[str], dialect: Optional[Dialect]
) -> str:
    """` COLLATE "<name>"` for a text column reference, or `""` for a
    non-text one -- shared by every SQL fragment that has to agree on a
    text column's collation with `ORDER BY` (`_column_expr`, below, and
    `Comparison.compile`'s ordering operators): a `WHERE` test like
    `surname < ?` only means what it says about a row's *position* in an
    `ORDER BY surname` result if it's evaluated under that exact same
    collation. Before this was shared, `Comparison.compile` used no
    `COLLATE` clause at all (plain `<`/`>`/... have no ordering-sensitive
    treatment the way `ORDER BY`/keyset rendering do), so a client asking
    "how many rows sort before this one" (gramps-connect's
    `ViewStore.globalRankOfItem`, computing which row index to highlight)
    got an answer computed under binary/codepoint order while the actual
    `ORDER BY` used `NOCASE`/a locale collation -- silently landing the
    answer on a different row than the one actually selected whenever the
    two orderings disagreed for the rows in between (any surname with a
    lowercase-folding-sensitive prefix, e.g. "de Vos" vs "Clark" under
    NOCASE vs binary order). See `_column_expr`'s own docstring for why the
    `NOCASE` fallback exists at all.
    """
    if not is_text:
        return ""
    effective_collation = collation or ("NOCASE" if dialect in (None, Dialect.SQLITE) else None)
    return f' COLLATE "{effective_collation}"' if effective_collation else ""


def _column_expr(
    column: "ColumnRef",
    spec: ObjectTypeSpec,
    collation: Optional[str],
    dialect: Optional[Dialect] = None,
    treeid: Optional[int] = None,
) -> Tuple[str, list]:
    """A sort/seek column reference: SQL expression + bound params, with a
    locale `COLLATE` clause when the value is text (`_is_text_ref`).

    Any `ColumnRef` works here, not just a flat column name -- a `JsonPath`
    or `RelatedObject` renders through the same `_render_column` a `SELECT`
    or `WHERE` reference does, so `ORDER BY birth.date.sortval` emits the
    identical expression selecting it would. The one thing sorting needs
    that comparing doesn't is a cast hint, since there's no right-hand
    value to infer one from -- see `_cast_hint`.

    `dialect` is forwarded to `_quote_column` -- an `ORDER BY`/keyset
    reference to a column in `_POSTGRESQL_PHYSICAL_COLUMN_OVERRIDES` (e.g.
    `Media.desc`) needs the same physical-name mapping a `SELECT`/`WHERE`
    reference does.

    When `collation` isn't given, text columns on SQLite (`dialect` is
    `Dialect.SQLITE` or omitted -- SQLite is the default target) fall back
    to `COLLATE NOCASE` rather than no `COLLATE` clause at all. Plain
    binary/codepoint comparison sorts every lowercase letter after every
    uppercase one, so a surname stored with an uncapitalized prefix
    ("de Vos", "von Hebel") sorts after every "Z..." surname instead of
    interleaving with them the way Gramps Desktop's locale-aware collator
    does -- see ROADMAP.md's "Default NOCASE collation" note. `NOCASE` is
    ASCII-only case folding, not full locale parity (it won't fold
    accented letters), but it's built into SQLite and needs no connection
    setup, unlike a real locale collation (`resources/object_query.py`'s
    `_resolve_collation`), so it's a safe default with no caller wiring
    required. PostgreSQL has no built-in `NOCASE` collation, so this
    fallback is SQLite-only; an explicit `collation` is still required
    there for the same fix.
    """
    sql, params = _render_column(
        column, spec, dialect, value=_cast_hint(ref_value_type(spec, column)), treeid=treeid
    )
    if _folds_on_postgresql(column, spec, collation, dialect):
        return _fold_postgresql(sql), params
    return sql + _collate_suffix(_is_text_ref(column, spec), collation, dialect), params


def _folds_on_postgresql(
    column: "ColumnRef", spec: ObjectTypeSpec, collation: Optional[str], dialect: Optional[Dialect]
) -> bool:
    """Does sorting (or seeking past) `column` on PostgreSQL spell out
    SQLite's `NOCASE` (`_fold_postgresql`)? For text, unless a `collation`
    was asked for. Not for `handle`, the tiebreak every query sorts by:
    handles hold no capital letters, so folding wouldn't change their
    order, only stop PostgreSQL using the primary key's index."""
    if dialect != Dialect.POSTGRESQL or collation or column in ("handle", FlatColumnRef("handle")):
        return False
    return _is_text_ref(column, spec)


def _fold_postgresql(sql: str) -> str:
    """SQLite's `NOCASE` on PostgreSQL: the ASCII letters lower-cased, then
    compared in byte order."""
    return f"translate({sql}, '{_UPPER}', '{_LOWER}') COLLATE \"C\""


def _keyset_tie_sql(
    column_expr: str, column_params: Sequence[Any], value: Any
) -> Tuple[str, list]:
    """NULL-safe "ties with the cursor" fragment for an earlier-in-order
    `order_by` column. A bound `NULL` parameter makes plain `col = ?`
    `UNKNOWN` (never `TRUE`), so a cursor value of `None` needs `col IS NULL`
    instead, to correctly express "this row's earlier columns match the
    cursor row's" when the cursor row itself had a `NULL` there.

    `column_params` are `column_expr`'s own bound values (a sort column may
    be a JSON path or a correlated subquery, not a bare name). They're
    emitted here, once per occurrence of `column_expr` in the fragment
    returned -- the count of those occurrences is this function's business,
    not the caller's. See `_keyset_leg_sql` for why that matters.
    """
    if value is None:
        return f"{column_expr} IS NULL", list(column_params)
    return f"{column_expr} = ?", list(column_params) + [value]


def _keyset_leg_sql(
    column_expr: str, column_params: Sequence[Any], direction: str, value: Any
) -> Optional[Tuple[str, list]]:
    """NULL-safe "ranks strictly after the cursor" fragment for the one
    `order_by` column a seek's OR-term actually advances past, matching
    `ORDER BY`'s total order (`NULL` is the smallest value in both
    directions -- SQLite's default, pinned explicitly on PostgreSQL by
    `_order_direction_sql`; see also `_null_safe_cmp` in `proxied_query.py`,
    which mirrors this same order for the evaluator path).

    A plain `col > ?`/`col < ?` against a real SQL `NULL` is always
    `UNKNOWN`, which gets this wrong in two different ways a naive
    translation misses:

    - `asc`, cursor value `None` -- nothing is "greater than NULL" in plain
      SQL, but under `NULL`-is-smallest ordering *every* non-`NULL` value
      ranks after it. Needs `col IS NOT NULL`, not `col > ?` against a bound
      `NULL` (which would just be `UNKNOWN` for every row).
    - `desc`, *any* cursor value -- `NULL` sorts last in `desc`, so a `NULL`
      row always ranks after a non-`NULL` cursor -- but plain `col < ?` is
      `UNKNOWN`, not `TRUE`, when `col` is `NULL`, silently dropping those
      rows from every later page regardless of what the cursor itself was.
      Needs `(col IS NULL OR col < ?)`.

    Returns `None` when the condition can never hold at all (`desc`, cursor
    value `None` -- nothing ranks after the minimum value already), so the
    caller can drop this leg from the `OR` entirely instead of emitting a
    fragment that's always false.

    `column_params` are `column_expr`'s own bound values, emitted once per
    occurrence of `column_expr` below. The `desc` branch is why this has to
    live here rather than in the caller: it is the one fragment that names
    the column *twice* (`col IS NULL OR col < ?`), so a caller adding those
    params once -- the obvious thing to do, and what this originally did --
    leaves the SQL a placeholder short. That drift is caught by
    `_check_bindings`; the same mistake between two *same-length* fragments
    would not be, which is why the count is derived here from the fragment
    itself instead of assumed anywhere.
    """
    if direction == "asc":
        if value is None:
            return f"{column_expr} IS NOT NULL", list(column_params)
        return f"{column_expr} > ?", list(column_params) + [value]
    if value is None:
        return None
    return (
        f"({column_expr} IS NULL OR {column_expr} < ?)",
        list(column_params) + list(column_params) + [value],
    )


def _compile_keyset(
    effective_order_by: Sequence[OrderBy],
    after: Sequence[Any],
    spec: ObjectTypeSpec,
    collation: Optional[str],
    dialect: Optional[Dialect] = None,
    treeid: Optional[int] = None,
) -> Tuple[str, list]:
    """Seek-method WHERE fragment for keyset pagination.

    Expands to an OR-of-ANDs (`(c1 > v1) OR (c1 = v1 AND c2 > v2) OR ...`)
    rather than a row-constructor comparison, so mixed asc/desc multi-column
    sorts stay correct on both SQLite and PostgreSQL. Comparisons use the
    same `COLLATE` clause as the matching `ORDER BY` column -- otherwise a
    row could satisfy a binary-comparison seek predicate while sorting
    differently under collation, corrupting page boundaries.

    NULL-safe throughout (`_keyset_tie_sql`/`_keyset_leg_sql`) -- verified
    empirically against real SQLite before fixing (not just reasoned about):
    the original plain-comparison version silently returned zero further
    rows when seeking past a cursor whose own sort value was `NULL`, and
    separately, silently dropped `NULL` rows from every later page of a
    `desc`-sorted column regardless of the cursor, since `NULL`'s own
    three-valued comparison semantics (`UNKNOWN`, not `TRUE`/`FALSE`) don't
    match `ORDER BY`'s "`NULL` is smallest" total order on their own.
    """
    if len(after) != len(effective_order_by):
        raise QueryError(
            f"after cursor has {len(after)} values, expected "
            f"{len(effective_order_by)} "
            f"({', '.join(order_by_key(ob.column) for ob in effective_order_by)})"
        )
    # A cursor taken on the evaluator path holds `True`/`False` for a flat
    # bool column, which PostgreSQL won't compare to its INTEGER column.
    after = [_coerce_bool_literal(ob.column, v, spec) for ob, v in zip(effective_order_by, after)]
    # A text cursor value is folded where the column is (`_column_expr`).
    after = [
        nocase_key(v) if _folds_on_postgresql(ob.column, spec, collation, dialect) else v
        for ob, v in zip(effective_order_by, after)
    ]
    or_terms = []
    params: list = []
    for i, ob in enumerate(effective_order_by):
        # A non-flat sort column's expression carries its own bound params
        # (a JSONPath string, a subquery's segments), and it's re-emitted
        # once per OR-term it appears in -- so its params are collected
        # alongside each occurrence, in the same left-to-right order the
        # placeholders are rendered, not once up front.
        leg_expr, leg_expr_params = _column_expr(ob.column, spec, collation, dialect, treeid)
        leg = _keyset_leg_sql(leg_expr, leg_expr_params, ob.direction, after[i])
        if leg is None:
            continue
        and_terms = []
        and_params: list = []
        for j in range(i):
            tie_expr, tie_expr_params = _column_expr(
                effective_order_by[j].column, spec, collation, dialect, treeid
            )
            tie_sql, tie_params = _keyset_tie_sql(tie_expr, tie_expr_params, after[j])
            and_terms.append(tie_sql)
            and_params.extend(tie_params)
        leg_sql, leg_params = leg
        and_terms.append(leg_sql)
        and_params.extend(leg_params)
        or_terms.append("(" + " AND ".join(and_terms) + ")")
        params.extend(and_params)
    if not or_terms:
        # Every leg was structurally impossible (e.g. a lone `desc` column
        # whose cursor value is already `None`, the minimum -- nothing can
        # rank after it). Correctly means "no further rows", not an error.
        return "0 = 1", []
    keyset_sql = " OR ".join(or_terms)
    _check_bindings(keyset_sql, params, "keyset seek predicate")
    return keyset_sql, params


def _where_clauses(
    spec: ObjectTypeSpec,
    where: Optional[Any],
    dialect: Optional[Dialect] = None,
    treeid: Optional[int] = None,
    collation: Optional[str] = None,
) -> Tuple[list, list]:
    """Shared `WHERE`-clause + tree-scoping predicate building.

    Used by both `compile_query` and `compile_count_query`, so the two can't
    drift on how tree-scoping is enforced. Carries no privacy predicate at
    all -- this compiler only ever runs against an unproxied database, see
    `object_query.py`'s dispatch.

    `treeid`, when given, appends `AND treeid = ?` -- required on shared
    multi-tree backends (`SharedPostgreSQL`), whose tables hold every tree's
    rows together with `treeid` as part of the primary key. Nothing applies
    this filter automatically at the connection level; every one of
    `SharedDBAPI`'s own query methods (`get_person_handles`, etc.) adds it
    by hand, so this compiler must too, or it silently returns rows from
    every tree sharing the instance -- not just the caller's own. `None`
    (the default) omits the clause entirely, for single-tree-per-database
    backends (`SQLite`, the single-user `PostgreSQL` addon) that have no
    `treeid` column at all -- see `resources/object_query.py`'s
    `_resolve_treeid`.

    `collation`, forwarded verbatim to `where.compile()` (and, through
    `And`/`Or`/`Not`, to every leaf comparison in the tree): a `<`/`<=`/
    `>`/`>=` comparison against a text column needs the exact same
    collation `ORDER BY`/keyset rendering apply to that column (see
    `_collate_suffix`'s own docstring), or a "how many rows sort before
    this one" count-only query (`compile_count_query`, below -- used by
    gramps-connect's `ViewStore.globalRankOfItem` to know which row to
    highlight after a search/filter/sort change) can silently disagree
    with the row's actual `ORDER BY` position.
    """
    clauses = []
    params: list = []
    if where is not None:
        sql, p = where.compile(spec, dialect, treeid, collation)
        clauses.append(f"({sql})")
        params.extend(p)
    if treeid is not None:
        clauses.append("treeid = ?")
        params.append(treeid)
    return clauses, params


def _order_direction_sql(ob: OrderBy, dialect: Optional[Dialect]) -> str:
    """`ASC`/`DESC` for one `ORDER BY` column, pinned to the "`NULL` is
    smallest" total order that `_keyset_leg_sql` and `proxied_query.py`'s
    `_null_safe_cmp` both assume.

    That is SQLite's default, so SQLite gets the bare keyword. PostgreSQL's
    default is the opposite (`NULL` is largest: last in `ASC`, first in
    `DESC`), which both reordered results relative to SQLite and made the
    keyset seek skip rows -- so it gets an explicit `NULLS FIRST`/`NULLS
    LAST`. `handle` is left bare: it's the `NOT NULL` primary key, so the
    clause changes nothing there, and a bare `ASC`/`DESC` keeps the
    default-ordered primary-key index usable for the sort.
    """
    keyword = ob.direction.upper()
    if dialect != Dialect.POSTGRESQL or ob.column == "handle":
        return keyword
    return f"{keyword} NULLS FIRST" if ob.direction == "asc" else f"{keyword} NULLS LAST"


def compile_query(
    spec: ObjectTypeSpec,
    query: Query,
    *,
    collation: Optional[str] = None,
    dialect: Optional[Dialect] = None,
    treeid: Optional[int] = None,
) -> Tuple[str, list]:
    """Compile a `Query` into a parameterized `SELECT ... FROM <spec.table>` statement.

    Returns `(sql, params)` where `sql` uses `?` placeholders and `params` is
    the positional parameter list, matching `db.dbapi.execute(sql, params)`.

    Carries no privacy predicate: only ever call this against an unproxied
    database (see `object_query.py`'s dispatch) -- a proxied query runs
    through Gramps' own `Filter`/`Rule` machinery instead
    (`proxied_query.py`), never this compiler. `AND treeid = ?` is appended
    unconditionally whenever `treeid` is given -- see `_where_clauses`.

    `collation`, if given, names a locale collation already ensured to exist
    on the connection (see `resources/object_query.py`'s `_resolve_collation`)
    and is applied to every text-typed `ORDER BY` column (and the matching
    keyset comparisons) via `COLLATE "<collation>"`. Omitted (the default),
    text columns still get `COLLATE "NOCASE"` on SQLite (see `_column_expr`)
    -- ASCII case-folding built into SQLite itself, not full locale parity,
    but enough to keep an uncapitalized surname prefix ("de Vos") from
    sorting after every "Z..." surname instead of interleaving with them.
    PostgreSQL has no built-in `NOCASE`, so an explicit `collation` is still
    needed there for the same fix.

    A `select` entry given as a dotted/bracketed path string is resolved
    here (via `resolve_ref_string`) before rendering, so the same text
    means the same thing in `select` as it does in a `where_expr` -- a
    `QueryError` from an unknown column or a malformed path surfaces from
    this call, not from the database.

    `dialect` selects which backend-specific SQL to render for any `select`
    or `where` entry that's a `JsonPath` or a `RelatedObject` (see
    `_render_json_path`/`_render_related_object`), and also which physical
    name a plain column gets if it's in `_POSTGRESQL_PHYSICAL_COLUMN_OVERRIDES`
    (e.g. `Media.desc`) -- that applies to `order_by`/keyset pagination too,
    not just `select`/`where`, since PostgreSQL's physical table has the
    same renamed column either way. Omitting `dialect` is safe for a query
    that touches none of the above (plain columns not in that override
    table, no `JsonPath`/`RelatedObject`); it is not safe in general.
    """
    columns = [
        resolve_ref_string(spec, entry) if isinstance(entry, str) else entry
        for entry in (query.select if query.select else sorted(spec.columns))
    ]

    ordering = effective_order_by(resolve_order_by(spec, query.order_by))

    select_parts = []
    select_params: list = []
    for i, column in enumerate(columns):
        sql_frag, p = _render_column(column, spec, dialect, treeid=treeid)
        # Every computed entry gets an output name no table column has.
        # PostgreSQL names a scalar subquery after its inner column, so
        # `birth.gramps_id` would come out named `gramps_id` -- and a bare
        # `ORDER BY gramps_id` resolves against output names first: it was
        # ambiguous with the record's own `gramps_id` (and with `handle`,
        # always the final tiebreak, for `birth.handle`), or silently sorted
        # by the related record's column when the record's own wasn't
        # selected. A flat column's output name is that same column, so it
        # can't mislead a sort and stays as written. Rows are read by
        # position, so the names themselves never surface.
        if not isinstance(column, str):
            sql_frag = f"{sql_frag} AS goql_select_{i}"
        select_parts.append(sql_frag)
        select_params.extend(p)

    where_clauses, where_params = _where_clauses(spec, query.where, dialect, treeid, collation)
    where_params = list(where_params)

    if query.after is not None:
        sql, p = _compile_keyset(ordering, query.after, spec, collation, dialect, treeid)
        where_clauses.append(f"({sql})")
        where_params.extend(p)

    # Built before assembly, not inline: a non-flat sort column contributes
    # bound params of its own, and they belong after the WHERE/keyset params
    # and before `LIMIT`'s -- the order the placeholders appear in the SQL.
    order_exprs: List[Tuple[str, list]] = [
        _column_expr(ob.column, spec, collation, dialect, treeid) for ob in ordering
    ]

    if _defers_select(columns, query, dialect):
        return _compile_deferred_select(
            spec,
            ordering,
            order_exprs,
            select_parts,
            select_params,
            where_clauses,
            where_params,
            query.limit,
            dialect,
            treeid,
        )

    order_parts = [
        f"{order_sql} {_order_direction_sql(ob, dialect)}"
        for ob, (order_sql, _) in zip(ordering, order_exprs)
    ]
    params = select_params + where_params
    body_sql = ", ".join(select_parts) + " ".join(where_clauses) + ", ".join(order_parts)
    from_sql, lateral = _from_clause(spec, dialect, body_sql, min_refs=_PG_QUERY_LATERAL_MIN_REFS)
    sql = f"SELECT {', '.join(select_parts)} FROM {from_sql}"
    if where_clauses:
        sql += " WHERE " + " AND ".join(where_clauses)
    sql += " ORDER BY " + ", ".join(order_parts)
    for _, p in order_exprs:
        params.extend(p)
    if query.limit is not None:
        sql += " LIMIT ?"
        params.append(query.limit)
    sql = _finish_pg_row_json(sql, lateral)

    _check_bindings(sql, params, "compiled query")
    return sql, params


def _defers_select(
    columns: Sequence["ColumnRef"], query: Query, dialect: Optional[Dialect]
) -> bool:
    """Whether `compile_query` picks the page first and reads its `select`
    afterwards (`_compile_deferred_select`): on PostgreSQL, for a page
    (`limit`) whose `select` reads more than flat columns.

    PostgreSQL computes a plain expression in the `SELECT` list before the
    `ORDER BY` sort, so when no index gives the order, every matching row's
    JSON was extracted and all but one page of it thrown away: People in
    surname order took 0.9 s a page per JSON field over 100k people, against
    0.1 s in handle order (where the index scan stops at the page). A
    correlated subquery (`birth.date`) was already left until after the
    `LIMIT`, which is why it never showed the cost. SQLite measured no gain,
    so it keeps the single statement."""
    if dialect != Dialect.POSTGRESQL or query.limit is None:
        return False
    return any(not isinstance(column, str) for column in columns)


def _compile_deferred_select(
    spec: ObjectTypeSpec,
    ordering: Sequence[OrderBy],
    order_exprs: Sequence[Tuple[str, list]],
    select_parts: Sequence[str],
    select_params: Sequence[Any],
    where_clauses: Sequence[str],
    where_params: Sequence[Any],
    limit: int,
    dialect: Optional[Dialect],
    treeid: Optional[int],
) -> Tuple[str, list]:
    """`compile_query`'s statement as two steps in one: an inner query
    finds the page -- each row's handle and sort keys, under the same
    `WHERE`/keyset/`ORDER BY`/`LIMIT` -- and the outer one joins those rows
    back by primary key and computes `select` for them alone, in the page's
    order. See `_defers_select` for why.

    The sort keys come out of the inner query as `goql_key_<i>` and both
    levels sort by those names, so each key (with its `COLLATE`, part of
    the expression) is computed once per row, and the outer sort reads the
    same values the inner one chose the page by -- the same rows in the same
    order as the single statement."""
    table = spec.table
    key_parts = [
        f"{order_sql} AS goql_key_{i}" for i, (order_sql, _) in enumerate(order_exprs)
    ]
    inner_body = ", ".join(key_parts) + " ".join(where_clauses)
    inner_from, inner_lateral = _from_clause(
        spec, dialect, inner_body, min_refs=_PG_QUERY_LATERAL_MIN_REFS
    )
    inner = f"SELECT {table}.handle AS goql_handle, {', '.join(key_parts)} FROM {inner_from}"
    if where_clauses:
        inner += " WHERE " + " AND ".join(where_clauses)
    inner += " ORDER BY " + ", ".join(
        f"goql_key_{i} {_order_direction_sql(ob, dialect)}" for i, ob in enumerate(ordering)
    )
    inner += " LIMIT ?"
    inner = _finish_pg_row_json(inner, inner_lateral)

    outer_from, outer_lateral = _from_clause(
        spec, dialect, ", ".join(select_parts), min_refs=_PG_QUERY_LATERAL_MIN_REFS
    )
    # `_from_clause` starts with the table itself; the page goes before it,
    # so the `LATERAL` join (if any) still follows the row it parses.
    join_on = f"{table}.handle = goql_page.goql_handle"
    join_params: list = []
    if treeid is not None:
        join_on += f" AND {table}.treeid = ?"
        join_params.append(treeid)
    # The inner query is finished on its own (its `LATERAL` choice is its
    # own) and spliced in after the outer one is, so finishing the outer
    # can't rewrite the inner's parsed-row references.
    outer_from = outer_from.replace(
        table, f"(goql_inner_page) AS goql_page JOIN {table} ON {join_on}", 1
    )
    sql = f"SELECT {', '.join(select_parts)} FROM {outer_from}"
    sql += " ORDER BY " + ", ".join(
        f"goql_page.goql_key_{i} {_order_direction_sql(ob, dialect)}"
        for i, ob in enumerate(ordering)
    )
    sql = _finish_pg_row_json(sql, outer_lateral).replace("goql_inner_page", inner, 1)

    params = list(select_params)
    for _, p in order_exprs:
        params.extend(p)
    params.extend(where_params)
    params.append(limit)
    params.extend(join_params)
    _check_bindings(sql, params, "compiled query")
    return sql, params


def compile_count_query(
    spec: ObjectTypeSpec,
    query: Query,
    *,
    collation: Optional[str] = None,
    dialect: Optional[Dialect] = None,
    treeid: Optional[int] = None,
) -> Tuple[str, list]:
    """Compile a `Query` into a parameterized `SELECT COUNT(*) FROM <spec.table>`.

    Uses the same `where` and tree-scoping logic as `compile_query` -- see
    there for details -- but ignores `select`/`order_by`/`limit`/`after`,
    since a count has no columns, sort order, or page to return. In
    particular this is a count of *all* matching rows, not of just the
    current keyset page.

    `collation`: see `compile_query`'s own docstring -- matters here too,
    and arguably more: a count-only query is exactly how a caller answers
    "how many rows come before this one under the current sort" (see
    `_where_clauses`'s own doc comment), which only means what it says if
    `where`'s own ordering comparisons use the same collation `ORDER BY`
    would.
    """
    where_clauses, params = _where_clauses(spec, query.where, dialect, treeid, collation)
    from_sql, lateral = _from_clause(
        spec, dialect, " ".join(where_clauses), min_refs=_PG_COUNT_LATERAL_MIN_REFS
    )
    sql = f"SELECT COUNT(*) FROM {from_sql}"
    if where_clauses:
        sql += " WHERE " + " AND ".join(where_clauses)
    sql = _finish_pg_row_json(sql, lateral)
    _check_bindings(sql, params, "compiled count query")
    return sql, params


def _non_null_type(value_type: Any) -> Any:
    """`value_type` without `"null"`: a nullable field's type is a list
    (`["integer", "null"]`), which converts the same way as its one other
    member. A list naming more than one other type is left as a list."""
    if isinstance(value_type, list):
        types = [t for t in value_type if t != "null"]
        return types[0] if len(types) == 1 else types
    return value_type


def _to_bool(value: Any) -> Any:
    if isinstance(value, str):
        value = _parse_json_text(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return bool(value)
    return value


def _parse_json_text(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return value


def _select_converter(column: "ColumnRef", spec: ObjectTypeSpec) -> Optional[Any]:
    """How to turn one `select` column's database value into its schema
    type, or `None` when it already arrives as one."""
    column, spec = unwrap_ref(column, spec)
    name = column.name if isinstance(column, FlatColumnRef) else column
    if isinstance(name, str):
        return _to_bool if name in spec.bool_columns else None
    value_type = _non_null_type(ref_value_type(spec, column))
    if value_type == "boolean":
        return _to_bool
    if value_type in ("integer", "number") or is_composite_type(value_type):
        return _parse_json_text
    return None


def select_normalizer(
    spec: ObjectTypeSpec, select: Optional[Sequence["SelectRef"]]
) -> Callable[[Sequence[Any]], tuple]:
    """A function turning one row of `compile_query`'s result for `select`
    into the same values the evaluator path (`proxied_query.run_query`)
    returns: each value as the type Gramps' schema gives it, whatever the
    database handed back.

    The database alone gets this wrong in three ways: a boolean is `0`/`1`
    on SQLite (it has no boolean type, and Gramps stores flat `private` as
    INTEGER everywhere); PostgreSQL's `jsonb_extract_path_text` returns
    every JSON scalar as text (`'2389036'`, `'true'`); and SQLite's
    `json_extract` returns an object or array as JSON text. So a boolean
    comes back as `True`/`False`, a number as a number, and an object or
    array parsed. `None` stays `None`, and a string column is never
    touched -- a person named "123" stays the string "123".

    `select` is what was passed as `Query.select` (`None` meaning every flat
    column, as there), so path strings resolve exactly as `compile_query`
    resolved them. Resolved once, here, not per row.
    """
    columns = [
        resolve_ref_string(spec, entry) if isinstance(entry, str) else entry
        for entry in (select if select else sorted(spec.columns))
    ]
    converters = [_select_converter(column, spec) for column in columns]

    def normalize(row: Sequence[Any]) -> tuple:
        return tuple(
            value if convert is None or value is None else convert(value)
            for convert, value in zip(converters, row)
        )

    return normalize
