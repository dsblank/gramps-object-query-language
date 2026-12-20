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

"""An "almost Python" expression language, parsed into `object_query.py`'s
JSON `where` shape -- e.g. `"primary_name.surname_list[0].surname == 'Smith'"`
becomes `[{"column": {"json_path": [...]}, "op": "eq", "value": "Smith"}]`.

Uses `ast.parse(expr, mode="eval")` as pure syntax, never `eval()` or
`compile()` -- the tree is inspected and translated node-by-node into plain
JSON, never executed. Safety comes from whitelisting node *shapes*, not
blacklisting names: any AST node this module doesn't explicitly recognize
(function calls other than the whitelisted `like(...)`/`regex(...)`/
`any(...)`/`len(...)` forms, lambdas, attribute access building toward
dunder names, imports, walrus, f-strings, ...) is rejected by
`_translate_*` simply never handling it and falling through to a
`QueryLangError`.

The one exception to "parsed, never rewritten": `any(cond for x in rel [if
...])` and `len([... for x in rel if ...])` are comprehension *sugar* for
`exists(rel, cond)`/`count(rel, cond)`, desugared by a dedicated AST pass
(`_desugar_comprehensions`, see the "comprehension sugar" section below)
before any `_translate_*` function runs -- every other comprehension shape
(bare `[...]`/`{...}`/`{...: ...}`, more than one `for` clause, tuple-unpack
targets, ...) still falls through to the same `QueryLangError` any other
unrecognized node shape gets.

Deliberately not wired to any HTTP endpoint yet -- see `query.py`'s
`JsonPath`, which followed the same build-it-standalone-first,
wire-it-up-later path this session.

Current scope, matching what `object_query.py`'s wire format actually
supports today:

- Top level is a boolean expression of comparisons combined with `and`/`or`/
  `not`, nested however Python's own precedence and grouping resolves it
  (`not` binds tightest, then `and`, then `or`, and parentheses group as
  usual) -- `not a == b and c > d or e == f` parses the same way real
  Python would. The wire shape stays a flat list of leaf conditions,
  implicitly AND'd, for any expression that doesn't use `or`/`not` at all
  -- byte-identical to before either was supported. An expression that
  does use them gets an `{"or": [...]}`/`{"and": [...]}`/`{"not": node}`
  node in place of a leaf wherever it's needed -- see
  `_translate_top_level`/`_translate_bool_or_leaf`.
- A comparison is `OPERAND OP OPERAND` where `OP` is one of
  `== != < <= > >=`, `is`/`is not`, or Python's `in`/`not in`
  (`path in [v1, v2, ...]`) -- these are all the same `ast.Compare` node
  shape, just different `ops`. `is`/`is not` are pure sugar for `==`/`!=`
  (no notion of object identity here, only value equality) and `not in`
  is pure sugar for wrapping `in`'s own translation in `{"not": ...}` --
  none of the three introduce a new wire shape.
- Either side of `==`/`!=`/`</`/`<=`/`>`/`>=` may be the path and the other
  the value -- `5 < gender` and `gender > 5` compile to the identical wire
  node, via `_FLIP_OP` (`lt`<->`gt`, `lte`<->`gte`, `eq`/`ne` unchanged) --
  the wire shape always renders the path as `"column"`, regardless of which
  side of the source expression it was written on. `count(...)`/`len(...)`
  stay an exception on purpose: each is only ever recognized when it's *the*
  left-hand operand, per its own left-hand-side-only v1 scope (see
  `_translate_column_or_computed`) -- `2 < count(children)` doesn't flip into
  a supported shape, unlike `2 < gender`.
- `in` has a second shape too: `'substring' in path` (a string literal on
  the left, a path on the right) is a plain substring test (`Contains`),
  disambiguated from `path in [...]` purely by the right-hand node's shape
  (`ast.List` vs. a path) -- the same `ast.Compare`/`ast.In` node either way.
- `like(path, 'pattern%')` and `regex(path, 'pattern')` are whitelisted
  function-call forms, for the two operators (`Like`, `Regex`) that aren't
  Python operators.
- A path is a bare identifier optionally followed by `.attr` / `[index]`
  segments, e.g. `gender` or `primary_name.surname_list[0].surname`.
  Single-segment paths that match the target type's flat column whitelist
  resolve to a plain column reference (a real indexed SQL column); every
  other path becomes a `{"json_path": [...]}` reference.
- On the *value* side of a comparison, `ClassName.CONST` (e.g. `Person.MALE`,
  `Note.FLOWED`, `Date.MOD_ABOUT`, `EventType.BIRTH`) resolves to the real
  value read off the actual Gramps class -- see `_CONSTANTS` -- so
  `gender == Person.MALE` and `gender == 1` compile identically. Only a
  `Name.Attribute` shape one level deep is recognized (not `a.b.CONST`).
  Covers both flat-column fields (`Person.gender`, `Citation.confidence`,
  `Note.format`) and fields that only live nested in `json_data`
  (`birth.date.modifier == Date.MOD_ABOUT`, `type.value == EventType.BIRTH`)
  -- the constant class list is unrelated to where the field it's compared
  against happens to live.
- Also on the value side, `Date('Jan 1, 1968')` -- another whitelisted call
  form -- parses a human date string with Gramps' own
  date parser and resolves to `.sortval`, a plain comparable integer
  (Julian day number), so `event.date.sortval >= Date('Jan 1, 1968')` and
  `birth.date.sortval >= Date('Jan 1, 1968')` both work with ordinary
  `>=`/`<=`/`<`/`>`.
- A path may cross a relationship, not just index into one column's own
  `json_data` -- `birth`/`death` (`Person` -> `Event`), `father`/`mother`
  (`Family` -> `Person`), `place` (`Event` -> `Place`) are resolved by
  `query.py`'s `resolve_column_path()`, which this module's path
  translation defers to entirely (see `_translate_column`) rather than
  duplicating any relationship knowledge here. `birth.date.sortval`,
  `father.surname`, and `birth.place.title` are all valid paths this way.
"""

from __future__ import annotations

import ast
import copy
import difflib
import keyword
import re
import contextlib
import contextvars
from dataclasses import replace
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

from gramps.gen.datehandler import parser as _date_parser
from gramps.gen.lib import (
    AttributeType,
    ChildRefType,
    Citation,
    Date,
    EventRoleType,
    EventType,
    FamilyRelType,
    MarkerType,
    NameOriginType,
    NameType,
    Note,
    NoteType,
    Person,
    PlaceType,
    RepositoryType,
    SourceMediaType,
    SrcAttributeType,
    StyledTextTagType,
    UrlType,
)
from gramps.gen.lib.grampstype import GrampsType

from .query import (
    CITATION,
    EVENT,
    FAMILY,
    MEDIA,
    NOTE,
    PERSON,
    PLACE,
    REPOSITORY,
    SOURCE,
    TAG,
    And,
    BacklinkClassFilter,
    Backlinks,
    Arithmetic,
    Collection,
    Coalesce,
    Concat,
    CollectionCount,
    CollectionPick,
    ColumnRef,
    LinkPick,
    Contains,
    Eq,
    Exists,
    FlatColumnRef,
    Gt,
    Gte,
    In,
    JsonArrayCount,
    JsonArrayPick,
    JsonArrayExists,
    Like,
    Lt,
    Lte,
    Ne,
    Not,
    OrderBy,
    ObjectTypeSpec,
    Or,
    QueryError,
    JsonPath,
    Length,
    Referrer,
    RelatedObject,
    Regex,
    SelectRef,
    default_ref_key,
    _did_you_mean,
    _COLLECTIONS,
    _RELATIONSHIPS,
    json_handle_kind,
    ref_value_type,
    relationship_link,
    relationship_target,
    resolve_any_path,
    resolve_collection,
    resolve_column_path,
    resolve_length_path,
    resolve_ref_string,
    _schema_properties,
    self_name,
    stored_handle_ref,
    unwrap_ref,
    walk_schema,
)

# Namespace -> ObjectTypeSpec. Both the lowercase form and the actual Gramps
# class-name casing (Person, Family, ...) are accepted; no single-letter
# aliases -- those aren't what was asked for, and Gramps' own gramps_id
# prefixes (P = Place, I = Person, ...) don't line up with the object names
# anyway, so a letter scheme here would just invite confusion.
_NAMES = {
    "person": PERSON,
    "family": FAMILY,
    "event": EVENT,
    "place": PLACE,
    "repository": REPOSITORY,
    "source": SOURCE,
    "citation": CITATION,
    "media": MEDIA,
    "note": NOTE,
    "tag": TAG,
}
_NAMESPACES: dict[str, ObjectTypeSpec] = {
    **_NAMES,
    **{name.capitalize(): spec for name, spec in _NAMES.items()},
}

# `ClassName.CONST` value constants, e.g. `gender == Person.MALE`,
# `type.value == EventType.BIRTH`, `birth.date.modifier == Date.MOD_ABOUT`.
# Values are read off the real Gramps classes, never hardcoded, so they
# can't drift out of sync with core if a constant's underlying value ever
# changes -- see `_int_constants`. Covers both constants that attach to a
# *flat* column (`Person.gender`, `Citation.confidence`, `Note.format`) and
# ones that only live nested in `json_data` (`Event.type` is stored as
# `{"_class": "EventType", "value": 12, "string": ""}`, so the constant is
# compared against `type.value`, not `type` itself) -- `_translate_constant`
# doesn't care which; that distinction is entirely in how the *path* side of
# the comparison resolves (`resolve_column_path`).
#
# User-defined custom type values (a `PlaceType` of "Ranch", say) have no
# fixed constant to name -- only a per-tree string paired with `.CUSTOM` --
# so they're reached by comparing the type itself with a name instead
# (`type == 'Ranch'`), see `_type_name_condition`.
_CONSTANT_CLASSES: dict[str, type] = {
    "Person": Person,
    "Citation": Citation,
    "Note": Note,
    "Date": Date,
    "AttributeType": AttributeType,
    "ChildRefType": ChildRefType,
    "EventRoleType": EventRoleType,
    "EventType": EventType,
    "FamilyRelType": FamilyRelType,
    "MarkerType": MarkerType,
    "NameOriginType": NameOriginType,
    "NameType": NameType,
    "NoteType": NoteType,
    "PlaceType": PlaceType,
    "RepositoryType": RepositoryType,
    "SourceMediaType": SourceMediaType,
    "SrcAttributeType": SrcAttributeType,
    "StyledTextTagType": StyledTextTagType,
    "UrlType": UrlType,
}


def _int_constants(cls: type) -> dict[str, int]:
    """Every ALL_CAPS `int` class attribute on `cls`, e.g. `{"MALE": 1,
    "FEMALE": 0, ...}` for `Person`.

    Auto-derived rather than hand-listed so a new constant added to a
    Gramps class (or the value of an existing one changing) shows up here
    automatically instead of silently drifting out of sync. `bool` is
    excluded despite being an `int` subclass -- no Gramps class defines a
    meaningful all-caps boolean constant, and including it would risk
    picking up something like a stray `True`/`False` class attribute as if
    it were a real value.
    """
    return {
        name: value
        for name in dir(cls)
        if name.isupper() and not name.startswith("_")
        for value in [getattr(cls, name)]
        if isinstance(value, int) and not isinstance(value, bool)
    }


_CONSTANTS: dict[str, dict[str, Any]] = {
    class_name: _int_constants(cls) for class_name, cls in _CONSTANT_CLASSES.items()
}


#: The text being parsed, so an error can quote what the user wrote (see
#: `_show`) rather than the rewritten form the parser works on.
_SOURCE: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("goql_source", default=None)


@contextlib.contextmanager
def _quoting(source: str) -> Iterator[None]:
    token = _SOURCE.set(source)
    try:
        yield
    finally:
        _SOURCE.reset(token)


def _show(node: ast.AST) -> str:
    """The text the user wrote for `node`, for an error message. Rewritten
    nodes keep the position of what they replace (`attribute_list['Age']`
    becomes a pick, `Env.X` a value), so this quotes the original; a node
    with no position of its own falls back to Python's spelling of it."""
    source = _SOURCE.get()
    if source is not None and getattr(node, "end_col_offset", None) is not None:
        segment = ast.get_source_segment(source, node)
        if segment:
            return segment
    return ast.unparse(node)


def _syntax_error(kind: str, text: str, error: SyntaxError) -> "QueryLangError":
    """`<kind> at column N (<what>): <text>` with a marker under the spot,
    and a hint for the usual slips."""
    if not text.strip():
        return QueryLangError(f"{kind}: the expression is empty")
    column = error.offset or 0
    where = f" at column {column}" if column and column <= len(text) else ""
    reason = "" if error.msg == "invalid syntax" else f" ({error.msg})"
    # Hints go before any " -- ": clients may show only that first part.
    # A named argument (`generations=4`) is an `=` too, so it doesn't count.
    unnamed = re.sub(r"[(,]\s*[A-Za-z_]\w*\s*=(?!=)", "(", text)
    if "positional argument follows keyword argument" in (error.msg or ""):
        hint = ", write every argument by name, e.g. generations=4"
    elif re.search(r"(?<![=!<>])=(?!=)", unnamed):
        hint = ", a single = isn't a comparison; write =="
    elif not where:
        hint = ", it ends too early; something is missing at the end"
    else:
        hint = ""
    pointer = f"\n  {text}\n  {' ' * max(column - 1, 0)}^" if where and "\n" not in text else ""
    return QueryLangError(f"{kind}{where}{reason}{hint}: {text!r}{pointer}")


class QueryLangError(ValueError):
    """Raised when an expression doesn't parse or uses unsupported syntax."""


def resolve_namespace(namespace: str) -> ObjectTypeSpec:
    """Look up the `ObjectTypeSpec` for a namespace string (`"person"` or `"Person"`, ...)."""
    try:
        return _NAMESPACES[namespace]
    except KeyError:
        raise QueryLangError(f"unknown namespace: {namespace!r}") from None


def _translate_constant(class_name: str, const_name: str) -> Any:
    try:
        constants = _CONSTANTS[class_name]
    except KeyError:
        raise QueryLangError(
            f"unknown name {class_name!r}{_did_you_mean(class_name, _CONSTANTS)} -- "
            f"named values come from: {', '.join(sorted(_CONSTANTS))}"
        ) from None
    try:
        return constants[const_name]
    except KeyError:
        raise QueryLangError(
            f"{class_name} has no {const_name}{_did_you_mean(const_name, constants)}; "
            f"its values: {', '.join(class_name + '.' + n for n in constants)}"
        ) from None


_FLIP_OP: dict[str, str] = {
    # For "value OP field" (the literal written on the left, e.g.
    # "Date(...) < mother.birth.sortval") -- the wire shape always puts the
    # column first, so the operator has to flip to keep the same meaning:
    # "A < B" becomes "B > A" once B (the field) is what's rendered as
    # "column". eq/ne are symmetric and flip to themselves.
    "eq": "eq",
    "ne": "ne",
    "lt": "gt",
    "lte": "gte",
    "gt": "lt",
    "gte": "lte",
}


_COMPARE_OPS: dict[type, str] = {
    ast.Eq: "eq",
    ast.NotEq: "ne",
    ast.Lt: "lt",
    ast.LtE: "lte",
    ast.Gt: "gt",
    ast.GtE: "gte",
    ast.In: "in",
    # `is`/`is not` are pure sugar for `==`/`!=` here -- this language has no
    # notion of object identity distinct from value equality, so `gender is
    # None` and `gender == None` compile to the exact same wire node. Reusing
    # "eq"/"ne" verbatim (rather than a dedicated "is"/"is not" wire op) means
    # every existing "eq"/"ne" code path -- field-vs-field, count(...), the
    # SQL/evaluator dialects -- already handles them with no new branches.
    ast.Is: "eq",
    ast.IsNot: "ne",
}


def _translate_path(node: ast.AST) -> List[Union[str, int]]:
    """Walk a `Name`/`Attribute`/`Subscript` chain into an ordered segment list.

    `a.b[0].c` is nested as `Attribute(Attribute(Subscript(Attribute(Name)))...)`
    with the outermost node being the *last* segment -- recurse to the base
    `Name` first, then build the list root-to-leaf.
    """
    if isinstance(node, ast.Name):
        if node.id[:1].isupper() and node.id != ENV_NAME:
            # No field starts with a capital: a misspelled `Person.MALE`.
            raise QueryLangError(
                f"unknown name {node.id!r}{_did_you_mean(node.id, _CONSTANTS)} -- fields start "
                f"with a small letter; named values come from: {', '.join(sorted(_CONSTANTS))}"
            )
        return [node.id]
    if isinstance(node, ast.Attribute):
        return _translate_path(node.value) + [node.attr]
    if isinstance(node, ast.Subscript):
        index_node = node.slice
        if not isinstance(index_node, ast.Constant) or not isinstance(
            index_node.value, int
        ) or isinstance(index_node.value, bool):
            raise QueryLangError(
                f"{_show(node)}: an index is a number from 0, e.g. [0] for the first -- "
                f"[-1], slices ([0:2]) and names in brackets don't work here"
            )
        if index_node.value < 0:
            raise QueryLangError(
                f"{_show(node)}: an index is a number from 0, e.g. [0] for the first -- "
                f"counting from the end ([-1]) isn't supported"
            )
        return _translate_path(node.value) + [index_node.value]
    unsupported = _unsupported_call(node)
    if unsupported is not None:
        raise QueryLangError(unsupported)
    raise QueryLangError(
        f"expected a field here, such as surname or birth.date.sortval -- got: {_show(node)}"
    )


def _translate_column(node: ast.AST, spec: ObjectTypeSpec) -> Union[str, dict]:
    """Translate a path into a wire column reference: a plain string if it's
    a single segment matching a real flat column, `{"json_path": [...]}`
    otherwise.

    No relationship-specific knowledge lives here -- a multi-segment path
    like `birth.date.sortval` or `father.surname` becomes
    `{"json_path": ["birth", "date", "sortval"]}` the same way any other
    multi-segment path does; `object_query.py`'s `_parse_column_ref` is
    what actually recognizes `"birth"`/`"father"`/etc. as relationship
    roots (via `query.py`'s `resolve_column_path`) once it receives that
    wire form. A bare relationship name with nothing after it
    (`"birth"` alone) isn't a real flat column, so it falls through to
    `{"json_path": ["birth"]}` here too -- `resolve_column_path` rejects
    that with a clear error downstream, just one layer later than a
    dedicated check here would.
    """
    segments = _translate_path(node)
    if len(segments) == 1 and isinstance(segments[0], str) and segments[0] in spec.columns:
        return segments[0]
    return {"json_path": segments}


def _translate_count_call(node: ast.Call, spec: ObjectTypeSpec) -> dict:
    """Translate `count(relationship[, condition])` into
    `{"count_of": {"relationship": ..., "where": [...]}}` -- the *value*-
    producing counterpart to `exists(...)`'s leaf-producing
    `_translate_exists_call`. Appears as a comparison's column
    (`count(children) > 2`), never as a leaf on its own -- a bare
    `count(children)` with no comparison isn't a boolean, so it's rejected
    the same way a bare path (`gender`, with no `== ...`) already is.

    `relationship`/`condition` resolve exactly like `exists(...)`'s do --
    same `resolve_collection` lookup, same recursive `_translate_top_level`
    against the collection's target type for the optional condition (or,
    for `Backlinks`, `_translate_backlinks_condition` -- see
    `_translate_exists_call`'s own docstring).
    """
    if not 1 <= len(node.args) <= 2 or node.keywords:
        raise QueryLangError(
            f"count() takes a collection and, optionally, a condition on its entries: count(events) > 2, count(events, type == 'Census') > 0 -- got: {_show(node)}"
        )
    name_node = node.args[0]
    if not isinstance(name_node, ast.Name):
        raise QueryLangError(
            f"count()'s first argument is a collection of this record, such as events or notes "
            f"(one reached through a link, like father.events, isn't supported) -- got: "
            f"{_show(name_node)}"
        )
    try:
        collection = resolve_collection(spec, name_node.id)
    except QueryError as error:
        raise QueryLangError(str(error)) from error
    payload: dict = {"relationship": name_node.id}
    if len(node.args) == 2:
        if isinstance(collection, Backlinks):
            payload["where"] = [_translate_backlinks_condition(node.args[1])]
        else:
            payload["where"] = _translate_top_level(node.args[1], _collection_condition_spec(collection))
    return {"count_of": payload}


def _is_count_call(node: ast.AST) -> bool:
    """Is `node` a `count(...)` call, without translating it? Used to
    classify a comparison's operand as column-like *before* deciding how to
    translate it -- see `_translate_compare`'s left/right classification.
    """
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "count"


def _is_len_call(node: ast.AST) -> bool:
    """Is `node` a `len(path)` call (the array-length form, not the
    list-comprehension sugar for `count(...)` -- that's already been rewritten
    away by `_desugar_comprehensions` before this ever runs, see
    `_ComprehensionDesugarer.visit_Call`)? Same role as `_is_count_call`, for
    the same classify-before-translate reason.
    """
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "len"


def _try_resolve_bare_collection(node: ast.AST, spec: ObjectTypeSpec) -> Optional[Union["Collection", Backlinks]]:
    """`node` resolved as a registered `Collection`, if it's a bare name
    that is one -- else `None` (not an error; the caller falls through to
    resolving it as an ordinary array path instead).

    This is the one dispatch rule behind `any`/`len`'s whole unification
    with `exists`/`count` (see ROADMAP.md's "one dispatch, two keyword
    generations"): try `resolve_collection` first, fall through to
    `resolve_any_path`/a plain path on failure. No naming-collision risk --
    collection aliases (`children`, `notes`, ...) are deliberately spelled
    differently from the JSON field they wrap (`child_ref_list`,
    `note_list`, ...), so the two resolution attempts can never both
    succeed for the same name.
    """
    if not isinstance(node, ast.Name):
        return None
    try:
        return resolve_collection(spec, node.id)
    except QueryError as error:
        if node.id.startswith("backlinks["):
            # `backlinks['Persn']`: say what's wrong with the class name.
            raise QueryLangError(str(error)) from error
        return None


def _collection_reached_via_relationship_hop(node: ast.AST, spec: ObjectTypeSpec) -> bool:
    """True if `node` is `<relationship chain>.<name>` (one or more hops)
    where `<name>` would resolve as a registered `Collection`/`Backlinks` on
    the far end -- `father.notes`, say (`notes` is a real collection on
    `Person`, just not reachable this way).

    Crossing a relationship to reach a collection isn't supported (not by
    `exists`/`count` either -- see their own "must be a bare relationship
    name" check), but unlike those, `any`/`len` have a second, legitimate
    meaning for a non-bare first argument (a plain array path, optionally
    relationship-prefixed, e.g. `father.attribute_list`) -- so they can't
    reject every non-`Name` outright the way `exists`/`count` do. Without
    this check, `any(father.notes)`/`len(father.notes) > 0` would silently
    fall through to treating `father.notes` as an ordinary (nonexistent)
    JSON path instead, failing later -- if at all before hitting the
    database -- with a confusing "unknown field" error that never explains
    the real issue. This check exists purely to give that same rejection a
    clear reason, matching `exists`/`count`'s own directness.
    """
    try:
        segments = _translate_path(node)
    except QueryLangError:
        return False
    if len(segments) < 2 or not all(isinstance(segment, str) for segment in segments):
        return False
    current = spec
    for name in segments[:-1]:
        target = relationship_target(current, name)
        if target is None:
            return False
        current = target
    try:
        resolve_collection(current, segments[-1])
    except QueryError:
        return False
    return True


def _collection_condition_spec(collection: "Collection") -> ObjectTypeSpec:
    """The spec a `Collection`'s own `condition` resolves against --
    ordinarily `collection.target` itself, but for a *self-linked*
    collection (see `Collection`'s own docstring in query.py, e.g.
    `Person.child_refs`), the condition is actually about one entry in the
    target's own `self_link_field` array (a `ChildRef`, for `child_refs`),
    not the target row's own fields -- reuses `any()`'s own
    `resolve_any_path` to derive that entry's synthetic element spec, the
    same `_class`-based element-class resolution `any()` already relies on.
    Never called for `Backlinks` -- every call site already branches on
    that first (`Backlinks` has no `self_link_field`, and its own
    condition shape -- `BacklinkClassFilter` -- doesn't go through this
    function at all).
    """
    if collection.self_link_field:
        _, element_spec = resolve_any_path(
            collection.target, (collection.self_link_field,), base_column="link.value"
        )
        # `referrer.<path>`: the record holding the entry (see `Referrer`).
        return replace(element_spec, referrers=collection.referrers or (collection.target,))
    return collection.target


def _translate_collection_payload(node: ast.Call, collection: Union["Collection", Backlinks], spec: ObjectTypeSpec) -> dict:
    """`{"relationship": ..., "where": [...]}` -- shared by `any`/`len`'s
    own collection branch (once `node.args[0]` is known to resolve to
    `collection`) and, in spirit, `exists`/`count`'s identical payload --
    kept as its own small helper here rather than calling into
    `_translate_exists_call`/`_translate_count_call` directly, so those two
    stay untouched (frozen at their current capability -- see
    ROADMAP.md) and their own error messages keep saying "exists(...)"/
    "count(...)", not "any(...)"/"len(...)", when something written with
    the older keyword goes wrong.
    """
    payload: dict = {"relationship": node.args[0].id}  # type: ignore[attr-defined]
    if len(node.args) == 2:
        if isinstance(collection, Backlinks):
            payload["where"] = [_translate_backlinks_condition(node.args[1])]
        else:
            payload["where"] = _translate_top_level(node.args[1], _collection_condition_spec(collection))
    return payload


def _translate_len_call(node: ast.Call, spec: ObjectTypeSpec) -> dict:
    """Translate `len(...)` -- three shapes, by argument count and what the
    first argument resolves to (see `_try_resolve_bare_collection`):

    - `len(name)` / `len(name, condition)`, `name` resolves to a registered
      `Collection`: identical to `count(name)`/`count(name, condition)` --
      `{"count_of": {"relationship": ..., "where": [...]}}`.
    - `len(path)` -- one argument, not a collection name: array length,
      unchanged since before this unification -- `{"length_of": <column>}`.
    - `len(path, condition)`, `path` resolves to a list-of-structs JSON
      array: new -- count of elements matching `condition` --
      `{"length_of_matching": {"path": [...], "where": [...]}}`. `<column>`/
      `path` are whatever `_translate_column`/`_translate_path` already
      produce for that path -- resolved into a real `CollectionCount`/
      `Length`/`JsonArrayCount` later, in `json_column_to_ref`/
      `resolve_length_path`/`resolve_any_path`, the same two-stage way
      `count(...)`'s `relationship` name is only resolved once translation
      reaches `query.py`.
    """
    if not 1 <= len(node.args) <= 2 or node.keywords:
        raise QueryLangError(
            f"len() takes a list or collection and, optionally, a condition: len(events) > 2, "
            f"len(events, type == 'Census') > 0, len([e for e in events if ...]) -- got: {_show(node)}"
        )
    first = node.args[0]
    if not _is_path_node(first):
        raise QueryLangError(
            f"len()'s first argument is a list or collection, such as events or attribute_list -- got: {_show(node.args[0])}"
        )
    collection = _try_resolve_bare_collection(first, spec)
    if collection is not None:
        return {"count_of": _translate_collection_payload(node, collection, spec)}
    if _collection_reached_via_relationship_hop(first, spec):
        raise QueryLangError(
            f"len(...)'s first argument can't reach a collection through a "
            f"relationship hop yet -- {_show(first)} names a real "
            f"collection, just not directly on the type being queried: {_show(node)}"
        )
    if len(node.args) == 1:
        return {"length_of": _translate_column(first, spec)}
    segments = _translate_path(first)
    try:
        _, element_spec = resolve_any_path(spec, segments)
    except QueryError as error:
        raise QueryLangError(str(error)) from error
    where = _translate_top_level(node.args[1], element_spec)
    return {"length_of_matching": {"path": list(segments), "where": where}}


def _pick_root(node: ast.AST) -> Optional[Tuple[ast.Call, List[Union[str, int]]]]:
    """`(the _pick(...) call, the path after it)` when `node` is a picked
    list comprehension entry, read on or not
    (`[f for f in parent_families][0].father.surname`); else `None`."""
    rest: List[Union[str, int]] = []
    while True:
        if isinstance(node, ast.Attribute):
            rest.insert(0, node.attr)
            node = node.value
        elif isinstance(node, ast.Subscript) and not isinstance(node.value, ast.ListComp):
            index = node.slice
            if not (isinstance(index, ast.Constant) and isinstance(index.value, int)):
                return None
            rest.insert(0, index.value)
            node = node.value
        else:
            break
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == _PICK
        and len(node.args) == 4
        and not node.keywords
    ):
        return node, rest
    return None


def _translate_pick(call: ast.Call, rest: List[Union[str, int]], spec: ObjectTypeSpec) -> dict:
    """`{"pick": {...}}` for `[x.f for x in rel if cond][n].<rest>`: from a
    collection (`parent_families`), the n-th matching record, read on like a
    relationship; from a list in the record (`attribute_list`), the n-th
    matching entry's field. Resolved in `json_column_to_ref`."""
    source, condition, index, projection = call.args
    field: List[Union[str, int]] = []
    if not (isinstance(projection, ast.Constant) and projection.value is None):
        field = _translate_path(projection)
    field += rest
    payload: dict = {"index": index.value, "field": field}  # type: ignore[attr-defined]
    has_condition = not (isinstance(condition, ast.Constant) and condition.value is None)
    collection = _try_resolve_bare_collection(source, spec)
    if collection is not None:
        if isinstance(collection, Backlinks) or (
            collection.self_link_field and not collection.referrers
        ):
            raise QueryLangError(
                f"can't take one entry of {source.id!r} -- it isn't a list of "  # type: ignore[attr-defined]
                f"records stored on this one"
            )
        payload["relationship"] = source.id  # type: ignore[attr-defined]
        if collection.referrers:
            if has_condition:
                payload["where"] = _translate_top_level(condition, _collection_condition_spec(collection))
            return {"pick": payload}
        if has_condition:
            payload["where"] = _translate_top_level(condition, collection.target)
        return {"pick": payload}
    segments = _translate_path(source)
    try:
        _, element_spec = resolve_any_path(spec, segments)
    except QueryError as error:
        raise QueryLangError(str(error)) from error
    payload["path"] = list(segments)
    if has_condition:
        payload["where"] = _translate_top_level(condition, element_spec)
    return {"pick": payload}


def _translate_projected_count(call: ast.Call, spec: ObjectTypeSpec) -> dict:
    """`len([x.f for x in rel if cond])` / `len(distinct([...]))`, after
    desugaring to `_count(rel, cond, f, distinct)`: `count_of` (a
    collection) or `length_of_matching` (a list in the record) with the
    field to count as `project`. Resolved in `json_column_to_ref`."""
    source, condition, projection, distinct = call.args
    payload: dict = {"project": _translate_path(projection), "distinct": distinct.value}  # type: ignore[attr-defined]
    has_condition = not (isinstance(condition, ast.Constant) and condition.value is None)
    collection = _try_resolve_bare_collection(source, spec)
    if collection is not None:
        if isinstance(collection, Backlinks):
            raise QueryLangError(
                f"can't count a field of {source.id!r} -- count the entries "  # type: ignore[attr-defined]
                f"themselves, e.g. len([b for b in {source.id}])"  # type: ignore[attr-defined]
            )
        payload["relationship"] = source.id  # type: ignore[attr-defined]
        if has_condition:
            payload["where"] = _translate_top_level(condition, _collection_condition_spec(collection))
        return {"count_of": payload}
    if _collection_reached_via_relationship_hop(source, spec):
        raise QueryLangError(
            f"len(...) can't count a collection reached through a relationship "
            f"hop yet: {_show(source)}"
        )
    segments = _translate_path(source)
    try:
        _, element_spec = resolve_any_path(spec, segments)
    except QueryError as error:
        raise QueryLangError(str(error)) from error
    payload["path"] = list(segments)
    if has_condition:
        payload["where"] = _translate_top_level(condition, element_spec)
    return {"length_of_matching": payload}


_ARITHMETIC_AST_OPS = {
    ast.Add: "+",
    ast.Sub: "-",
    ast.Mult: "*",
    ast.Div: "/",
    ast.FloorDiv: "//",
}


def _is_number_literal(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, (int, float))
        and not isinstance(node.value, bool)
    )


def _translate_arithmetic(node: ast.AST, spec: ObjectTypeSpec) -> dict:
    """`{"arithmetic": {"op": ..., "left": ..., "right": ...}}` for `a + b`,
    `(a - b) // 365`, ...: each side `{"number": n}` for a literal, another
    arithmetic, or a column (`_translate_column_or_computed`). A unary minus
    on a column is `0 - column`. At least one side somewhere must be a
    column; `2 + 3` is just a number."""

    def operand(side: ast.AST) -> dict:
        if _is_number_literal(side):
            return {"number": side.value}  # type: ignore[attr-defined]
        if isinstance(side, ast.UnaryOp) and isinstance(side.op, (ast.USub, ast.UAdd)):
            inner = operand(side.operand)
            if isinstance(side.op, ast.UAdd):
                return inner
            if "number" in inner:
                return {"number": -inner["number"]}
            return {"arithmetic": {"op": "-", "left": {"number": 0}, "right": inner}}
        if isinstance(side, ast.BinOp):
            return _translate_arithmetic(side, spec)
        if isinstance(side, ast.Constant):
            # `+` also joins text: `first_name + ' ' + call`. Whether the
            # other side is text is known only once paths resolve
            # (`_arithmetic_from_json`).
            if isinstance(side.value, str) and isinstance(node.op, ast.Add):
                return {"string": side.value}
            if isinstance(side.value, str):
                raise QueryLangError(
                    f"{_ARITHMETIC_AST_OPS.get(type(node.op), 'this operator')} doesn't work on "
                    f"text ({side.value!r}) -- only + joins text"
                )
            raise QueryLangError(f"arithmetic needs numbers, not {side.value!r}")
        return {"column": _translate_column_or_computed(side, spec)}

    if not isinstance(node, ast.BinOp) or type(node.op) not in _ARITHMETIC_AST_OPS:
        raise QueryLangError(
            f"unsupported arithmetic operator (supported: + - * / //): {_show(node)}"
        )
    result = {
        "arithmetic": {
            "op": _ARITHMETIC_AST_OPS[type(node.op)],
            "left": operand(node.left),
            "right": operand(node.right),
        }
    }
    if not _reads_a_column(result):
        written = "text" if _joins_text(result) else "numbers"
        raise QueryLangError(
            f"arithmetic needs at least one field, not only {written}: {_show(node)}"
        )
    return result


def _joins_text(operand: dict) -> bool:
    if "string" in operand:
        return True
    if "arithmetic" in operand:
        payload = operand["arithmetic"]
        return _joins_text(payload["left"]) or _joins_text(payload["right"])
    return False


def _reads_a_column(operand: dict) -> bool:
    if "column" in operand:
        return True
    if "arithmetic" in operand:
        payload = operand["arithmetic"]
        return _reads_a_column(payload["left"]) or _reads_a_column(payload["right"])
    return False


def _is_computed(node: ast.AST) -> bool:
    """A value that isn't a plain path but can stand where a field does in
    a comparison: a count (`len(...)`, or the older `count(...)`), a picked
    list entry (`[...][0]`, read on or not), or arithmetic."""
    return (
        _is_count_call(node)
        or _is_len_call(node)
        or _is_internal_call(node, _COUNT)
        or _is_internal_call(node, _DISTINCT)
        or _is_internal_call(node, _CHAIN)
        or _is_internal_call(node, _DISTINCT_CHAIN)
        or _pick_root(node) is not None
        or _is_arithmetic(node)
        or _is_value_or(node)
    )


def _is_written_value(node: ast.AST) -> bool:
    """Text or a number written in the query (`'?'`, `0`, `-1`)."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) or _is_number_literal(node)
    return isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and _is_number_literal(node.operand)


def _is_value_node(node: ast.AST) -> bool:
    """A value rather than a condition: a path, a computed value, or text
    or a number written in the query."""
    return _is_path_node(node) or _is_computed(node) or _is_written_value(node)


def _is_value_or(node: ast.AST) -> bool:
    """`a or b` between values (`primary_name.call or
    primary_name.first_name`): Python's `or` picking the first non-empty
    one, rather than `or` between conditions."""
    return (
        isinstance(node, ast.BoolOp)
        and isinstance(node.op, ast.Or)
        and all(_is_value_node(value) for value in node.values)
    )


def _translate_value_or(node: ast.BoolOp, spec: ObjectTypeSpec) -> dict:
    """`{"coalesce": [...]}` for `a or b or ...` between values: each part
    `{"string": ...}`/`{"number": ...}` for one written in the query, else
    `{"column": ...}`. Whether they're all text or all numbers is checked
    once paths resolve (`_coalesce_from_json`)."""
    parts = []
    for value in node.values:
        if _is_written_value(value):
            literal = _translate_value(value)
            parts.append({"string": literal} if isinstance(literal, str) else {"number": literal})
        else:
            parts.append({"column": _translate_column_or_computed(value, spec)})
    if not any("column" in part for part in parts):
        raise QueryLangError(f"'or' needs at least one field, not only values written out: {_show(node)}")
    return {"coalesce": parts}


def _is_arithmetic(node: ast.AST) -> bool:
    return isinstance(node, ast.BinOp) or (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
        and not _is_number_literal(node.operand)
    )


def _translate_column_or_computed(node: ast.AST, spec: ObjectTypeSpec) -> Union[str, dict]:
    """A comparison's column-like side: an ordinary path (`_translate_column`),
    or a `count(...)`/`len(...)` call -- the one place a "column" can be a
    *computed* value rather than a path, verbatim. Neither is recognized
    anywhere `_translate_column` itself is called directly (a plain field on
    the other side of a comparison, `'in'`'s list/substring branches) -- v1
    scope only ever treats either as *the* column, never as something
    compared against another field (see ROADMAP.md).
    """
    if isinstance(node, ast.BinOp):
        return _translate_arithmetic(node, spec)
    if _is_value_or(node):
        return _translate_value_or(node, spec)  # type: ignore[arg-type]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and not _is_number_literal(node.operand):
        return _translate_arithmetic(
            ast.BinOp(left=ast.Constant(value=0), op=ast.Sub(), right=node.operand), spec
        )
    picked = _pick_root(node)
    if picked is not None:
        return _translate_pick(*picked, spec)
    if _is_internal_call(node, _COUNT):
        return _translate_projected_count(node, spec)  # type: ignore[arg-type]
    if _is_internal_call(node, _CHAIN):
        return _translate_chain_count(node, spec)  # type: ignore[arg-type]
    if _is_internal_call(node, _DISTINCT) or _is_internal_call(node, _DISTINCT_CHAIN):
        raise QueryLangError(
            "distinct([...]) can only be counted so far -- wrap it in len(...), "
            "e.g. len(distinct([f.father for f in parent_families]))"
        )
    if _is_count_call(node):
        return _translate_count_call(node, spec)
    if _is_len_call(node):
        return _translate_len_call(node, spec)
    return _translate_column(node, spec)


def _translate_date_call(node: ast.Call) -> int:
    """Translate `Date('Jan 1, 1968')` into its `.sortval` (a comparable
    Julian day number), via Gramps' own date parser -- not a custom one.
    """
    if len(node.args) != 1 or node.keywords:
        raise QueryLangError("Date(...) takes exactly 1 positional string argument")
    text = _translate_value(node.args[0])
    if not isinstance(text, str):
        raise QueryLangError(
            "Date(...) takes the date as text in quotes, e.g. Date('1900-01-31') or Date('about 1850')"
        )
    parsed = _date_parser.parse(text)
    if not parsed.is_valid():
        raise QueryLangError(
            f"Date({text!r}): not a date Gramps can read -- try Date('1900-01-31'), "
            f"Date('31 January 1900'), Date('1900'), Date('about 1850') or Date('today')"
        )
    return parsed.sortval


def _translate_value(node: ast.AST) -> Any:
    """Translate a literal: string / int / float / bool / None, `-<number>`,
    a `ClassName.CONST` value constant (e.g. `Person.MALE`, see `_CONSTANTS`),
    or `Date('...')` (see `_translate_date_call`).
    """
    if isinstance(node, _EnvList):
        raise _env_list_misused(node)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        inner = _translate_value(node.operand)
        if not isinstance(inner, (int, float)) or isinstance(inner, bool):
            raise QueryLangError(f"{_show(node)}: '-' only goes before a number")
        return -inner
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return _translate_constant(node.value.id, node.attr)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "Date"
    ):
        return _translate_date_call(node)
    unsupported = _unsupported_call(node)
    if unsupported is not None:
        raise QueryLangError(unsupported)
    if isinstance(node, ast.JoinedStr):
        raise QueryLangError(f"{_show(node)}: f-strings aren't supported -- write plain text in quotes")
    raise QueryLangError(
        f"{_show(node)} isn't a value GOQL understands -- write text in quotes, a number, "
        f"True, False, None, a named value such as EventType.BIRTH, or Date('1900-01-31')"
    )


def _translate_list(node: ast.AST) -> List[Any]:
    if not isinstance(node, ast.List):
        raise QueryLangError(f"expected a list literal, e.g. [1, 2, 3]: {_show(node)}")
    return [_translate_value(elt) for elt in node.elts]


def _is_path_node(node: ast.AST) -> bool:
    """Is `node` a path reference (`Name`/`Attribute`/`Subscript` chain),
    rather than a literal/`Date(...)`/`ClassName.CONST`?

    The one ambiguous shape is a single-level `Attribute(Name, attr)` --
    `Person.MALE` (a constant) and `father.surname` (a path) look
    identical syntactically. Disambiguated the same way `_translate_value`
    already does: whether the base `Name` is a known constant class
    (`_CONSTANT_CLASSES`). Anything deeper (`a.b.c`, `a[0].b`) is
    unambiguously a path -- that shape is never valid for a constant
    (`_translate_value` only recognizes exactly one `Attribute` level).
    """
    if isinstance(node, (ast.Name, ast.Subscript)):
        return True
    if isinstance(node, ast.Attribute):
        if isinstance(node.value, ast.Name) and node.value.id in _CONSTANT_CLASSES:
            return False
        return True
    return False


def _translate_compare(node: ast.Compare, spec: ObjectTypeSpec) -> dict:
    if len(node.ops) != 1 or len(node.comparators) != 1:
        # `a < b < c` -- Python allows chained comparisons, desugaring to
        # pairwise "and": `a < b and b < c` (real Python evaluates each
        # operand at most once; this translator only ever reads a path's
        # *value* at query time, never re-evaluates a Python expression, so
        # that subtlety doesn't apply here -- splitting into independent
        # legs is exactly equivalent). Each leg is an ordinary two-term
        # `ast.Compare`, translated by recursing into this same function --
        # chaining introduces no new comparison semantics of its own, so
        # every leg transparently supports whatever a plain comparison
        # already does (operand ordering, is/is not/in, field-vs-field,
        # even mixed operators like `1 < gender != 3`).
        operands = [node.left, *node.comparators]
        legs = [
            ast.Compare(left=left, ops=[op], comparators=[right])
            for left, op, right in zip(operands, node.ops, operands[1:])
        ]
        return {"and": [_translate_compare(leg, spec) for leg in legs]}
    op_type = type(node.ops[0])
    # "not in" reuses "in"'s own translation below verbatim, then wraps the
    # result in "not" at the very end -- `not (x in y)` already compiles and
    # evaluates correctly (see Done above: the Not/missing-value three-valued
    # logic fix), so there's no new semantics to add here, just sugar for a
    # shape users could already write with explicit parens.
    negate = op_type is ast.NotIn
    lookup_type = ast.In if negate else op_type
    if lookup_type not in _COMPARE_OPS:
        raise QueryLangError(
            f"unsupported comparison operator {op_type.__name__!r} "
            "(supported: == != < <= > >= is 'is not' in 'not in')"
        )
    op = _COMPARE_OPS[lookup_type]
    rhs = node.comparators[0]
    if op == "in":
        if isinstance(rhs, _EnvConstant):
            name = f"{ENV_NAME}.{rhs.env_name}"
            raise QueryLangError(f"{name} is a single value; 'in' needs a list, e.g. handle == {name}")
        if isinstance(rhs, ast.List):
            # "field in [v1, v2, ...]" -- list membership.
            column = _translate_column_or_computed(node.left, spec)
            if isinstance(rhs, _FunctionList):
                _check_function_target(node, column, rhs, spec)
            value = _translate_list(rhs)
            if not value and not isinstance(rhs, _EnvList):
                # A literal `[]` is almost certainly a mistake; an empty
                # `Env` list (no bookmarks yet, ...) just matches nothing.
                raise QueryLangError("'in' requires a non-empty list")
            leaf = {"column": column, "op": "in", "value": value}
            if getattr(rhs, "stored", False):
                leaf["existing_handles"] = True
        elif _is_path_node(rhs):
            # "'substring' in field" / "other_field in field" -- a plain
            # substring test, mirroring what `in` already means for two real
            # Python strings. The field being searched is on the *right*
            # here (unlike every other operator), since that's what makes
            # `'Jan' in given_name` read the same as it would in real Python.
            column = _translate_column(rhs, spec)
            if _is_path_node(node.left):
                # "other_field in field" -- field-vs-field: the needle is
                # itself a path, only known at query execution time, not a
                # literal to bind now.
                value_column = _translate_column(node.left, spec)
                leaf = {"column": column, "op": "contains", "value_column": value_column}
            else:
                substring = _translate_value(node.left)
                if not isinstance(substring, str):
                    raise QueryLangError(
                        "'... in path' (substring test) requires a string literal "
                        "or a field path on the left, e.g. \"'Jan' in given_name\" "
                        f"or \"nickname in given_name\": {_show(node)}"
                    )
                leaf = {"column": column, "op": "contains", "value": substring}
        else:
            # `handle in ancestors(...)` where the caller supplies no such function.
            unsupported = _unsupported_call(rhs) if isinstance(rhs, ast.Call) else None
            if unsupported:
                raise QueryLangError(unsupported)
            raise QueryLangError(
                "'in' requires either a list literal ('field in [1, 2]') or a "
                f"field path on the right ('... in field', a substring test): {_show(node)}"
            )
    else:
        left = node.left
        if _is_path_node(left) or _is_computed(left):
            # "field OP value" / "field OP field". `left` is the column: a
            # path, or a computed value (a count, a picked entry,
            # arithmetic); `rhs` is a literal, or another of those --
            # "len([...]) == len(children)" compares two counts.
            column = _translate_column_or_computed(left, spec)
            if _is_computed(rhs) or _is_path_node(rhs):
                value_column = _translate_column_or_computed(rhs, spec)
                leaf = {"column": column, "op": op, "value_column": value_column}
            else:
                value = _translate_value(rhs)
                leaf = {"column": column, "op": op, "value": value}
        elif _is_path_node(rhs) or _is_computed(rhs):
            # "value OP field", e.g. "Date('Jan 1, 1968') < mother.birth.sortval"
            # -- the literal happened to be written on the left. Flip the
            # operator so the column still renders on the wire's left, the
            # one shape query.py/evaluator.py know how to read.
            value = _translate_value(left)
            column = _translate_column_or_computed(rhs, spec)
            leaf = {"column": column, "op": _FLIP_OP[op], "value": value}
        else:
            unsupported = _unsupported_call(node)
            if unsupported is not None:
                raise QueryLangError(unsupported)
            raise QueryLangError(
                "a comparison needs a field, a count (len(...)), a list entry "
                f"([...][0]) or a calculation on at least one side: {_show(node)}"
            )
    return {"not": leaf} if negate else leaf


def _translate_like_call(node: ast.Call, spec: ObjectTypeSpec) -> dict:
    if len(node.args) != 2 or node.keywords:
        raise QueryLangError(
            f"like() takes a field and a pattern, e.g. like(surname, 'Sm%') -- got: {_show(node)}"
        )
    if not _is_path_node(node.args[0]):
        raise QueryLangError(
            f"like()'s first argument is the field to match, e.g. like(surname, ...) -- got: {_show(node.args[0])}"
        )
    column = _translate_column(node.args[0], spec)
    pattern = _translate_value(node.args[1])
    if not isinstance(pattern, str):
        raise QueryLangError(
            f"like()'s pattern is text in quotes, e.g. like(surname, 'Sm%') -- got: {_show(node.args[1])}"
        )
    # The pattern's escaping is validated by `query.py`'s `Like` constructor,
    # not here -- see `_validate_like_pattern`.
    return {"column": column, "op": "like", "value": pattern}


def _translate_regex_call(node: ast.Call, spec: ObjectTypeSpec) -> dict:
    if len(node.args) != 2 or node.keywords:
        raise QueryLangError(
            f"regex() takes a field and a pattern, e.g. regex(surname, '^Sm') -- got: {_show(node)}"
        )
    if not _is_path_node(node.args[0]):
        raise QueryLangError(
            f"regex()'s first argument is the field to match, e.g. regex(surname, ...) -- got: {_show(node.args[0])}"
        )
    column = _translate_column(node.args[0], spec)
    pattern = _translate_value(node.args[1])
    if not isinstance(pattern, str):
        raise QueryLangError(
            f"regex()'s pattern is text in quotes, e.g. regex(surname, '^Sm') -- got: {_show(node.args[1])}"
        )
    return {"column": column, "op": "regex", "value": pattern}


def _translate_backlinks_condition(node: ast.AST) -> dict:
    """`exists(backlinks, ...)`/`count(backlinks, ...)`'s only supported
    condition shape: a single comparison against `_class`, the referrer's
    own class name (`_class == "Person"`) -- not routed through
    `_translate_compare`'s general and/or/field-path machinery at all,
    since there's no `ObjectTypeSpec` to validate a richer path against (a
    backlink's referrer can be any of the ten object types; see `query.py`'s
    `Backlinks`/`BacklinkClassFilter` docstrings). Chaining (`a < b < c`),
    field-vs-field, and substring/`in`-as-membership-on-a-path are all out
    of scope here on purpose -- only `_class`, `==`/`!=`/`is`/`is not`/`in`
    (folded straight to `"eq"`/`"ne"`/`"in"`, matching `_COMPARE_OPS` --
    `not in` isn't supported, there's no `{"not": ...}` wrapper for this
    leaf shape to unwrap, see `_backlink_condition_from_json`), and a
    string (or string-list, for `in`) literal.
    """
    if not isinstance(node, ast.Compare) or len(node.ops) != 1 or len(node.comparators) != 1:
        raise QueryLangError(
            f"exists(backlinks, ...)'s condition must be a single comparison "
            f"against _class, e.g. _class == \"Person\": {_show(node)}"
        )
    op = _COMPARE_OPS.get(type(node.ops[0]))
    if op not in ("eq", "ne", "in"):
        raise QueryLangError(
            f"_class only supports ==, !=, is, 'is not', in -- not "
            f"{type(node.ops[0]).__name__!r}: {_show(node)}"
        )

    def _is_class_name(candidate: ast.AST) -> bool:
        return isinstance(candidate, ast.Name) and candidate.id == "_class"

    left, rhs = node.left, node.comparators[0]
    if op == "in":
        if not _is_class_name(left):
            raise QueryLangError(
                f"'in' needs _class on the left, e.g. "
                f"_class in [\"Person\", \"Family\"]: {_show(node)}"
            )
        values = _translate_list(rhs)
        if not values or not all(isinstance(v, str) for v in values):
            raise QueryLangError(
                f"_class in [...] needs a non-empty list of string literals: {_show(node)}"
            )
        return {"column": "_class", "op": "in", "value": values}
    if _is_class_name(left):
        value_node = rhs
    elif _is_class_name(rhs):
        value_node = left
        op = _FLIP_OP[op]  # eq/ne flip to themselves -- kept for consistency with every other comparison
    else:
        raise QueryLangError(
            f"{_show(node)}: plain backlinks only knows each referrer's kind (_class == 'Person') -- "
            f"to test a referrer's own fields, name the kind: "
            f"any(p.primary_name.first_name == 'Ann' for p in backlinks['Person'])"
        )
    value = _translate_value(value_node)
    if not isinstance(value, str):
        raise QueryLangError(
            f"_class must be compared against a string literal: {_show(node)}"
        )
    return {"column": "_class", "op": op, "value": value}


def _translate_exists_call(node: ast.Call, spec: ObjectTypeSpec) -> dict:
    """Translate `exists(relationship[, condition])` into
    `{"exists": {"relationship": ..., "where": [...]}}` -- `where` omitted
    entirely when no condition is given (`exists(children)`, "at least one
    related row at all").

    `relationship`'s target type comes from `query.py`'s `_COLLECTIONS`
    registry (via `resolve_collection`), the same way a `_RELATIONSHIPS`
    name's target drives `resolve_column_path` -- `condition`, if given, is
    itself a full `where_expr` boolean expression, just parsed against that
    target type instead of `spec`, via the same `_translate_top_level` this
    module already uses for the top-level expression. `Backlinks` (see
    `resolve_collection`'s own docstring) has no such target type, so its
    `condition` goes through `_translate_backlinks_condition` instead,
    wrapped in a single-element list to match `_translate_top_level`'s own
    `List[dict]` shape.
    """
    if not 1 <= len(node.args) <= 2 or node.keywords:
        raise QueryLangError(
            f"exists() takes a collection and, optionally, a condition on its entries: exists(events), exists(events, type == 'Census') -- got: {_show(node)}"
        )
    name_node = node.args[0]
    if not isinstance(name_node, ast.Name):
        raise QueryLangError(
            f"exists()'s first argument is a collection of this record, such as events or notes "
            f"(one reached through a link, like father.events, isn't supported) -- got: "
            f"{_show(name_node)}"
        )
    try:
        collection = resolve_collection(spec, name_node.id)
    except QueryError as error:
        raise QueryLangError(str(error)) from error
    payload: dict = {"relationship": name_node.id}
    if len(node.args) == 2:
        if isinstance(collection, Backlinks):
            payload["where"] = [_translate_backlinks_condition(node.args[1])]
        else:
            payload["where"] = _translate_top_level(node.args[1], _collection_condition_spec(collection))
    return {"exists": payload}


def _translate_any_call(node: ast.Call, spec: ObjectTypeSpec) -> dict:
    """Translate `any(...)` -- two shapes, by what the first argument
    resolves to (see `_try_resolve_bare_collection`):

    - `any(name)` / `any(name, condition)`, `name` resolves to a registered
      `Collection`: identical to `exists(name)`/`exists(name, condition)`
      -- `{"exists": {"relationship": ..., "where": [...]}}`.
    - `any(path)` -- one argument, not a collection name: "the array has at
      least one element at all", equivalent to `len(path) > 0` -- returns
      that exact `{"column": {"length_of": ...}, "op": "gt", "value": 0}`
      comparison shape rather than a fresh `EXISTS`-over-`json_each`,
      reusing `Length`'s cheaper, already-tested rendering (see
      ROADMAP.md's own performance note on this). A valid leaf on its own,
      same as `exists(name)` is, just a different wire shape.
    - `any(path, condition)`, `path` resolves to a list-of-structs JSON
      array: new -- `{"any": {"path": [...], "where": [...]}}`.
    """
    if not 1 <= len(node.args) <= 2 or node.keywords:
        raise QueryLangError(
            f"any() takes a list or collection and, optionally, a condition: any(events), "
            f"any(events, type == 'Census'), any(e for e in events if ...) -- got: {_show(node)}"
        )
    first = node.args[0]
    if not _is_path_node(first):
        raise QueryLangError(
            f"any()'s first argument is a list or collection, such as events or attribute_list -- got: {_show(node.args[0])}"
        )
    collection = _try_resolve_bare_collection(first, spec)
    if collection is not None:
        return {"exists": _translate_collection_payload(node, collection, spec)}
    if _collection_reached_via_relationship_hop(first, spec):
        raise QueryLangError(
            f"any(...)'s first argument can't reach a collection through a "
            f"relationship hop yet -- {_show(first)} names a real "
            f"collection, just not directly on the type being queried: {_show(node)}"
        )
    if len(node.args) == 1:
        return {"column": {"length_of": _translate_column(first, spec)}, "op": "gt", "value": 0}
    segments = _translate_path(first)
    try:
        _, element_spec = resolve_any_path(spec, segments)
    except QueryError as error:
        raise QueryLangError(str(error)) from error
    where = _translate_top_level(node.args[1], element_spec)
    return {"any": {"path": list(segments), "where": where}}


def _bare_path_leaf_message(node: ast.AST, spec: ObjectTypeSpec) -> str:
    """The error for a path used on its own as a condition (`mother and
    ...`, `not birth`, `primary_name.first_name or ...`) -- Python
    truthiness isn't part of the language, so say what to write instead
    rather than dumping the AST. Three cases, by what the path names:

    - a bare relationship (`mother`, `birth`): point at `<name>.handle !=
      None`, which is exactly "the link is set" (the related row's handle
      is NULL when there's no such row);
    - a bare collection (`events`, `children`): point at `any(...)`;
    - anything else: it's a value, so it needs a comparison.
    """
    text = _show(node)
    if isinstance(node, ast.Name):
        if relationship_target(spec, node.id) is not None:
            return (
                f"{text!r} is a link from {spec.cls.__name__}, not a condition "
                f"on its own -- to test that it's set, use {text}.handle != None; "
                f"to test one of its fields, use e.g. {text}.gramps_id == ..."
            )
        if _try_resolve_bare_collection(node, spec) is not None:
            return (
                f"{text!r} is one of {spec.cls.__name__}'s collections, not a condition "
                f"on its own -- use any({text}) to test that it's non-empty, or "
                f"any(x for x in {text} if <condition on x>)"
            )
    return (
        f"{text!r} is a value, not a condition -- compare it to something, "
        f"e.g. {text} == ... or {text} != None"
    )


#: The functions an expression can call, as a user writes them.
_FUNCTION_NAMES = ("any", "len", "like", "regex", "Date", "distinct", "exists", "count")
_INTERNAL_CALLS = {"_pick", "_count", "_distinct", "_chain", "_distinct_chain"}  # see _PICK, _COUNT, _DISTINCT, _CHAIN
#: Python functions people reach for, and what to write instead.
_INSTEAD_OF = {
    "all": "not any(x for x in <list> if not <condition>)",
    "upper": "a plain comparison -- text already compares ignoring case",
    "lower": "a plain comparison -- text already compares ignoring case",
    "startswith": "like(<field>, 'Sm%')",
    "endswith": "like(<field>, '%son')",
    "contains": "'text' in <field>",
    "sum": "len(...) to count; there are no other totals",
    "min": "a comparison on each entry inside any(...)",
    "max": "a comparison on each entry inside any(...)",
    "str": "the field itself",
    "int": "the field itself",
}


def _unsupported_call(node: ast.AST) -> Optional[str]:
    """What's wrong with the first call in `node` GOQL doesn't have --
    `surname.upper()`, `sum(...)`, `f(x)` -- or `None` if there isn't one."""
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        func = sub.func
        if isinstance(func, ast.Attribute):
            instead = _INSTEAD_OF.get(func.attr)
            hint = f"; use {instead}" if instead else ""
            return (
                f"{_show(sub)} calls a method, and GOQL has none{hint} "
                f"(its functions: {', '.join(_FUNCTION_NAMES)})"
            )
        if isinstance(func, ast.Name) and func.id not in _FUNCTION_NAMES and func.id not in _INTERNAL_CALLS:
            instead = _INSTEAD_OF.get(func.id)
            hint = f"; use {instead}" if instead else ""
            return (
                f"{func.id}() isn't a GOQL function{hint} "
                f"(its functions: {', '.join(_FUNCTION_NAMES)})"
            )
    return None


def _translate_comparison_like_node(node: ast.AST, spec: ObjectTypeSpec) -> dict:
    """A single leaf: a `Compare`, or a whitelisted
    `like(...)`/`regex(...)`/`exists(...)`/`any(...)` call."""
    if isinstance(node, ast.Compare):
        return _translate_compare(node, spec)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id == "like":
            return _translate_like_call(node, spec)
        if node.func.id == "regex":
            return _translate_regex_call(node, spec)
        if node.func.id == "exists":
            return _translate_exists_call(node, spec)
        if node.func.id == "any":
            return _translate_any_call(node, spec)
    if _is_path_node(node):
        raise QueryLangError(_bare_path_leaf_message(node, spec))
    unsupported = _unsupported_call(node)
    if unsupported is not None:
        raise QueryLangError(unsupported)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("len", "count"):
        if not 1 <= len(node.args) <= 2 or node.keywords:
            # Its own message for the arguments it takes.
            (_translate_len_call if node.func.id == "len" else _translate_count_call)(node, spec)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ("len", "count", _COUNT, _CHAIN)
    ):
        raise QueryLangError(
            f"{_show(node)} is a number, not a condition -- compare it, e.g. "
            f"{_show(node)} > 0"
        )
    if isinstance(node, (ast.ListComp, ast.GeneratorExp, ast.SetComp, ast.DictComp)):
        raise QueryLangError(
            f"{_show(node)} is a list, not a condition -- wrap it: any(...) tests that "
            f"something matches, len([...]) > 0 counts"
        )
    raise QueryLangError(
        f"expected a condition, such as surname == 'Smith', any(events), "
        f"like(surname, 'Sm%') or len(children) > 2 -- got: {_show(node)}"
    )


def _translate_bool_or_leaf(node: ast.AST, spec: ObjectTypeSpec) -> dict:
    """Translate one node of a (possibly nested) boolean expression: a leaf
    comparison/`like(...)` call, or an `and`/`or`/`not` of further such nodes.

    `ast.parse` has already resolved Python's own `and`/`or`/`not`
    precedence and grouping into correctly nested `BoolOp`/`UnaryOp` nodes
    (`not` binds tighter than `and`, which binds tighter than `or`, so
    `not a and b or c` arrives as `BoolOp(Or, [BoolOp(And, [UnaryOp(Not, a),
    b]), c])`) -- this only walks whatever shape it's handed, it doesn't
    re-implement precedence itself. Any other `ast.UnaryOp` (`+a`, `~a`) has
    no case here and falls through to `_translate_comparison_like_node`,
    which rejects it with a clear error, the same as any other unrecognized
    node shape.
    """
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.Or):
            _check_condition_or(node)
        key = "and" if isinstance(node.op, ast.And) else "or"
        return {key: [_translate_bool_or_leaf(value, spec) for value in node.values]}
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return {"not": _translate_bool_or_leaf(node.operand, spec)}
    return _translate_comparison_like_node(node, spec)


def _check_condition_or(node: ast.BoolOp) -> None:
    """`or` where a condition is expected joins conditions. Between values
    (`call or first_name`) it picks one, which is a value, not a condition;
    and `call or first_name == 'John'` reads, as in Python, as `call or
    (first_name == 'John')` -- almost certainly meant as `(call or
    first_name) == 'John'`, so say so rather than fail on `call` alone."""
    values = node.values
    if _is_value_or(node):
        text = _show(node)
        raise QueryLangError(
            f"{text!r} is a value (the first of them that isn't empty), not a condition "
            f"-- compare it to something, e.g. ({text}) == ..."
        )
    last = values[-1]
    if not (
        all(_is_value_node(value) for value in values[:-1])
        and isinstance(last, ast.Compare)
        and len(last.ops) == 1
        and _is_value_node(last.left)
    ):
        return  # each part gets its own message
    picked = " or ".join(_show(value) for value in [*values[:-1], last.left])
    suggestion = f"({picked}){_show(last)[len(_show(last.left)):]}"
    first = _show(values[0])
    raise QueryLangError(
        f"{first!r} is a value, not a condition -- compare it to something, e.g. {first} == ... "
        f"or {first} != None; or, to compare the first of them that isn't empty, put them "
        f"in parentheses: {suggestion}"
    )


def _translate_top_level(node: ast.AST, spec: ObjectTypeSpec) -> List[dict]:
    """The whole expression, translated to `parse_expr`'s public shape: a
    list of nodes, implicitly AND'd together.

    A top-level `{"and": [...]}` -- i.e. any expression that doesn't use
    `or`/`not` at all, including a single bare comparison -- is unwrapped
    back into a flat list here, so the wire shape for those expressions is
    exactly what it was before `or`/`not` support existed. An expression
    that does use them produces a list containing an `{"or": [...]}"`/
    `{"not": node}` node (alongside plain leaves too, e.g. `"(a or b) and
    c"` -> `[{"or": [a, b]}, c]`), rather than changing the top-level shape
    from a list to something else.
    """
    translated = _translate_bool_or_leaf(node, spec)
    if isinstance(translated, dict) and tuple(translated) == ("and",):
        return translated["and"]
    return [translated]


# --- comprehension sugar for exists(...)/count(...) -------------------------
#
# `any(cond for x in rel)`/`len([... for x in rel if cond])` are pure syntax
# sugar for `exists(rel, cond)`/`count(rel, cond)` -- rewritten away entirely
# by `_ComprehensionDesugarer` before `_translate_top_level` ever runs, so
# every `_translate_*` function above keeps treating `exists(...)`/`count(...)`
# as the only call shapes that carry a nested condition. Nothing downstream of
# this section knows comprehension syntax was ever involved.
#
# The one piece of real work is dropping the loop variable: `where_expr`'s
# `exists`/`count` condition is parsed directly against the collection's
# target type, with no loop-variable prefix of its own (`exists(children,
# given_name == 'Steve')`, not `exists(children, c.given_name == 'Steve')`),
# so `c.given_name` has to become plain `given_name` -- `_BoundNameStripper`
# does exactly that, once per comprehension level.


class _BoundNameStripper(ast.NodeTransformer):
    """Rewrites a comprehension body so every `<bound_name>.attr` /
    `<bound_name>[i]` chain drops its `<bound_name>` root -- `c.given_name`
    becomes plain `given_name`, `c.events` becomes plain `events` (so a
    *nested* comprehension's already-desugared `exists(c.events, ...)`/
    `count(c.events, ...)` call, produced one level down, loses its `c.`
    prefix too -- this is a blind syntactic substitution, indifferent to
    what's inside, so it composes correctly across nesting levels without
    a symbol table).

    A bare reference to `bound_name` with nothing after it (`c == x`, `c in
    [...]`) becomes `self_name(c)`, the entry itself: its handle when the loop runs
    over records, an error when it runs over entries stored inside a record
    (see `query.py`'s `_self_handle`).

    Reusing the same loop-variable name at two nesting levels (`any(any(c.a
    == 1 for c in c.rel) for c in top)`) works correctly without this class
    needing to track more than one name at a time: the *inner*
    `_BoundNameStripper` runs first (`_ComprehensionDesugarer` desugars
    bottom-up) and either strips or errors on every reference to its own
    `c` within its own `elt`/`ifs`, so nothing referring to "the inner `c`"
    can survive unconsumed into the outer pass -- any `c` the outer stripper
    later encounters (e.g. in the inner-produced call's own collection-name
    argument) unambiguously belongs to the outer scope, exactly matching
    real Python's own scoping rule that a comprehension's first `for`
    clause's `iter` is evaluated in the *enclosing* scope.
    """

    def __init__(self, bound_name: str):
        self.bound_name = bound_name

    def _is_own_root(self, node: ast.AST) -> bool:
        return isinstance(node, ast.Name) and node.id == self.bound_name

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        if self._is_own_root(node.value):
            return ast.copy_location(ast.Name(id=node.attr, ctx=ast.Load()), node)
        node.value = self.visit(node.value)
        return node

    def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
        if self._is_own_root(node.value):
            raise QueryLangError(
                f"can't index the loop variable directly: {_show(node)}"
            )
        node.value = self.visit(node.value)
        return node

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if node.id == self.bound_name:
            return ast.copy_location(ast.Name(id=self_name(self.bound_name), ctx=ast.Load()), node)
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:
        # A list-carrying call (an inner loop, already desugared): only its
        # list (`f.children`) is in this loop's scope. Everything after it
        # is read against the inner list's entries, so `f.gramps_id` there
        # would silently become the *entry's* gramps_id once `f.` is
        # stripped -- reject it instead.
        if (
            isinstance(node.func, ast.Name)
            and node.func.id in _LIST_CALLS
            and node.args
        ):
            for arg in node.args[1:]:
                for inner in ast.walk(arg):
                    if self._is_own_root(inner):
                        raise QueryLangError(
                            f"'{self.bound_name}' can't be used inside an inner loop's condition "
                            f"-- it would be read from the inner loop's entries instead. Test "
                            f"'{self.bound_name}' in its own loop's condition: {_show(node)}"
                        )
            node.args[0] = self.visit(node.args[0])
            return node
        return self.generic_visit(node)

    def _reject_nested_comprehension(self, node: ast.AST) -> ast.AST:
        # By the time a condition reaches this stripper, any comprehension
        # nested inside it should already have been rewritten into an
        # `exists(...)`/`count(...)` call by `_ComprehensionDesugarer`
        # running bottom-up -- a raw comprehension surviving to this point
        # means it wasn't wrapped in a recognized `any(...)`/`len(...)`
        # form, the same "not a whitelisted shape" rejection every other
        # unrecognized node gets.
        raise QueryLangError(
            f"comprehension must be wrapped in any(...) or len([...]): {_show(node)}"
        )

    visit_GeneratorExp = _reject_nested_comprehension
    visit_ListComp = _reject_nested_comprehension
    visit_SetComp = _reject_nested_comprehension
    visit_DictComp = _reject_nested_comprehension


def _comprehension_generator(comp: Union[ast.GeneratorExp, ast.ListComp], call: ast.Call) -> ast.comprehension:
    """Validate and return the single `for x in rel` clause of a
    comprehension being desugared -- `call` is only used for error messages
    (the original `any(...)`/`len(...)` call, more useful to a caller than
    the comprehension fragment alone).

    One loop variable, bound to a plain name (not a tuple-unpack), going
    over a path -- whatever `any(path, ...)`/`len(path)` take written by
    hand: a collection (`children`), a list on the record or reached
    through relationships, objects and indexes
    (`father.primary_name.surname_list`, `children[0].attribute_list`), or
    a list off an enclosing comprehension's loop variable
    (`c.primary_name.surname_list`). The call form checks the path.
    """
    if len(comp.generators) != 1:
        raise QueryLangError(
            f"{_show(call)}: only any(...), len([...]) and len(distinct([...])) can have "
            f"more than one 'for' so far"
        )
    generator = comp.generators[0]
    if generator.is_async:
        raise QueryLangError(f"async comprehensions aren't supported: {_show(call)}")
    if not isinstance(generator.target, ast.Name):
        raise QueryLangError(
            f"comprehension's loop variable must be a plain name: {_show(call)}"
        )
    iter_node = generator.iter
    if not _is_path_node(iter_node):
        raise QueryLangError(
            f"for ... in {_show(iter_node)}: a loop goes over a collection (events) or a list "
            f"(attribute_list, father.primary_name.surname_list, or e.attribute_list in a loop "
            f"over e)"
        )
    return generator


def _and_together(parts: List[ast.expr]) -> ast.expr:
    return parts[0] if len(parts) == 1 else ast.BoolOp(op=ast.And(), values=parts)


def _any_condition(comp: ast.GeneratorExp, bound_name: str) -> Union[ast.expr, None]:
    """`any(...)`'s condition: `elt` *is* the boolean predicate (unlike
    `len([...])`'s `elt`, which only ever projects), ANDed with any `if`
    clauses on the generator itself -- `any(x.a == 1 for x in rel if x.b ==
    2)` means the same as `any(x.a == 1 and x.b == 2 for x in rel)`. A bare
    `elt` that's just the loop variable itself (`any(x for x in rel if
    x.b == 2)`) carries no predicate of its own -- the condition is then
    whatever the `if` clauses provide alone (or `None`, "no condition at
    all", if there aren't any either -- `any(x for x in rel)` is just
    `exists(rel)`).
    """
    stripper = _BoundNameStripper(bound_name)
    parts = []
    if not (isinstance(comp.elt, ast.Name) and comp.elt.id == bound_name):
        parts.append(stripper.visit(comp.elt))
    parts.extend(stripper.visit(if_node) for if_node in comp.generators[0].ifs)
    return _and_together(parts) if parts else None


def _len_condition(comp: ast.ListComp, bound_name: str) -> Union[ast.expr, None]:
    """`len([...])`'s condition: unlike `any(...)`, `elt` here only ever
    *projects* what gets collected (traditionally into the list being
    measured), so it carries no predicate -- `len([x for x in rel if
    x.a == 1])` counts by its `if` clause alone. `elt` itself is required to
    be trivial (the loop variable, or a plain literal like `1`) so nothing
    meaningful is silently thrown away by ignoring it; anything else is
    rejected rather than guessed at.
    """
    elt = comp.elt
    if not (
        (isinstance(elt, ast.Name) and elt.id == bound_name)
        or isinstance(elt, ast.Constant)
    ):
        raise QueryLangError(
            "len([...])'s projection must be the loop variable or a plain "
            f"literal (e.g. 'len([1 for x in rel if ...])'): {_show(elt)}"
        )
    stripper = _BoundNameStripper(bound_name)
    ifs = [stripper.visit(if_node) for if_node in comp.generators[0].ifs]
    return _and_together(ifs) if ifs else None


def _len_ifs(comp: ast.ListComp, bound_name: str) -> ast.expr:
    """A projected `len([x.f for x in rel if ...])`'s `if` clauses, loop
    variable stripped and ANDed (a `None` constant when there are none)."""
    stripper = _BoundNameStripper(bound_name)
    ifs = [stripper.visit(if_node) for if_node in comp.generators[0].ifs]
    return _and_together(ifs) if ifs else ast.Constant(value=None)


def _count_projection(elt: ast.expr, bound_name: str) -> Optional[ast.expr]:
    """What `len([...])`/`distinct([...])` collects from each entry: `None`
    for the entry itself (`[f for f in ...]`, or a plain literal, the
    traditional `len([1 for ...])`), else the path after the loop variable
    (`f.father` -> `father`)."""
    if (isinstance(elt, ast.Name) and elt.id == bound_name) or isinstance(elt, ast.Constant):
        return None
    root = elt
    while isinstance(root, ast.Attribute):
        root = root.value
    if isinstance(root, ast.Subscript):
        raise QueryLangError(
            f"{_show(elt)}: a field to count can't go through an index ([0]) yet -- "
            f"count a field without one, e.g. [n.surname for n in ...]"
        )
    if not (isinstance(root, ast.Name) and root.id == bound_name and root is not elt):
        raise QueryLangError(
            f"{_show(elt)}: a list to count collects the loop variable or a field of it, "
            f"e.g. [f.father for f in parent_families]"
        )
    return _BoundNameStripper(bound_name).visit(elt)


#: Internal call names `_ComprehensionDesugarer` rewrites into: a counted
#: list of fields (`_count(rel, cond or None, field, distinct)`, from
#: `len([x.f for x in rel if c])` or `len(distinct([...]))`), and a
#: `distinct([...])` not (yet) inside `len(...)`.
_COUNT = "_count"
_DISTINCT = "_distinct"
#: A count over several `for`s in a row: `_chain(first_list, [later list
#: names], [each level's condition or None], field or None, distinct)`
#: (from `len([...])`/`len(distinct([...]))`), and a `distinct([...])` with
#: several `for`s not (yet) inside `len(...)`.
_CHAIN = "_chain"
_DISTINCT_CHAIN = "_distinct_chain"


def _is_internal_call(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name


def _projected_count_call(
    iter_node: ast.expr, condition: ast.expr, projection: ast.expr, distinct: bool
) -> ast.Call:
    return ast.Call(
        func=ast.Name(id=_COUNT, ctx=ast.Load()),
        args=[iter_node, condition, projection, ast.Constant(value=distinct)],
        keywords=[],
    )


def _distinct_call(node: ast.Call) -> ast.Call:
    """`distinct([x.f for x in rel if c])` -> `_distinct(rel, c or None,
    f)`, for an enclosing `len(...)` to turn into a distinct count."""
    if len(node.args) != 1 or node.keywords or not isinstance(node.args[0], ast.ListComp):
        raise QueryLangError(
            "distinct(...) takes one list, e.g. distinct([f.father for f in parent_families])"
        )
    comp = node.args[0]
    generator = _comprehension_generator(comp, node)
    projection = _count_projection(comp.elt, generator.target.id)
    if projection is None:
        raise QueryLangError(
            "distinct([...]) needs a field to compare, e.g. "
            "distinct([f.father for f in parent_families])"
        )
    return ast.Call(
        func=ast.Name(id=_DISTINCT, ctx=ast.Load()),
        args=[generator.iter, _len_ifs(comp, generator.target.id), projection],
        keywords=[],
    )


def _make_call(name: str, iter_node: ast.expr, condition: Union[ast.expr, None]) -> ast.Call:
    args = [iter_node] if condition is None else [iter_node, condition]
    return ast.Call(func=ast.Name(id=name, ctx=ast.Load()), args=args, keywords=[])


#: What `_ComprehensionDesugarer` rewrites `[x.f for x in rel if c][n]` into:
#: `_pick(rel, c or None, n, f or None)`, read back by `_pick_root`.
_PICK = "_pick"

#: Calls whose first argument is a list and whose other arguments are read
#: against that list's entries -- see `_BoundNameStripper.visit_Call`.
_LIST_CALLS = frozenset(
    {"any", "len", "exists", "count", _COUNT, _DISTINCT, _PICK, _CHAIN, _DISTINCT_CHAIN}
)


def _chain_call(comp: ast.ListComp, call: ast.Call, name: str, distinct: bool) -> ast.Call:
    """`len([c.f for f in A if p for c in f.B if q])` -> `_chain(A, ['B'],
    [p, q], f, distinct)`, each `if` stripped of its own loop variable."""
    generators = comp.generators
    targets: List[str] = []
    conditions: List[ast.expr] = []
    for index, generator in enumerate(generators):
        if generator.is_async or not isinstance(generator.target, ast.Name):
            raise QueryLangError(f"a loop variable must be a plain name: {_show(call)}")
        if index == 0:
            iter_node = generator.iter
            if not (
                isinstance(iter_node, ast.Name)
                or (isinstance(iter_node, ast.Attribute) and isinstance(iter_node.value, ast.Name))
            ):
                raise QueryLangError(
                    f"for ... in {_show(iter_node)}: with several 'for's, the first goes over a "
                    f"collection, e.g. parent_families"
                )
        elif not (
            isinstance(generator.iter, ast.Attribute)
            and isinstance(generator.iter.value, ast.Name)
            and generator.iter.value.id == targets[-1]
        ):
            raise QueryLangError(
                f"{_show(call)}: each 'for' after the first goes over a list of the loop "
                f"variable just before it, e.g. len([c for f in parent_families for c in f.children])"
            )
        own = generator.target.id
        earlier = set(targets) - {own}
        for if_node in generator.ifs:
            for inner in ast.walk(if_node):
                if isinstance(inner, ast.Name) and inner.id in earlier:
                    raise QueryLangError(
                        f"'{inner.id}' can't be used in a later 'for''s condition -- it would be "
                        f"read from that loop's entries instead. Test '{inner.id}' right after "
                        f"its own 'for': {_show(call)}"
                    )
        stripper = _BoundNameStripper(own)
        ifs = [stripper.visit(if_node) for if_node in generator.ifs]
        conditions.append(_and_together(ifs) if ifs else ast.Constant(value=None))
        targets.append(own)
    projection = _count_projection(comp.elt, targets[-1])
    if name == _DISTINCT_CHAIN and projection is None:
        raise QueryLangError(
            "distinct([...]) needs a field to compare, e.g. "
            "distinct([c.handle for f in parent_families for c in f.children])"
        )
    return ast.Call(
        func=ast.Name(id=name, ctx=ast.Load()),
        args=[
            generators[0].iter,
            ast.List(elts=[ast.Constant(value=g.iter.attr) for g in generators[1:]], ctx=ast.Load()),  # type: ignore[attr-defined]
            ast.List(elts=conditions, ctx=ast.Load()),
            ast.Constant(value=None) if projection is None else projection,
            ast.Constant(value=distinct),
        ],
        keywords=[],
    )


def _translate_chain_count(call: ast.Call, spec: ObjectTypeSpec) -> dict:
    """`_chain(...)` (see `_chain_call`) -> `{"count_of": {"chain":
    [{"relationship": ..., "where": [...]}, ...], "project": ...,
    "distinct": ...}}`. Every list must be a plain collection of records."""
    first, names, conditions, projection, distinct = call.args
    if not isinstance(first, ast.Name):
        raise QueryLangError(
            f"for ... in {_show(first)}: with several 'for's, the first goes over a "
            f"collection of the record, e.g. parent_families"
        )
    chain = []
    level_spec = spec
    for name, condition in zip(
        [first.id] + [n.value for n in names.elts],  # type: ignore[attr-defined]
        conditions.elts,  # type: ignore[attr-defined]
    ):
        collection = _try_resolve_bare_collection(ast.Name(id=name, ctx=ast.Load()), level_spec)
        if (
            not isinstance(collection, Collection)
            or collection.self_link_field
            or collection.referrers
            or collection.backlink_class
        ):
            raise QueryLangError(
                f"for ... in {name}: with several 'for's, each goes over a collection of records "
                f"(parent_families, children, events, ...)"
            )
        level: dict = {"relationship": name}
        if not (isinstance(condition, ast.Constant) and condition.value is None):
            level["where"] = _translate_top_level(condition, collection.target)
        chain.append(level)
        level_spec = collection.target
    payload: dict = {"chain": chain}
    if not (isinstance(projection, ast.Constant) and projection.value is None):
        payload["project"] = _translate_path(projection)
        payload["distinct"] = distinct.value  # type: ignore[attr-defined]
    return {"count_of": payload}


def _pick_projection(elt: ast.expr, bound_name: str) -> Optional[ast.expr]:
    """What a picked comprehension reads from the entry: `None` for the
    entry itself (`[a for a in ...]`), else the path after the loop
    variable (`a.value` -> `value`)."""
    if isinstance(elt, ast.Name) and elt.id == bound_name:
        return None
    root = elt
    while isinstance(root, (ast.Attribute, ast.Subscript)):
        root = root.value
    if not (isinstance(root, ast.Name) and root.id == bound_name) or isinstance(elt, ast.Subscript) and elt.value is root:
        raise QueryLangError(
            f"a list comprehension taken by index must collect the loop variable "
            f"or a field of it (e.g. '[a.value for a in attribute_list if ...][0]'): "
            f"{_show(elt)}"
        )
    return _BoundNameStripper(bound_name).visit(elt)


def _nest_any_generators(comp: ast.GeneratorExp, call: ast.Call) -> ast.Call:
    """`any(E for f in A if p for c in f.B if q)` -> `any(any(E for c in
    f.B if q) for f in A if p)`: one nested `any(...)` per `for`, each `if`
    staying with its own `for`. Each `for` after the first goes over a
    list of the loop variable just before it (`f.B`, `f.father.B`); the first `for` and
    everything else are checked as usual once the nested form is desugared.
    """
    generators = comp.generators
    for outer, inner in zip(generators, generators[1:]):
        root = inner.iter
        while isinstance(root, (ast.Attribute, ast.Subscript)):
            root = root.value
        if not (
            isinstance(outer.target, ast.Name)
            and isinstance(inner.iter, (ast.Attribute, ast.Subscript))
            and isinstance(root, ast.Name)
            and root.id == outer.target.id
        ):
            raise QueryLangError(
                f"{_show(call)}: each 'for' after the first goes over a list of the loop "
                f"variable just before it, e.g. any(... for f in parent_families for c in f.children)"
            )
    nested: ast.expr = ast.GeneratorExp(elt=comp.elt, generators=[generators[-1]])
    for generator in reversed(generators[:-1]):
        inner_call = ast.Call(func=ast.Name(id="any", ctx=ast.Load()), args=[nested], keywords=[])
        nested = ast.GeneratorExp(elt=inner_call, generators=[generator])
    return ast.Call(func=ast.Name(id="any", ctx=ast.Load()), args=[nested], keywords=[])


class _ComprehensionDesugarer(ast.NodeTransformer):
    """Rewrites `any(cond for x in rel [if ...])` into `any(rel, cond)`,
    and `len([... for x in rel if ...])` into `len(rel, ...)`, run once
    over the whole tree before `_translate_top_level` -- see this section's
    module-level comment above.

    The desugar target is `any`/`len`, not `exists`/`count` -- `rel` isn't
    always a registered collection (`c.given_name`-style comprehensions over
    `alternate_names`/`father.attribute_list`, a plain intra-record JSON
    array, are just as legal a comprehension as one over `children`), and
    only `any`/`len`'s own dispatch (`_translate_any_call`/
    `_translate_len_call`) understands both shapes; `exists`/`count` only
    ever understood collections, so targeting them here would silently
    break every non-collection comprehension.

    Runs bottom-up (`generic_visit` before inspecting the current node), so
    a comprehension nested inside another gets desugared first -- by the
    time the outer level's own condition is stripped of its loop variable
    (`_BoundNameStripper`), any inner `any(...)`/`len(...)` call already
    sitting in it gets its own loop-variable prefix (`c.events` ->
    `events`) stripped along with everything else, with no special-casing
    needed for "this child happens to be a call I generated a moment ago."
    """

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        if not isinstance(node.func, ast.Name) or node.keywords:
            return node
        name = node.func.id
        if name == "any" and len(node.args) == 1 and isinstance(node.args[0], ast.GeneratorExp):
            comp = node.args[0]
            if len(comp.generators) > 1:
                return self.visit(ast.copy_location(_nest_any_generators(comp, node), node))
            generator = _comprehension_generator(comp, node)
            condition = _any_condition(comp, generator.target.id)
            return ast.copy_location(_make_call("any", generator.iter, condition), node)
        if (
            name == "distinct"
            and len(node.args) == 1
            and isinstance(node.args[0], ast.ListComp)
            and len(node.args[0].generators) > 1
        ):
            return ast.copy_location(_chain_call(node.args[0], node, _DISTINCT_CHAIN, True), node)
        if name == "distinct":
            return ast.copy_location(_distinct_call(node), node)
        if name == "len" and len(node.args) == 1 and _is_internal_call(node.args[0], _DISTINCT_CHAIN):
            node.args[0].func.id = _CHAIN  # type: ignore[attr-defined]
            return ast.copy_location(node.args[0], node)
        if (
            name == "len"
            and len(node.args) == 1
            and isinstance(node.args[0], ast.ListComp)
            and len(node.args[0].generators) > 1
        ):
            return ast.copy_location(_chain_call(node.args[0], node, _CHAIN, False), node)
        if name == "len" and len(node.args) == 1 and _is_internal_call(node.args[0], _DISTINCT):
            inner = node.args[0]
            return ast.copy_location(_projected_count_call(*inner.args, distinct=True), node)  # type: ignore[attr-defined]
        if name == "len" and len(node.args) == 1 and isinstance(node.args[0], ast.ListComp):
            comp = node.args[0]
            generator = _comprehension_generator(comp, node)
            projection = _count_projection(comp.elt, generator.target.id)
            if projection is not None:
                condition = _len_ifs(comp, generator.target.id)
                return ast.copy_location(
                    _projected_count_call(generator.iter, condition, projection, distinct=False),
                    node,
                )
            condition = _len_condition(comp, generator.target.id)
            return ast.copy_location(_make_call("len", generator.iter, condition), node)
        # `any(...)`/`len(...)` on anything other than a real comprehension
        # isn't this sugar's business -- it's the unified any()/len() form
        # (`any(name_or_path[, condition])`/`len(name_or_path[, condition])`,
        # see `_translate_any_call`/`_translate_len_call`), a different,
        # unambiguous AST shape (see ROADMAP.md's naming note above
        # `_ComprehensionDesugarer`). Left untouched here; `_translate_any_
        # call`/`_translate_len_call` reject it later if it doesn't turn out
        # to be a real argument shape either.
        return node

    def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
        """`[x.f for x in rel if cond][n]` -> `_pick(rel, cond, n, f)`: the
        n-th matching entry, read on by whatever path follows (see
        `_translate_pick`)."""
        self.generic_visit(node)
        if not isinstance(node.value, ast.ListComp):
            return node
        index = node.slice
        if not (
            isinstance(index, ast.Constant)
            and isinstance(index.value, int)
            and not isinstance(index.value, bool)
        ):
            raise QueryLangError(
                f"an index is a number from 0 (counting from the end isn't supported), "
                f"e.g. [...][0]: {_show(node)}"
            )
        comp = node.value
        generator = _comprehension_generator(comp, node)
        bound = generator.target.id
        projection = _pick_projection(comp.elt, bound)
        stripper = _BoundNameStripper(bound)
        ifs = [stripper.visit(if_node) for if_node in generator.ifs]
        none = ast.Constant(value=None)
        call = ast.Call(
            func=ast.Name(id=_PICK, ctx=ast.Load()),
            args=[
                generator.iter,
                _and_together(ifs) if ifs else none,
                ast.Constant(value=index.value),
                projection if projection is not None else none,
            ],
            keywords=[],
        )
        return ast.copy_location(call, node)


#: The name an expression uses for caller-supplied values: `Env.NAME`, read
#: from the `env` mapping passed to `parse_expr`/`compile_expr` (and their
#: `_for_spec` variants). Capitalized like `Person.MALE` -- no Gramps field
#: starts with a capital letter, so `Env.NAME` can never be a path.
ENV_NAME = "Env"

EnvValue = Union[str, int, float, bool, None, Sequence[Union[str, int, float, bool, None]]]


class _EnvList(ast.List):
    """A list substituted from `Env` -- unlike a literal `[]`, an empty one
    is legal (`handle in Env.BOOKMARKS` with no bookmarks matches nothing),
    see `_translate_compare`. `env_name` names it in error messages."""

    env_name: str = ""


class _EnvConstant(ast.Constant):
    """A single value substituted from `Env`; `env_name` names it in error
    messages."""

    env_name: str = ""


def _env_list_misused(node: ast.AST) -> QueryLangError:
    if isinstance(node, _FunctionList):
        return _function_list_misused(node)
    name = f"{ENV_NAME}.{node.env_name}"  # type: ignore[attr-defined]
    return QueryLangError(f"{name} is a list; use it with 'in', e.g. handle in {name}")


def _env_scalar_node(name: str, value: Any) -> ast.Constant:
    if value is not None and not isinstance(value, (str, int, float, bool)):
        raise QueryLangError(
            f"{ENV_NAME}.{name} must be a string, number, boolean, None or a list of those, "
            f"got {type(value).__name__}"
        )
    node = _EnvConstant(value=value)
    node.env_name = name
    return node


class _EnvSubstituter(ast.NodeTransformer):
    """Replaces every `Env.NAME` with its value from `env`, as the literal
    it would have been written as (`ast.Constant`, or `_EnvList` for a
    list), before any other translation -- so an `Env` value works
    everywhere a literal does (comparisons either way round, `in [...]`,
    substring tests, `like`/`regex` patterns, inside `any(...)`), and is
    bound as a SQL parameter like any other literal, never spliced into
    SQL text."""

    def __init__(self, env: Optional[Mapping[str, EnvValue]]):
        self.env = env

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        if not (isinstance(node.value, ast.Name) and node.value.id == ENV_NAME):
            return self.generic_visit(node)
        name = node.attr
        if self.env is None or name not in self.env:
            if not self.env:
                raise QueryLangError(
                    f"unknown {ENV_NAME} value {ENV_NAME}.{name}: no {ENV_NAME} values were "
                    f"passed in with this query"
                )
            known = ", ".join(f"{ENV_NAME}.{n}" for n in sorted(self.env))
            raise QueryLangError(
                f"unknown {ENV_NAME} value {ENV_NAME}.{name}"
                f"{_did_you_mean(f'{ENV_NAME}.{name}', [f'{ENV_NAME}.{n}' for n in self.env])} "
                f"(passed in: {known})"
            )
        value = self.env[name]
        if isinstance(value, (list, tuple)):
            env_list = _EnvList(elts=[_env_scalar_node(name, v) for v in value], ctx=ast.Load())
            env_list.env_name = name
            return ast.copy_location(env_list, node)
        return ast.copy_location(_env_scalar_node(name, value), node)

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if node.id == ENV_NAME:
            raise QueryLangError(f"{ENV_NAME} needs a name after it, e.g. {ENV_NAME}.HOME_PERSON")
        return node


def _substitute_env(node: ast.AST, env: Optional[Mapping[str, EnvValue]]) -> ast.AST:
    return ast.fix_missing_locations(_EnvSubstituter(env).visit(node))


# --- caller-supplied functions: ancestors(gramps_id='I0001') -----------------
#
# See functions.py. A call is checked against its declaration, run once, and
# replaced by an `_EnvList` of the handles it returned -- the same literal an
# `Env` list becomes -- before any other translation, so it works everywhere
# `in [...]` does, in SQL and the evaluator alike.

#: An example Gramps ID for each kind of record, for error messages.
_EXAMPLE_IDS = {
    "Person": "I0001", "Family": "F0001", "Event": "E0001", "Place": "P0001",
    "Source": "S0001", "Citation": "C0001", "Repository": "R0001", "Media": "O0001",
    "Note": "N0001",
}

class _Required:
    def __repr__(self) -> str:
        return "REQUIRED"


#: A `Param` default meaning the argument must be given (`functions.REQUIRED`).
_REQUIRED: Any = _Required()

#: The starting record's two names: one of them, by name, in every call.
_START_NAMES = ("gramps_id", "handle")


def _plural(kind: str) -> str:
    """`people` for `Person`, `places` for `Place`."""
    return {"Person": "people", "Family": "families", "Media": "media"}.get(kind, kind.lower() + "s")


class _FunctionList(_EnvList):
    """A caller-supplied function's result, substituted for its call (see
    `_FunctionSubstituter`). `function` and `returns` name it and the kind
    of record it returns, for error messages; `_show` quotes the call."""

    function: str = ""
    returns: str = ""
    #: Used with a plain `in` that no `not` reaches (`_mark_stored_lists`),
    #: so a link can be compared as stored -- see `query.stored_handle_ref`.
    stored: bool = False


def _function_list_misused(node: ast.AST) -> QueryLangError:
    call = _show(node)
    return QueryLangError(
        f"{node.function}() gives a list of {_plural(node.returns)}; use it with 'in', "  # type: ignore[attr-defined]
        f"e.g. handle in {call}"
    )


def _path_names() -> set:
    """Every name a path can start with, in any namespace: columns,
    relationships, collections and top-level JSON fields."""
    names = {"referrer", "backlinks", ENV_NAME}
    for spec in _NAMES.values():
        names |= set(spec.columns)
        names |= set(_RELATIONSHIPS.get(spec.table, {}))
        names |= set(_COLLECTIONS.get(spec.table, {}))
        names |= set(_schema_properties(spec.cls.get_schema()))
    return names


def _link_names() -> set:
    """The names that are only ever a link to one record (`father`,
    `enclosed_by`, Event's `place`), never a plain field or list: each
    use of one, in any namespace, is the link or the handle it's stored as.
    A function may share such a name (`enclosed_by(gramps_id='P0001')`,
    every place inside, beside the `enclosed_by` link, the one directly
    above), since a call and a path never look alike -- except after `in`,
    which `_check_uncalled_functions` refuses."""
    links: Dict[str, set] = {}
    for spec in _NAMES.values():
        for name in _RELATIONSHIPS.get(spec.table, {}):
            links.setdefault(name, set()).add(spec.table)
    names = set()
    for name, tables in links.items():
        if name in ("referrer", "backlinks", ENV_NAME):
            continue
        if all(
            spec.table in tables or (
                name not in spec.columns
                and name not in _schema_properties(spec.cls.get_schema())
            )
            for spec in _NAMES.values()
        ) and not any(name in _COLLECTIONS.get(spec.table, {}) for spec in _NAMES.values()):
            names.add(name)
    return names


def check_function_declaration(function: Any) -> None:
    """Refuses a `QueryFunction` that would make GOQL ambiguous: a name that
    is already a GOQL function or a field or list (`gramps_id`, `children`),
    a kind of record GOQL doesn't know, or a parameter declared twice. A
    link's name is allowed (see `_link_names`). A programming error, so
    `ValueError`."""
    name = function.name
    if not isinstance(name, str) or not name.isidentifier() or name.startswith("_") or keyword.iskeyword(name):
        raise ValueError(f"QueryFunction name {name!r}: not a plain name")
    if name in _FUNCTION_NAMES or name in _INTERNAL_CALLS or name in _INSTEAD_OF:
        raise ValueError(f"QueryFunction name {name!r} is already a GOQL function name")
    if name in _path_names() and name not in _link_names():
        raise ValueError(
            f"QueryFunction name {name!r} is already a field, link or list name in GOQL; "
            f"a function by that name would make {name} mean two things"
        )
    for kind, what in ((function.start, "start"), (function.returns, "returns")):
        if kind not in _NAMESPACES or kind != kind.capitalize():
            raise ValueError(f"QueryFunction {name!r}: {what} {kind!r} isn't a kind of record, such as 'Person'")
    if "gramps_id" not in _NAMESPACES[function.start].columns:
        raise ValueError(f"QueryFunction {name!r}: a {function.start} has no gramps_id to start from")
    params = [param.name for param in function.params]
    if len(set(params)) != len(params):
        raise ValueError(f"QueryFunction {name!r}: a parameter is declared twice: {params}")
    max_start = getattr(function, "max_start", 1)
    if not isinstance(max_start, int) or isinstance(max_start, bool) or max_start < 1:
        raise ValueError(f"QueryFunction {name!r}: max_start must be a whole number, at least 1, not {max_start!r}")


def _function_map(functions: Iterable[Any]) -> Dict[str, Any]:
    by_name: Dict[str, Any] = {}
    for function in functions:
        if function.name in by_name:
            raise ValueError(f"two QueryFunctions are named {function.name!r}")
        by_name[function.name] = function
    return by_name


def _argument_value(function: Any, name: str, node: ast.AST, example: str) -> Any:
    """The value written for argument `name`: a literal or an `Env` value,
    never a path read from each record."""
    if isinstance(node, _EnvList):
        raise QueryLangError(f"{function.name}()'s {name} is one value, not a list: {_show(node)}")
    if isinstance(node, ast.Constant):
        return node.value
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, (int, float))
        and not isinstance(node.operand.value, bool)
    ):
        return -node.operand.value
    if _is_path_node(node) or isinstance(node, ast.Name):
        raise QueryLangError(
            f"{function.name}()'s {name} must be written out, e.g. {example}, "
            f"not taken from each record -- the call runs once, before the query"
        )
    raise QueryLangError(f"{function.name}()'s {name} must be a value, e.g. {example}: got {_show(node)}")


def _call_arguments(function: Any, node: ast.Call) -> Dict[str, Any]:
    """`node`'s arguments, checked against `function`'s declaration, with
    defaults filled in: what `function.call` gets."""
    fname = function.name
    example_id = _EXAMPLE_IDS.get(function.start, "X0001")
    start_example = f"{fname}(gramps_id='{example_id}')"
    if node.args:
        raise QueryLangError(f"{fname}() takes its arguments by name, e.g. {start_example}")
    params = {param.name: param for param in function.params}
    takes = ", ".join(["gramps_id or handle", *params])
    arguments: Dict[str, Any] = {}
    for kw in node.keywords:
        if kw.arg is None:
            raise QueryLangError(f"{fname}() takes its arguments by name, e.g. {start_example}")
        if kw.arg in _START_NAMES:
            arguments[kw.arg] = _start_value(function, kw.arg, kw.value, example_id)
            continue
        param = params.get(kw.arg)
        if param is None:
            names = [*_START_NAMES, *params]
            close = [name for name in names if _abbreviates(kw.arg, name)] or difflib.get_close_matches(
                kw.arg, names, n=1, cutoff=0.6
            )
            hint = f"; did you mean {close[0]}?" if close else ""
            raise QueryLangError(f"{fname}() has no argument {kw.arg}{hint} (takes: {takes})")
        sample = param.default if param.default is not _REQUIRED else (param.min if param.min is not None else 1)
        example = f"{param.name}={sample!r}" if param.type is not str else f"{param.name}='...'"
        value = _argument_value(function, kw.arg, kw.value, example)
        arguments[kw.arg] = _checked_param(function, param, value)
    starts = [name for name in _START_NAMES if name in arguments]
    if not starts:
        raise QueryLangError(
            f"{fname}() needs a {function.start.lower()}: {start_example}, or {fname}(handle=...)"
        )
    if len(starts) > 1:
        raise QueryLangError(f"{fname}() takes gramps_id or handle, not both")
    for param in function.params:
        if param.name not in arguments:
            if param.default is _REQUIRED:
                raise QueryLangError(f"{fname}() needs {param.name}=... (takes: {takes})")
            arguments[param.name] = param.default
    return arguments


def _start_value(function: Any, name: str, node: ast.AST, example_id: str) -> Any:
    """What `gramps_id=`/`handle=` name: one string, or -- for a function
    declared with `max_start` above 1 -- a tuple of the distinct strings,
    sorted, so the same people written in another order (or twice) are the
    same call. Such a function always gets a tuple, even for one record; an
    empty `Env` list gives an empty tuple (the call then answers nothing
    without running)."""
    fname = function.name
    max_start = getattr(function, "max_start", 1)
    many = max_start > 1
    if name == "gramps_id":
        example = f"gramps_id='{example_id}'"
        list_example = f"gramps_id=['{example_id}', '{example_id[0]}{int(example_id[1:]) + 1:04d}']"
    else:
        example = "handle=Env.HOME_PERSON"
        list_example = "handle=Env.PEOPLE"
    if isinstance(node, ast.List):
        if not many:
            raise QueryLangError(f"{fname}()'s {name} is one value, not a list: {_show(node)}")
        if not node.elts and not isinstance(node, _EnvList):
            raise QueryLangError(f"{fname}()'s {name}=[] names no {function.start.lower()}; e.g. {list_example}")
        values = []
        for elt in node.elts:
            if not isinstance(elt, ast.Constant) or not isinstance(elt.value, str):
                raise QueryLangError(f"{fname}()'s {name} is text or a list of text, e.g. {list_example}")
            values.append(elt.value)
        distinct = tuple(sorted(set(values)))
        if len(distinct) > max_start:
            raise QueryLangError(
                f"{fname}() starts from at most {max_start:,} {_plural(function.start)} at once; "
                f"{name} names {len(distinct):,}"
            )
        return distinct
    value = _argument_value(function, name, node, example)
    if not isinstance(value, str):
        also = f", or a list, e.g. {list_example}" if many else ""
        raise QueryLangError(f"{fname}()'s {name} is text, e.g. {example}{also}")
    return (value,) if many else value


def _abbreviates(short: str, name: str) -> bool:
    """`gens` for `generations`: the same first letter, then the rest of
    `short`'s letters in order."""
    if not short or short[0] != name[0]:
        return False
    letters = iter(name)
    return all(letter in letters for letter in short)


def _checked_param(function: Any, param: Any, value: Any) -> Any:
    fname = function.name
    if param.type is bool:
        if not isinstance(value, bool):
            raise QueryLangError(f"{fname}()'s {param.name} is True or False, got {value!r}")
        return value
    if param.type is int:
        if not isinstance(value, int) or isinstance(value, bool):
            raise QueryLangError(f"{fname}()'s {param.name} is a whole number, got {value!r}")
        low, high = param.min, param.max
        if (low is not None and value < low) or (high is not None and value > high):
            if low is not None and high is not None:
                bounds = f"{low} to {high}"
            elif low is not None:
                bounds = f"at least {low}"
            else:
                bounds = f"at most {high}"
            raise QueryLangError(f"{fname}()'s {param.name} is {bounds}, got {value}")
        return value
    if not isinstance(value, str):
        raise QueryLangError(f"{fname}()'s {param.name} is text, got {value!r}")
    return value


class _FunctionSubstituter(ast.NodeTransformer):
    """Replaces each call of a caller-supplied function with the list of
    handles it returns (an `_FunctionList`), after checking its arguments;
    a call with the same arguments runs once per parse. Runs after `Env`
    substitution, so `handle=Env.HOME_PERSON` arrives as a plain string."""

    def __init__(self, functions: Dict[str, Any]):
        self.functions = functions
        self.results: Dict[Tuple[Any, ...], List[str]] = {}

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        if not isinstance(node.func, ast.Name):
            return node
        name = node.func.id
        function = self.functions.get(name)
        if function is None:
            if name not in _FUNCTION_NAMES and name not in _INTERNAL_CALLS and name not in _INSTEAD_OF:
                close = difflib.get_close_matches(name, list(self.functions), n=1, cutoff=0.75)
                if close:
                    raise QueryLangError(f"unknown function {name}(); did you mean {close[0]}()?")
            return node
        arguments = _call_arguments(function, node)
        key = (name, *sorted(arguments.items()))
        if key not in self.results:
            if any(arguments.get(start) == () for start in _START_NAMES):
                # an empty Env list: no one to start from, so nothing to run
                self.results[key] = []
        if key not in self.results:
            handles = list(function.call(**arguments))
            for handle in handles:
                if not isinstance(handle, str):
                    raise TypeError(f"{name}() returned {handle!r}, not a handle")
            self.results[key] = handles
        result = _FunctionList(elts=[ast.Constant(value=h) for h in self.results[key]], ctx=ast.Load())
        result.function = name
        result.returns = function.returns
        result.env_name = name
        return ast.copy_location(result, node)


def _check_function_lists(node: ast.AST) -> None:
    """A function's list is only ever used after `in`/`not in`; anywhere
    else -- `len(...)` of it, a loop over it, `==` -- is refused, saying
    what to write instead."""
    allowed = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Compare):
            for op, right in zip(sub.ops, sub.comparators):
                if isinstance(op, (ast.In, ast.NotIn)) and isinstance(right, _FunctionList):
                    allowed.add(id(right))
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id in ("len", "count"):
            for arg in sub.args[:1]:
                if isinstance(arg, _FunctionList):
                    raise QueryLangError(
                        f"{_show(sub)} is one number for the whole query, not one for each record "
                        f"-- use {_show(arg)} with 'in', e.g. handle in {_show(arg)}"
                    )
        if isinstance(sub, _FunctionList) and id(sub) not in allowed:
            raise _function_list_misused(sub)


def _substitute(
    node: ast.AST, env: Optional[Mapping[str, EnvValue]], functions: Iterable[Any] = ()
) -> ast.AST:
    """`Env.NAME` values, then caller-supplied functions' results, put in
    place before any other translation."""
    node = _substitute_env(node, env)
    by_name = _function_map(functions)
    if by_name:
        _check_uncalled_functions(node, by_name)
        node = ast.fix_missing_locations(_FunctionSubstituter(by_name).visit(node))
        _check_function_lists(node)
        _mark_stored_lists(node)
    return node


def _check_uncalled_functions(node: ast.AST, by_name: Mapping[str, Any]) -> None:
    """Refuses `in enclosed_by` without the call, when `enclosed_by` is
    also a function: there the link (one handle) would be tested as text,
    `handle in enclosed_by` quietly meaning "is this handle part of that
    one" -- surely a forgotten `(...)`. Elsewhere the name is plainly the
    link (`enclosed_by == ...`, `enclosed_by.title`). Without functions
    nothing changes, as before."""
    for compare in ast.walk(node):
        if not isinstance(compare, ast.Compare):
            continue
        for op, right in zip(compare.ops, compare.comparators):
            if isinstance(op, (ast.In, ast.NotIn)) and isinstance(right, ast.Name) and right.id in by_name:
                function = by_name[right.id]
                example_id = _EXAMPLE_IDS.get(function.start, "X0001")
                raise QueryLangError(
                    f"after `in`, {right.id} needs its parentheses: {right.id}(gramps_id='{example_id}') "
                    f"is the function; {right.id} on its own is a link to one record, not a list"
                )


def _mark_stored_lists(node: ast.AST, negated: bool = False) -> None:
    """Marks each function list used with `in` that no `not` reaches as
    `stored`: a function returns handles of records that exist, so there a
    link can be compared as this record stores it (`father_handle`) rather
    than by reading the linked record. Under a `not` the two differ for a
    link to a missing (or hidden) record -- unknown, or plainly not in the
    list -- so those keep the lookup. `any(...)`, `len(...)` and a
    comprehension's `if` only ask whether a condition is true, so a `not`
    outside them doesn't reach in."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        _mark_stored_lists(node.operand, not negated)
        return
    if isinstance(node, ast.Compare):
        for op, right in zip(node.ops, node.comparators):
            if isinstance(right, _FunctionList) and isinstance(op, ast.In) and not negated:
                right.stored = True
    if isinstance(node, (ast.Call, ast.ListComp, ast.GeneratorExp)):
        negated = False
    for child in ast.iter_child_nodes(node):
        _mark_stored_lists(child, negated)


def _handle_kinds(ref: Any, spec: ObjectTypeSpec) -> frozenset:
    """The kinds of record (`"Person"`) `ref` can hold the handle of --
    more than one for a `referrer` -- or none when it isn't a handle."""
    if isinstance(ref, FlatColumnRef):
        ref = ref.name
    if isinstance(ref, str):
        if ref == "handle" and spec.table and spec.element_base_column is None:
            return frozenset({spec.cls.__name__})
        for target, handle_ref in _RELATIONSHIPS.get(spec.table, {}).values():
            if handle_ref == ref or (isinstance(handle_ref, FlatColumnRef) and handle_ref.name == ref):
                return frozenset({target.cls.__name__})
        return frozenset()
    if isinstance(ref, RelatedObject):
        return _handle_kinds(ref.field, ref.target)
    if isinstance(ref, Referrer):
        return frozenset().union(*(_handle_kinds(field, referrer) for referrer, field in ref.fields if field is not None))
    if isinstance(ref, JsonPath):
        kind = json_handle_kind(spec, ref.segments)
        return frozenset({kind}) if kind else frozenset()
    return frozenset()


def _check_function_target(node: ast.Compare, column: Any, rhs: "_FunctionList", spec: ObjectTypeSpec) -> None:
    """`x in ancestors(...)`: `x` must hold a handle of the kind of record
    the function returns, or the test would quietly match nothing."""
    kinds = _handle_kinds(json_column_to_ref(column, spec), spec)
    if rhs.returns in kinds:
        return
    left, call = _show(node.left), _show(rhs)
    what = _plural(rhs.returns)
    kind = " or ".join(sorted(kinds))
    if not kinds:
        raise QueryLangError(
            f"{rhs.function}() gives {what}'s handles, and {left} isn't a handle -- compare a handle, "
            f"e.g. handle in {call}"
        )
    raise QueryLangError(
        f"{rhs.function}() gives {what}, and {left} is {_a_word(kind)}'s handle -- "
        f"compare a link to {_a_word(rhs.returns)}"
    )


def _a_word(kind: str) -> str:
    return f"{'an' if kind[0] in 'AEIOU' else 'a'} {kind.lower()}"


#: The lists `name['X']` works on, with the GrampsType their entries'
#: `type` holds: attributes (Attribute/SrcAttribute) and web links (Url).
_LOOKUP_LISTS = {
    "attribute_list": (AttributeType, "type"),
    "urls": (UrlType, "type"),
    # An event's links from people and families, by role (`'Primary'`).
    "event_refs": (EventRoleType, "role"),
}

#: The loop variable the lookup sugar writes into its comprehension. Never a
#: Gramps field, and a comprehension's own name is local to it, so it can't
#: collide with an enclosing user comprehension's `e`/`p`.
_LOOKUP_BOUND = "_entry"


def _builtin_type_values(type_class: type) -> Dict[str, int]:
    """English name -> number for a GrampsType's built-in values, minus
    Custom (every custom value is stored as Custom, so matching its number
    would match them all). Built-ins are stored with an empty `string` and
    only their number, so the name has to be looked up here."""
    custom = type_class._CUSTOM
    return {key: value for value, _label, key in type_class._DATAMAP if value != custom}


def _backlinks_lookup(node: ast.AST) -> Optional[ast.Name]:
    """`backlinks['Person']` as the collection name it stands for (see
    `query.py`'s `_typed_backlinks`), else `None`."""
    if (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Name)
        and node.value.id == "backlinks"
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, str)
    ):
        return ast.copy_location(ast.Name(id=f"backlinks['{node.slice.value}']", ctx=ast.Load()), node)
    return None


def _first_of(collection: ast.expr, index: int = 0) -> ast.Subscript:
    """`[_entry for _entry in <collection>][index]`."""
    comp = ast.ListComp(
        elt=ast.Name(id=_LOOKUP_BOUND, ctx=ast.Load()),
        generators=[
            ast.comprehension(target=ast.Name(id=_LOOKUP_BOUND, ctx=ast.Store()), iter=collection, ifs=[], is_async=0)
        ],
    )
    return ast.Subscript(value=comp, slice=ast.Constant(value=index), ctx=ast.Load())


def _type_lookup(node: ast.AST) -> Optional[Tuple[ast.expr, str, Tuple[type, str]]]:
    """`(list, name, type_class)` when `node` is `list['Name']`, else
    `None`. A string index on any other list is an error: it has no other
    meaning in this language."""
    if not isinstance(node, ast.Subscript):
        return None
    key = node.slice
    if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
        return None
    list_name = (
        node.value.id if isinstance(node.value, ast.Name)
        else node.value.attr if isinstance(node.value, ast.Attribute)
        else None
    )
    kind = _LOOKUP_LISTS.get(list_name or "")
    if kind is None:
        lists = ", ".join(sorted(_LOOKUP_LISTS))
        raise QueryLangError(
            f"a name in brackets picks entries by type (or role, for event_refs), which works on "
            f"{lists} -- not on "
            f"{_show(node)}"
        )
    return node.value, key.value, kind


def _type_condition(bound_name: Optional[str], name: str, kind: Tuple[type, str]) -> ast.expr:
    """`x.type.string == 'Name'`, `or x.type.value == <number>` for a
    built-in name (`role` instead of `type` for `event_refs`); with no
    `bound_name`, the fields are bare (`type.string`), as in
    `any(list, condition)`."""
    type_class, type_field = kind

    def field(*names: str) -> ast.expr:
        expr: Optional[ast.expr] = None if bound_name is None else ast.Name(id=bound_name, ctx=ast.Load())
        for attr in names:
            expr = ast.Name(id=attr, ctx=ast.Load()) if expr is None else ast.Attribute(value=expr, attr=attr, ctx=ast.Load())
        assert expr is not None
        return expr

    def equals(left: ast.expr, value: Any) -> ast.Compare:
        return ast.Compare(left=left, ops=[ast.Eq()], comparators=[ast.Constant(value=value)])

    condition: ast.expr = equals(field(type_field, "string"), name)
    builtin = _builtin_type_values(type_class).get(name)
    if builtin is not None:
        condition = ast.BoolOp(op=ast.Or(), values=[condition, equals(field(type_field, "value"), builtin)])
    return condition


def _entries_of_type(list_node: ast.expr, name: str, type_class: Tuple[type, str]) -> ast.ListComp:
    """`[_entry for _entry in list if <_entry is of that type>]`."""
    return ast.ListComp(
        elt=ast.Name(id=_LOOKUP_BOUND, ctx=ast.Load()),
        generators=[
            ast.comprehension(
                target=ast.Name(id=_LOOKUP_BOUND, ctx=ast.Store()),
                iter=list_node,
                ifs=[_type_condition(_LOOKUP_BOUND, name, type_class)],
                is_async=0,
            )
        ],
    )


class _TypedListLookup(ast.NodeTransformer):
    """`list['Kind']` is the entries of that kind, written as the long form
    so every later step (picks, any(), len(), links, the Python evaluator)
    handles it unchanged:

    - Looped over, `for a in attribute_list['Age'] if c` becomes `for a in
      attribute_list if <a is an Age> and c`.
    - Counted or tested whole, `len(attribute_list['Age'])` and
      `any(attribute_list['Age'])` count or test the matching entries, and
      so do the two-argument forms `len(list['Age'], c)`/`any(list['Age'], c)`.
    - Anywhere else -- a path after it, a comparison, a select entry -- it
      reads the first such entry: `[_entry for _entry in attribute_list if
      <_entry is an Age>][0]`.

    Runs before `_ComprehensionDesugarer`. Custom types match on their
    stored name; a built-in name (Age, Nickname, ...) also matches its
    number, since Gramps stores built-ins with an empty name."""

    def _loop_over(self, comp: ast.AST) -> ast.AST:
        for generator in comp.generators:  # type: ignore[attr-defined]
            backlinks = _backlinks_lookup(generator.iter)
            if backlinks is not None:
                generator.iter = backlinks
                continue
            lookup = _type_lookup(generator.iter)
            if lookup is not None and isinstance(generator.target, ast.Name):
                list_node, name, type_class = lookup
                generator.iter = list_node
                generator.ifs.insert(0, _type_condition(generator.target.id, name, type_class))
        self.generic_visit(comp)
        return comp

    visit_ListComp = _loop_over
    visit_GeneratorExp = _loop_over

    def visit_Call(self, node: ast.Call) -> ast.AST:
        backlinks = _backlinks_lookup(node.args[0]) if node.args else None
        if (
            backlinks is not None
            and isinstance(node.func, ast.Name)
            and node.func.id in ("len", "any", "exists", "count")
        ):
            # A collection: counted or tested as any other.
            node.args = [backlinks] + [self.visit(arg) for arg in node.args[1:]]
            return node
        lookup = _type_lookup(node.args[0]) if node.args else None
        if (
            lookup is None
            or not isinstance(node.func, ast.Name)
            or node.func.id not in ("len", "any")
            or len(node.args) > 2
            or node.keywords
        ):
            self.generic_visit(node)
            return node
        list_node, name, type_class = lookup
        list_node = self.visit(list_node)
        if len(node.args) == 2:
            condition = _and_together([_type_condition(None, name, type_class), self.visit(node.args[1])])
            node.args = [list_node, condition]
            return node
        comp = _entries_of_type(list_node, name, type_class)
        if node.func.id == "any":
            node.args = [ast.GeneratorExp(elt=comp.elt, generators=comp.generators)]
        else:
            node.args = [comp]
        return node

    def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
        backlinks = _backlinks_lookup(node.value)
        index = node.slice
        if (
            backlinks is not None
            and isinstance(index, ast.Constant)
            and isinstance(index.value, int)
            and not isinstance(index.value, bool)
        ):
            # `backlinks['Person'][1]`: the second of them.
            return ast.copy_location(_first_of(backlinks, index.value), node)
        backlinks = _backlinks_lookup(node)
        if backlinks is not None:
            # Read on (`backlinks['Person'].birth.date`): the first of them.
            return ast.copy_location(_first_of(backlinks), node)
        self.generic_visit(node)
        lookup = _type_lookup(node)
        if lookup is None:
            return node
        first = ast.Subscript(value=_entries_of_type(*lookup), slice=ast.Constant(value=0), ctx=ast.Load())
        return ast.copy_location(first, node)


class _RenameName(ast.NodeTransformer):
    def __init__(self, old: str, new: str):
        self.old, self.new = old, new

    def visit_Name(self, node: ast.Name) -> ast.AST:
        if node.id == self.old:
            return ast.copy_location(ast.Name(id=self.new, ctx=node.ctx), node)
        return node


class _ComprehensionFlattener(ast.NodeTransformer):
    """`[x for x in [y for y in S if p] if q]` -> `[x for x in S if p if q]`:
    a loop over a list comprehension becomes that comprehension's own
    `for`s, its loop variable renamed to the outer one. Bottom-up, so a
    comprehension inside the inner one is flattened first. The inner one
    must collect its own (last) loop variable -- the flat form has nothing
    else to loop over."""

    def _flatten(self, node: Union[ast.GeneratorExp, ast.ListComp]) -> ast.AST:
        self.generic_visit(node)
        generators: List[ast.comprehension] = []
        for generator in node.generators:
            inner = generator.iter
            if not isinstance(inner, ast.ListComp):
                generators.append(generator)
                continue
            last = inner.generators[-1].target
            if not (
                isinstance(generator.target, ast.Name)
                and isinstance(last, ast.Name)
                and isinstance(inner.elt, ast.Name)
                and inner.elt.id == last.id
            ):
                raise QueryLangError(
                    f"for ... in {_show(inner)}: a list looped over must collect its own "
                    f"loop variable, e.g. [c for c in children if ...] -- or write the "
                    f"loops as one comprehension with several 'for's"
                )
            outer_name = generator.target.id
            inner_names = {g.target.id for g in inner.generators if isinstance(g.target, ast.Name)}
            taken = {
                g.target.id for g in node.generators if isinstance(g.target, ast.Name)
            } - {outer_name}
            if (
                outer_name != last.id
                and any(isinstance(n, ast.Name) and n.id == outer_name for n in ast.walk(inner))
            ) or (inner_names - {last.id}) & (taken | {outer_name}):
                raise QueryLangError(
                    f"for {outer_name} in {_show(inner)}: use different loop variable "
                    f"names inside and outside the inner list"
                )
            renamer = _RenameName(last.id, outer_name)
            # The first `for`'s list is read in the enclosing scope, as in
            # Python (`[f for f in f.children]` loops over the outer f's).
            first_iter = copy.deepcopy(inner.generators[0].iter)
            flat = [renamer.visit(g) for g in inner.generators]
            flat[0].iter = first_iter
            flat[-1].ifs = flat[-1].ifs + generator.ifs
            generators.extend(flat)
        node.generators = generators
        return node

    visit_GeneratorExp = _flatten
    visit_ListComp = _flatten


def _desugar_comprehensions(node: ast.AST) -> ast.AST:
    node = ast.fix_missing_locations(_TypedListLookup().visit(node))
    node = _ComprehensionFlattener().visit(node)
    rewritten = _ComprehensionDesugarer().visit(node)
    return ast.fix_missing_locations(rewritten)


def parse_expr_for_spec(
    spec: ObjectTypeSpec, expr: str, env: Optional[Mapping[str, EnvValue]] = None,
    functions: Iterable[Any] = (),
) -> List[dict]:
    """Parse an "almost Python" expression against an already-known `ObjectTypeSpec`.

    `env` supplies the values `Env.NAME` refers to (see `_EnvSubstituter`):
    a string, number, boolean or None, or a list of those for `in`.

    For callers that already know their target type and don't need (or
    want) a namespace string -- e.g. `resources/object_query.py`'s
    `where_expr` field, where each endpoint's own `self.spec` already fixes
    the type; asking the client to also name it via a namespace string would
    be redundant. `parse_expr()` below is the namespace-string-based
    equivalent, for standalone/library use where there's no such context.
    """
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as error:
        raise _syntax_error("invalid syntax", expr, error) from error
    with _quoting(expr):
        body = _desugar_comprehensions(_substitute(tree.body, env, functions))
        return _translate_top_level(body, spec)


def parse_expr(namespace: str, expr: str, env: Optional[Mapping[str, EnvValue]] = None, functions: Iterable[Any] = ()) -> List[dict]:
    """Parse an "almost Python" expression into a `where` condition list.

    >>> parse_expr("person", "gender == 1")
    [{'column': 'gender', 'op': 'eq', 'value': 1}]

    >>> parse_expr("person", "primary_name.surname_list[0].surname == 'Smith'")
    [{'column': {'json_path': ['primary_name', 'surname_list', 0, 'surname']}, 'op': 'eq', 'value': 'Smith'}]

    The result is ready to drop directly into a `POST .../query/` request
    body's `"where"` field. Raises `QueryLangError` on anything outside the
    supported grammar -- never executes the input (`ast.parse` only, no
    `eval`/`compile`/`exec`).
    """
    spec = resolve_namespace(namespace)
    return parse_expr_for_spec(spec, expr, env, functions)


# --- expr -> query.py AST ----------------------------------------------------
#
# `parse_expr`/`parse_expr_for_spec` stop at the JSON wire shape, since that's
# all `object_query.py`'s `where_expr` request field ever needs. A caller that
# wants to actually *run* a where-expression string (this module's tests, the
# docs, or any standalone/library use with a real `db` connection) needs that
# JSON turned into `query.py`'s `Eq`/`And`/`RelatedObject`-based AST instead --
# `compile_expr`/`compile_expr_for_spec` are that bridge, built entirely out of
# `query.py`'s own exported pieces (no new AST shape of its own).

_OP_CLASSES: dict[str, type] = {
    "eq": Eq,
    "ne": Ne,
    "lt": Lt,
    "lte": Lte,
    "gt": Gt,
    "gte": Gte,
}

# Every leaf `op` a condition dict can carry -- `_OP_CLASSES`'s keys plus
# "in"/"like"/"regex"/"contains" (special-cased in `_condition_from_json`, not
# plain `Comparison` subclasses). Public so `object_query.py`'s own
# `where`-body schema validates against this directly instead of a second,
# hand-copied whitelist that can (and did) drift -- new ops added here are
# then automatically valid for a raw `where` JSON body too, no
# gramps-web-api change needed (though gramps-web-api's own `value_column`
# restriction for "in"/"like"/"regex" is a separate, hand-maintained check --
# see its `_validate_leaf_condition`).
VALID_LEAF_OPS = frozenset(_OP_CLASSES) | {"in", "like", "regex", "contains"}


def _arithmetic_side(operand: dict, spec: ObjectTypeSpec) -> Tuple[Any, str, bool]:
    """One side of `{"arithmetic": ...}`: `(value, kind, whole)` -- a
    literal, a column, or a nested `Arithmetic`/`Concat`; `kind` is
    `"number"` or `"text"`; `whole` whether it's a whole number. A column
    that is neither is refused, a date with a hint."""
    if "number" in operand:
        number = operand["number"]
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            raise QueryError(f"arithmetic needs numbers, not {number!r}")
        return number, "number", isinstance(number, int)
    if "string" in operand:
        text = operand["string"]
        if not isinstance(text, str):
            raise QueryError(f"joined text needs text, not {text!r}")
        return text, "text", False
    if "arithmetic" in operand:
        arithmetic = _arithmetic_from_json(operand["arithmetic"], spec)
        if isinstance(arithmetic, Concat):
            return arithmetic, "text", False
        return arithmetic, "number", arithmetic.integral
    ref = json_column_to_ref(operand["column"], spec)
    kind = _value_kind(ref, spec)
    if kind == "number" or (kind is None and _holds_numbers(ref, spec)):
        return ref, "number", _whole_number(ref, spec)
    if kind == "string":
        # A flat column is a bare name, which `Concat` would read as text.
        return (FlatColumnRef(ref) if isinstance(ref, str) else ref), "text", False
    name = _operand_name(ref)
    hint = ""
    if name.endswith("date"):
        hint = f" -- for a date, use {name}.sortval (a day count) or {name}.dateval[2] (its year)"
    raise QueryError(f"{name} isn't a number, so it can't be used in arithmetic{hint}")


def _operand_name(value: Any) -> str:
    """How an error names one side of `+`/`-`/...: its path, or the
    literal as written."""
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        return repr(value)
    if isinstance(value, FlatColumnRef):
        return value.name
    if isinstance(value, (CollectionCount, JsonArrayCount, Length)):
        return "this count"
    if isinstance(value, Arithmetic):
        return "this calculation"
    if isinstance(value, Concat):
        return "this joined text"
    if isinstance(value, Coalesce):
        return "this 'or'"
    try:
        return default_ref_key(value)
    except QueryError:
        return "this value"


def _schema_types(ref: ColumnRef, spec: ObjectTypeSpec) -> set:
    """The JSON types the schema gives a column's value (no `null`), or an
    empty set when it can't say."""
    ref, spec = unwrap_ref(ref, spec)
    if isinstance(ref, JsonArrayPick):
        if ref.field is None:
            return set()
        spec, ref = ref.element_spec, ref.field
    if isinstance(ref, FlatColumnRef):
        ref = ref.name
    if isinstance(ref, str):
        ref = JsonPath((ref,))
    try:
        value_type = ref_value_type(spec, ref)
    except QueryError:
        return set()
    types = set(value_type) if isinstance(value_type, list) else {value_type}
    types.discard("null")
    return types


def _holds_numbers(ref: ColumnRef, spec: ObjectTypeSpec) -> bool:
    """A list item the schema types as a number *or* a flag -- a date's
    `dateval`, whose `[2]` is its year and `[3]` its BC flag."""
    types = _schema_types(ref, spec)
    return bool(types & {"integer", "number"}) and types <= {"integer", "number", "boolean"}


def _whole_number(ref: ColumnRef, spec: ObjectTypeSpec) -> bool:
    """Whether a numeric column holds whole numbers (the schema says
    `integer`, or it's a count)."""
    ref, spec = unwrap_ref(ref, spec)
    if isinstance(ref, (CollectionCount, JsonArrayCount, Length)):
        return True
    return _schema_types(ref, spec) - {"boolean"} == {"integer"}


def _arithmetic_from_json(payload: dict, spec: ObjectTypeSpec) -> Union[Arithmetic, Concat]:
    """`Arithmetic` for numbers, or `Concat` for `+` between text, as in
    Python: text and a number don't mix, and only `+` works on text."""
    op = payload["op"]
    left, left_kind, left_whole = _arithmetic_side(payload["left"], spec)
    right, right_kind, right_whole = _arithmetic_side(payload["right"], spec)
    if "text" in (left_kind, right_kind):
        if op != "+":
            text_side = left if left_kind == "text" else right
            raise QueryError(
                f"{_operand_name(text_side)} isn't a number, so it can't be used in "
                f"arithmetic -- only + works on text, to join it"
            )
        if left_kind != right_kind:
            text_side, number_side = (left, right) if left_kind == "text" else (right, left)
            raise QueryError(
                f"+ can't join text and a number: {_operand_name(text_side)} is text "
                f"but {_operand_name(number_side)} is a number"
            )
        parts: List[Any] = []
        for side in (left, right):
            parts.extend(side.parts if isinstance(side, Concat) else (side,))
        return Concat(tuple(parts))
    if op == "/":
        integral = False
    elif op == "//":
        integral = True
    else:
        integral = left_whole and right_whole
    return Arithmetic(op, left, right, integral)


def _coalesce_from_json(payload: list, spec: ObjectTypeSpec) -> Coalesce:
    """`Coalesce` for `a or b or ...` between values: all text or all
    numbers, as one column holds -- PostgreSQL can't mix them, and a
    choice between a name and a count means nothing."""
    parts: List[Any] = []
    kinds: List[str] = []
    whole = True
    for operand in payload:
        if "string" in operand:
            value, kind = operand["string"], "text"
            if not isinstance(value, str):
                raise QueryError(f"'or' needs text or a number, not {value!r}")
        elif "number" in operand:
            value, kind = operand["number"], "number"
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise QueryError(f"'or' needs text or a number, not {value!r}")
            whole = whole and isinstance(value, int)
        else:
            value = json_column_to_ref(operand["column"], spec)
            found = _value_kind(value, spec)
            if isinstance(value, str):
                value = FlatColumnRef(value)  # a bare name would read as text
            if found == "number" or (found is None and _holds_numbers(value, spec)):
                kind = "number"
                whole = whole and _whole_number(value, spec)
            elif found == "string":
                kind = "text"
            else:
                name = _operand_name(value)
                what = "True or False" if found == "boolean" else "neither text nor a number"
                hint = ""
                if name.endswith("date"):
                    hint = f" -- for a date, use {name}.sortval (a day count) or {name}.dateval[2] (its year)"
                raise QueryError(f"{name} is {what}, so 'or' can't pick it{hint}")
        if isinstance(value, Coalesce):
            # `a or (b or c)` is `a or b or c`.
            parts.extend(value.parts)
            kinds.extend([kind] * len(value.parts))
        else:
            parts.append(value)
            kinds.append(kind)
    if len(set(kinds)) > 1:
        text_side = parts[kinds.index("text")]
        number_side = parts[kinds.index("number")]
        raise QueryError(
            f"'or' picks between text or between numbers, not both: {_operand_name(text_side)} "
            f"is text but {_operand_name(number_side)} is a number"
        )
    kind = kinds[0]
    return Coalesce(tuple(parts), kind, integral=kind == "number" and whole)


def _resolve_projection(spec: ObjectTypeSpec, field: Sequence[Union[str, int]]) -> ColumnRef:
    """The field a projected count (`len([f.father for f in ...])`) reads
    from each entry, resolved against the entry's spec. A bare relationship
    (`father`) means the record it links to, compared by handle; anything
    else must hold a single value -- counting "different birth dates" as
    whole date objects would compare more than a genealogist means."""
    field = tuple(field)
    ref: Optional[ColumnRef] = None
    if len(field) == 1 and isinstance(field[0], str) and not spec.element_base_column:
        ref = relationship_link(spec, field[0])
    if len(field) == 2 and field[0] == "referrer" and isinstance(field[1], str) and spec.referrers:
        # `[r.referrer.father for r in child_refs]`: the family's father, by handle.
        links = tuple((referrer, relationship_link(referrer, field[1])) for referrer in spec.referrers)
        if any(link is not None for _, link in links):
            ref = Referrer(links)
    if ref is None:
        ref = resolve_column_path(spec, field, spec.element_base_column or "json_data")
    if _value_kind(ref, spec) is None:
        raise QueryError(
            f"can't count {'.'.join(map(str, field))!r} -- it isn't a single value; "
            f"pick a field of it, e.g. a name, title, or date's sortval"
        )
    return ref


def _pick_from_json(payload: dict, spec: ObjectTypeSpec) -> ColumnRef:
    """`{"pick": ...}` (see `_translate_pick`) as a `RelatedObject` whose
    handle is a `CollectionPick`, or a `JsonArrayPick`."""
    index = payload["index"]
    field = tuple(payload["field"])
    if "relationship" in payload:
        name = payload["relationship"]
        collection = resolve_collection(spec, name)
        if isinstance(collection, Collection) and collection.referrers:
            element_spec = _collection_condition_spec(collection)
            condition = (
                where_list_to_ast(payload["where"], element_spec) if "where" in payload else None
            )
            field_ref = (
                resolve_column_path(element_spec, field, element_spec.element_base_column)
                if field
                else None
            )
            return LinkPick(collection, spec, element_spec, condition, index, field_ref)
        if isinstance(collection, Backlinks) or collection.self_link_field:
            raise QueryError(f"can't take one entry of {name!r}")
        condition = (
            where_list_to_ast(payload["where"], collection.target) if "where" in payload else None
        )
        # `[f for f in parent_families][0]` alone: that family's handle.
        field = field or ("handle",)
        return RelatedObject(
            name=f"{name}[...]",
            target=collection.target,
            handle_ref=CollectionPick(collection, spec, condition, index),
            field=resolve_column_path(collection.target, field),
        )
    array_ref, element_spec = resolve_any_path(spec, payload["path"])
    condition = where_list_to_ast(payload["where"], element_spec) if "where" in payload else None
    field_ref = None
    if field:
        field_ref = resolve_column_path(element_spec, field, element_spec.element_base_column)
        if not isinstance(field_ref, JsonPath):
            raise QueryError(f"can't follow a link from a list entry: {'.'.join(map(str, field))}")
    return JsonArrayPick(array_ref, element_spec, condition, index, field_ref)


def _chained_count_from_json(payload: dict, spec: ObjectTypeSpec) -> CollectionCount:
    """`{"chain": [...], "project"?, "distinct"?}` (see
    `_translate_chain_count`) -> a `CollectionCount` with `via`."""
    levels = []
    level_spec = spec
    for level in payload["chain"]:
        collection = resolve_collection(level_spec, level["relationship"])
        if (
            not isinstance(collection, Collection)
            or collection.self_link_field
            or collection.referrers
            or collection.backlink_class
        ):
            raise QueryError(f"can't count through {level['relationship']!r} in a chain")
        condition = (
            where_list_to_ast(level["where"], collection.target) if "where" in level else None
        )
        levels.append((collection, condition))
        level_spec = collection.target
    projection = (
        _resolve_projection(level_spec, payload["project"]) if "project" in payload else None
    )
    collection, condition = levels[-1]
    return CollectionCount(
        collection, condition, projection, bool(payload.get("distinct")), via=tuple(levels[:-1])
    )


def json_column_to_ref(column: Union[str, dict], spec: ObjectTypeSpec) -> ColumnRef:
    """A wire-format column reference (plain string, `{"json_path": [...]}`,
    `{"count_of": {...}}`, or `{"length_of": ...}`), resolved to a
    `ColumnRef` -- via `resolve_column_path`, so a path crossing a
    relationship (`{"json_path": ["birth", "date", "sortval"]}`) becomes a
    `RelatedObject` the same way it would coming from `object_query.py`, not
    a literal `JsonPath(("birth", "date", "sortval"))` that would
    (harmlessly, but incorrectly) look for a `birth` key inside `json_data`
    instead.
    `{"count_of": {"relationship": ..., "where": [...]}}` resolves to a
    `CollectionCount` the same way `_node_from_json`'s `"exists"` case
    resolves to an `Exists` -- same `resolve_collection` lookup, same
    recursive `where_list_to_ast` for the optional condition (or, when
    `relationship` resolves to `Backlinks`, `_backlink_condition_from_json`
    instead -- see `_node_from_json`'s own docstring for why).
    `{"length_of": <column>}` (`<column>` itself a plain string or
    `{"json_path": [...]}`, whatever `_translate_column` produced) resolves
    to a `Length` via `resolve_length_path` -- same two-stage resolution as
    `count_of`, just against `resolve_column_path` instead of
    `resolve_collection`. `{"length_of_matching": {"path": [...], "where":
    [...]}}` is `length_of`'s own two-argument counterpart (`len(path,
    condition)`, see `_translate_len_call`) -- resolves to a `JsonArrayCount`
    via `resolve_any_path`, the value-producing sibling of `_node_from_json`'s
    `"any"` case.

    A plain string goes through `resolve_ref_string`, so a *dotted* one
    (`"birth.date.sortval"`) means the same thing here as the identical
    text does inside a `where_expr`, rather than being rejected as an
    unknown flat column. A single-segment string stays a flat column
    reference, whitelist-checked -- see `resolve_ref_string`.
    """
    # `spec.element_base_column` marks a synthetic per-element spec any()/
    # len(..., condition)/a self-linked Collection's condition builds (see
    # resolve_any_path/ObjectTypeSpec's own docstring) -- every field
    # reference inside such a condition resolves relative to that specific
    # array element (`je.value`/`link.value`, whichever the caller needed),
    # not the row's own `json_data`.
    base_column = spec.element_base_column or "json_data"
    if isinstance(column, str):
        return resolve_ref_string(spec, column, base_column)
    if "count_of" in column and "chain" in column["count_of"]:
        return _chained_count_from_json(column["count_of"], spec)
    if "count_of" in column:
        payload = column["count_of"]
        collection = resolve_collection(spec, payload["relationship"])
        if "where" not in payload:
            condition = None
        elif isinstance(collection, Backlinks):
            condition = _backlink_condition_from_json(payload["where"])
        else:
            condition = where_list_to_ast(payload["where"], _collection_condition_spec(collection))
        if "project" not in payload:
            where = payload.get("where") or []
            # `len([c for c in children if c in ancestors(...)])`: see `Exists.stored_handles`
            stored = isinstance(collection, Collection) and len(where) == 1 and bool(
                where[0].get("existing_handles")
            )
            return CollectionCount(collection, condition, stored_handles=stored)
        if isinstance(collection, Backlinks):
            raise QueryError(f"can't count a field of {payload['relationship']!r}")
        projection = _resolve_projection(_collection_condition_spec(collection), payload["project"])
        return CollectionCount(collection, condition, projection, bool(payload.get("distinct")))
    if "length_of" in column:
        inner = column["length_of"]
        segments = (inner,) if isinstance(inner, str) else tuple(inner["json_path"])
        return resolve_length_path(spec, segments, base_column)
    if "pick" in column:
        return _pick_from_json(column["pick"], spec)
    if "arithmetic" in column:
        return _arithmetic_from_json(column["arithmetic"], spec)
    if "coalesce" in column:
        return _coalesce_from_json(column["coalesce"], spec)
    if "length_of_matching" in column:
        payload = column["length_of_matching"]
        array_ref, element_spec = resolve_any_path(spec, payload["path"])
        condition = where_list_to_ast(payload["where"], element_spec) if "where" in payload else None
        if "project" not in payload:
            return JsonArrayCount(array_ref, element_spec, condition)
        projection = _resolve_projection(element_spec, payload["project"])
        return JsonArrayCount(
            array_ref, element_spec, condition, projection, bool(payload.get("distinct"))
        )
    return resolve_column_path(spec, column["json_path"], base_column)


def _value_kind(column: ColumnRef, spec: ObjectTypeSpec) -> Optional[str]:
    """`"number"`, `"string"` or `"boolean"` when the schema pins down the
    scalar kind `column` holds (nullable or not); `None` for anything else
    (an object, an array, a mixed type, or a type the schema doesn't give).
    """
    if isinstance(column, (CollectionCount, JsonArrayCount, Length, Arithmetic)):
        return "number"
    if isinstance(column, Concat):
        return "string"
    if isinstance(column, Coalesce):
        return "string" if column.kind == "text" else "number"
    if isinstance(column, JsonArrayPick):
        if column.field is None:
            return None
        spec, column = column.element_spec, column.field
    if isinstance(column, LinkPick) and column.field is None:
        return None
    column, spec = unwrap_ref(column, spec)
    # A count reached through a hop (`len(parent_families[0].child_ref_list)`)
    # is as much a number as one on the record itself.
    if isinstance(column, (CollectionCount, JsonArrayCount, Length, Arithmetic)):
        return "number"
    if isinstance(column, FlatColumnRef):
        column = column.name
    if isinstance(column, str):
        if column in spec.text_columns:
            return "string"
        if column in spec.bool_columns:
            return "boolean"
        column = JsonPath((column,))
    try:
        value_type = ref_value_type(spec, column)
    except QueryError:
        return None
    types = set(value_type) if isinstance(value_type, list) else {value_type}
    types.discard("null")
    if types and types <= {"integer", "number"}:
        return "number"
    if types == {"string"}:
        return "string"
    if types == {"boolean"}:
        return "boolean"
    return None


_KIND_ACCEPTS = {
    "number": (int, float),  # bool is an int, as in Python
    "string": (str,),
    "boolean": (bool, int),
}


def _check_literal_kind(column: ColumnRef, value: Any, spec: ObjectTypeSpec) -> None:
    """Reject a literal (or `Env` value) whose type can't be compared with
    `column`'s -- `len(event_ref_list) > 'a'`, `gramps_id == 3` -- here,
    rather than letting it fail at run time: PostgreSQL raises (a 500 for a
    web caller), the evaluator raises `TypeError` for an ordering operator,
    and SQLite quietly matches nothing. `None` is always allowed: it is how
    `is None` is written.
    """
    kind = _value_kind(column, spec)
    if kind is None or value is None or isinstance(value, _KIND_ACCEPTS[kind]):
        return
    try:
        name = default_ref_key(column)
    except QueryError:
        counted = (CollectionCount, JsonArrayCount, Length)
        name = "this count" if isinstance(column, counted) else "this value"
    example = {"string": "text in quotes ('Smith')", "number": "a number (3)", "boolean": "True or False"}[kind]
    holds = {"string": "text", "number": "a number", "boolean": "True or False"}[kind]
    raise QueryError(f"cannot compare {name} with {value!r}: it holds {holds}, so compare it with {example}")


def _check_ordering(column: ColumnRef, op: str, spec: ObjectTypeSpec) -> None:
    """`<`/`>` on a whole object or list (`birth.date > 5`) has no meaning:
    SQLite would order its JSON text, and the evaluator can't compare it."""
    if op not in ("lt", "lte", "gt", "gte"):
        return
    types = _schema_types(column, spec)
    if not types or not types <= {"object", "array"}:
        return
    try:
        name = default_ref_key(column)
    except QueryError:
        name = "this value"
    if name.endswith("date"):
        hint = f" -- for a date, compare {name}.sortval (with Date('1900-01-31')) or {name}.dateval[2] (its year)"
    else:
        hint = " -- compare one of its fields instead"
    raise QueryError(f"{name} is {'a list' if 'array' in types else 'an object'}, so it can't be put in order{hint}")


def _check_number_vs_field(column: ColumnRef, value: ColumnRef, spec: ObjectTypeSpec) -> None:
    """A computed value (a count, a calculation, joined text, an `or`)
    compared with a field of another kind can only be a mistake, and
    PostgreSQL would fail on it at run time; refuse it here. (Two plain
    fields are left as they were.)"""
    computed = (CollectionCount, JsonArrayCount, Length, Arithmetic, Concat, Coalesce)
    words = {"string": "text", "number": "number", "boolean": "True/False"}
    for mine, other in ((column, value), (value, column)):
        if not isinstance(mine, computed):
            continue
        mine_kind, other_kind = _value_kind(mine, spec), _value_kind(other, spec)
        if other_kind is None or other_kind == mine_kind:
            continue
        if mine_kind == "number":
            subject = "a number"
        elif isinstance(mine, Concat):
            subject = "joined text"
        else:
            subject = "text"
        raise QueryLangError(f"can't compare {subject} with a {words[other_kind]} field")

def _gramps_type_at(column: ColumnRef, spec: ObjectTypeSpec) -> Optional[type]:
    """The Gramps type class (`EventType`, `FamilyRelType`, ...) whose
    `{"_class", "value", "string"}` object `column` lands on, or `None` when
    it lands on anything else."""
    column, spec = unwrap_ref(column, spec)
    if not isinstance(column, JsonPath):
        return None
    try:
        schema = walk_schema(spec, column.segments)
    except QueryError:
        return None
    class_name = (_schema_properties(schema).get("_class", {}).get("enum") or [None])[0]
    cls = _CONSTANT_CLASSES.get(class_name)
    if cls is None or not issubclass(cls, GrampsType):
        return None
    return cls


def type_names(cls: type) -> List[str]:
    """The English names of Gramps type class `cls`'s built-in types, in
    value order -- what `type == '...'` accepts besides a custom name, and
    what completion offers there. "Custom" itself is left out: it names no
    type of its own."""
    return [
        name
        for name, value in sorted(cls._E2IMAP.items(), key=lambda item: item[1])
        if name and value != cls._CUSTOM
    ]


def _type_name_value(cls: type, name: str) -> Optional[int]:
    """The built-in value `name` names on Gramps type class `cls` -- its
    English name (the one Gramps writes to XML, the same in every language)
    first, then its name in the Gramps locale in use, both ignoring case --
    or `None` when it names no built-in type (so is a custom type's name)."""
    folded = name.casefold()
    for names in (cls._E2IMAP, cls._S2IMAP):
        for known, value in names.items():
            if known.casefold() == folded and value != cls._CUSTOM:
                return value
    return None


def _type_name_condition(condition: dict, cls: type) -> Optional[dict]:
    """`type == "Census"` (or `!=`, `in [...]`, or a plain number) against a
    whole Gramps type object, rewritten as a test of the fields it's stored
    as: `type.value == EventType.CENSUS` for a built-in name, `type.value ==
    EventType.CUSTOM and type.string == "Tax list"` for any other name (a
    custom type). Which number means "custom" differs between classes
    (`FamilyRelType.CUSTOM` is 4, `ChildRefType.CUSTOM` is 7), so it is read
    off `cls`. `None` when the condition isn't one of those shapes, so it is
    left as written."""
    op = condition["op"]
    column = condition["column"]
    if op not in ("eq", "ne", "in") or "value_column" in condition:
        return None
    if isinstance(column, str):
        def field(name: str) -> Union[str, dict]:
            return f"{column}.{name}"
    elif set(column) == {"json_path"}:
        def field(name: str) -> Union[str, dict]:
            return {"json_path": [*column["json_path"], name]}
    else:
        return None
    values = condition["value"] if op == "in" else [condition["value"]]
    if any(value is None for value in values):
        return None
    numbers: List[int] = []
    custom: List[str] = []
    for value in values:
        if isinstance(value, int) and not isinstance(value, bool):
            numbers.append(value)
        elif isinstance(value, str):
            number = _type_name_value(cls, value)
            if number is not None:
                numbers.append(number)
            elif cls._CUSTOM < 0:
                raise QueryError(f"{value!r} is not a {cls.__name__} name")
            else:
                custom.append(value)
        else:
            raise QueryError(f"cannot compare a {cls.__name__} with {value!r} ({type(value).__name__})")
    parts: List[dict] = []
    if numbers:
        if len(numbers) == 1:
            parts.append({"column": field("value"), "op": "eq", "value": numbers[0]})
        else:
            parts.append({"column": field("value"), "op": "in", "value": numbers})
    if custom:
        string_test = (
            {"column": field("string"), "op": "eq", "value": custom[0]}
            if len(custom) == 1
            else {"column": field("string"), "op": "in", "value": custom}
        )
        parts.append({"and": [{"column": field("value"), "op": "eq", "value": cls._CUSTOM}, string_test]})
    node = parts[0] if len(parts) == 1 else {"or": parts}
    return {"not": node} if op == "ne" else node


def _condition_from_json(condition: dict, spec: ObjectTypeSpec) -> Any:
    """One `parse_expr`-shaped condition dict, translated to a `query.py`
    comparison object (`Eq`, `Lt`, `In`, `Like`, `Regex`, `Contains`, ...)."""
    column = json_column_to_ref(condition["column"], spec)
    op = condition["op"]
    type_cls = _gramps_type_at(column, spec)
    if type_cls is not None:
        rewritten = _type_name_condition(condition, type_cls)
        if rewritten is not None:
            return _node_from_json(rewritten, spec)
    if op in _OP_CLASSES:
        _check_ordering(column, op, spec)
    if op in _OP_CLASSES and "value_column" not in condition:
        _check_literal_kind(column, condition["value"], spec)
    if op == "in":
        for item in condition["value"]:
            _check_literal_kind(column, item, spec)
        if condition.get("existing_handles"):
            # handles of records that exist: compare a link as stored
            column = stored_handle_ref(column)
        return In(column, condition["value"])
    if op == "like":
        return Like(column, condition["value"])
    if op == "regex":
        # Literal pattern only, same as "like" just above -- a pattern only
        # known at row-execution time (via "value_column") can't be
        # validated as a compilable regex ahead of time, so it's not
        # supported here (gramps-web-api's `_validate_leaf_condition`
        # enforces the same restriction on a raw `where` JSON body).
        return Regex(column, condition["value"])
    if "value_column" in condition:
        # Field-vs-field, e.g. "mother.death.date.sortval < father.death.date.sortval",
        # or (for "contains") "other_field in field".
        value = json_column_to_ref(condition["value_column"], spec)
        _check_number_vs_field(column, value, spec)
        if isinstance(value, str):
            # A flat (same-table) column resolves to a bare str here --
            # identical in shape to an ordinary literal, which
            # Comparison/Contains would otherwise (silently, wrongly) treat
            # this as. Wrap it so it's unambiguously "a field", the same
            # way a JsonPath/RelatedObject already unambiguously is -- see
            # FlatColumnRef's docstring.
            value = FlatColumnRef(value)
    else:
        value = condition["value"]
    if op == "contains":
        return Contains(column, value)
    return _OP_CLASSES[op](column, value)


def _backlink_condition_from_json(where: List[dict]) -> BacklinkClassFilter:
    """The `Backlinks`-specific counterpart to `where_list_to_ast` -- a
    backlinks condition is always exactly the one leaf
    `_translate_backlinks_condition` (or a raw `where` JSON body written by
    hand in that same shape) produces: `{"column": "_class", "op":
    "eq"/"ne"/"in", "value": ...}`. No `and`/`or`/`not`/nested `exists` --
    see `BacklinkClassFilter`'s own docstring in query.py for why a
    backlink's condition can't reach any richer than its own class name.
    Raises `QueryError` (not `QueryLangError` -- matching `where_list_to_ast`'s
    own convention: there's no parsing here, only already-translated/
    already-parsed JSON).
    """
    if len(where) != 1:
        raise QueryError(
            f"a backlinks condition must be exactly one comparison against "
            f"_class, got {len(where)}"
        )
    leaf = where[0]
    op = leaf.get("op")
    if leaf.get("column") != "_class" or op not in ("eq", "ne", "in"):
        raise QueryError(
            f"a backlinks condition must be a single _class ==/!=/in "
            f"comparison, got {leaf!r}"
        )
    return BacklinkClassFilter(op=op, value=leaf["value"])


def where_list_to_ast(conditions: List[dict], spec: ObjectTypeSpec) -> Any:
    """A `parse_expr`-shaped list of top-level conditions (implicitly AND'd),
    translated to a single `query.py` boolean expression -- shared by
    `compile_expr_for_spec` and `_node_from_json`'s `"exists"` case, whose
    `where` payload is exactly this same shape, just against the collection's
    target type instead of the outer spec.

    Public (no leading underscore) specifically so gramps-web-api's
    `object_query.py` can call it directly for its own `where`/`where_expr`
    request bodies, rather than maintaining a second, hand-written copy of
    this same JSON -> AST translation that can (and did) drift out of sync
    every time this module gains a feature -- e.g. missing 'and'/'exists'/
    'count_of' support, and silently mishandling same-table field-vs-field
    comparisons that need `FlatColumnRef` wrapping (see `_condition_from_json`).
    Raises `QueryError` (not `QueryLangError` -- there's no parsing here,
    only already-parsed JSON) on a malformed condition; callers building
    `where` from raw, untrusted client JSON (as opposed to this module's own
    `parse_expr_for_spec` output, always well-formed by construction) are
    responsible for their own leaf-shape validation first -- see
    `object_query.py`'s `_validate_leaf_condition` for what that needs to
    cover that this function intentionally doesn't re-check.
    """
    asts = [_node_from_json(condition, spec) for condition in conditions]
    return asts[0] if len(asts) == 1 else And(*asts)


def _node_from_json(node: dict, spec: ObjectTypeSpec) -> Any:
    """One `parse_expr`-shaped node -- a leaf condition, or an `{"and"/"or":
    [...]}`/`{"not": node}`/`{"exists": {...}}` combinator -- translated to a
    `query.py` boolean expression (`Eq`/`Lt`/`In`/... for a leaf, `And`/`Or`/
    `Not`/`Exists` for a combinator), recursing into each child the same way.
    `"exists"`'s `relationship` resolving to `Backlinks` (rather than an
    ordinary `Collection`) routes its optional `where` through
    `_backlink_condition_from_json` instead of `where_list_to_ast` -- a
    `Backlinks` condition is never a general boolean tree (see
    `BacklinkClassFilter`'s docstring in query.py), so it needs no
    `collection.target` to resolve against (it has none). `"any"` is the
    array-path counterpart: no `resolve_collection` lookup (there's no
    collection name to resolve, just a schema-validated path), so
    `resolve_any_path` derives the synthetic element `ObjectTypeSpec`
    `where` resolves against instead of a `Collection.target` -- see
    `JsonArrayExists`'s own docstring in query.py for why this needs no
    special condition-resolution handling despite that.
    """
    if "and" in node:
        return And(*(_node_from_json(child, spec) for child in node["and"]))
    if "or" in node:
        return Or(*(_node_from_json(child, spec) for child in node["or"]))
    if "not" in node:
        return Not(_node_from_json(node["not"], spec))
    if "exists" in node:
        payload = node["exists"]
        collection = resolve_collection(spec, payload["relationship"])
        if "where" not in payload:
            condition = None
        elif isinstance(collection, Backlinks):
            condition = _backlink_condition_from_json(payload["where"])
        else:
            condition = where_list_to_ast(payload["where"], _collection_condition_spec(collection))
        where = payload.get("where") or []
        # `any(c in ancestors(...) for c in children)`: see `Exists.stored_handles`
        stored = len(where) == 1 and bool(where[0].get("existing_handles"))
        return Exists(collection, condition, stored_handles=stored)
    if "any" in node:
        payload = node["any"]
        array_ref, element_spec = resolve_any_path(spec, payload["path"])
        condition = where_list_to_ast(payload["where"], element_spec) if "where" in payload else None
        return JsonArrayExists(array_ref, element_spec, condition)
    return _condition_from_json(node, spec)


def compile_expr_for_spec(spec: ObjectTypeSpec, expr: str, env: Optional[Mapping[str, EnvValue]] = None, functions: Iterable[Any] = ()) -> Any:
    """Parse and translate a where-expression string into a `query.py` `where`
    AST (a single comparison, or an `And`/`Or` tree of them), ready for
    `compile_query`/`compile_count_query`. For callers that already have
    `spec` -- see `parse_expr_for_spec`.
    """
    conditions = parse_expr_for_spec(spec, expr, env, functions)
    return where_list_to_ast(conditions, spec)


def compile_expr(
    namespace: str, expr: str, env: Optional[Mapping[str, EnvValue]] = None,
    functions: Iterable[Any] = (),
) -> Tuple[ObjectTypeSpec, Any]:
    """Parse and translate a where-expression string into `(spec, where)`,
    ready to pass straight to `compile_query(spec, Query(where=where), ...)`.

    >>> spec, where = compile_expr("person", "gender == 1")
    >>> where
    Eq('gender', 1)

    Field-vs-field paths on both sides of a comparison work the same way
    `object_query.py` resolves them -- e.g. `"mother.death.date.sortval <
    father.death.date.sortval"` becomes `Lt(RelatedObject(...), RelatedObject(...))`.
    """
    spec = resolve_namespace(namespace)
    return spec, compile_expr_for_spec(spec, expr, env, functions)


# --- select entries ----------------------------------------------------------


#: Separator between a `select` entry's expression and its response-key
#: alias (`"birth.place.title as birthplace"`). Not valid inside a Python
#: expression, so it's split off before `ast.parse` ever sees the text --
#: the same reason SQL needs a keyword here rather than an operator.
_SELECT_ALIAS_SEPARATOR = " as "


def parse_select_entry(
    spec: ObjectTypeSpec, entry: str, env: Optional[Mapping[str, EnvValue]] = None,
    functions: Iterable[Any] = (),
) -> Tuple[SelectRef, str]:
    """Parse one `select` entry string into `(column_ref, response_key)`.

    The entry is a column expression in the same "almost Python" grammar
    `where_expr` uses for a comparison's column side -- a flat column
    (`gramps_id`), a JSON path (`primary_name.surname_list[0].surname`), a
    path crossing relationships (`birth.place.title`), or a
    `count(relationship[, condition])` call -- optionally followed by
    `as <key>` to name it in the response.

    Without an alias the key is `default_ref_key`'s canonical spelling of
    the reference, which for every path is the path text itself (a link
    written on its own, `birth`, keeps that spelling rather than the
    `birth.handle` it means). A
    `count(...)` entry has no path to derive a name from, so it falls back
    to its own source text (`"count(events)"`); an explicit alias is the
    way to get a tidier key than that.

    Deliberately not a general expression parser -- `select` takes column
    references, not arithmetic or comparisons, matching what `SelectRef`
    can actually represent. Anything else fails here rather than compiling
    into something surprising.

    `env` supplies `Env.NAME` values, as for `parse_expr_for_spec` -- e.g.
    in a `count(...)` condition: `count(events, description == Env.D)`.
    """
    text = entry.strip()
    if not text:
        raise QueryLangError("empty select entry")
    alias = None
    if _SELECT_ALIAS_SEPARATOR in text:
        text, _, alias = text.partition(_SELECT_ALIAS_SEPARATOR)
        text, alias = text.strip(), alias.strip()
        if not text or not alias:
            raise QueryLangError(
                f"malformed select alias in {entry!r} -- expected "
                f"'<column> as <key>'"
            )
        if _SELECT_ALIAS_SEPARATOR in alias or not alias.isidentifier():
            raise QueryLangError(
                f"invalid select alias {alias!r} in {entry!r} -- a response key "
                f"must be a plain name"
            )

    try:
        node = ast.parse(text, mode="eval").body
    except SyntaxError as error:
        raise _syntax_error(f"could not parse select entry", text, error) from error

    try:
        with _quoting(text):
            ref = json_column_to_ref(
                _translate_column_or_computed(
                    _desugar_comprehensions(_substitute(node, env, functions)), spec
                ),
                spec,
            )
    except (QueryLangError, QueryError) as error:
        raise QueryLangError(f"invalid select entry {entry!r}: {error}") from error

    if alias is not None:
        return ref, alias
    try:
        key = default_ref_key(ref)
        # A link written on its own (`birth`) means `birth.handle`, but its
        # key is what was written, as `place`'s is on an Event.
        return ref, text if key == f"{text}.handle" else key
    except QueryError:
        # No path to name it after (a `count(...)` entry) -- fall back to
        # the entry's own text, whitespace-normalized. Not pretty as a
        # response key, but it's what the caller wrote, it can't collide
        # with a differently-written entry, and two counts over the same
        # collection with different conditions stay distinct (which a
        # derived name like `events_count` would not). An explicit
        # `as <key>` is still the way to get a tidy name.
        return ref, " ".join(text.split())


def parse_order_by_entry(
    spec: ObjectTypeSpec, entry: str, env: Optional[Mapping[str, EnvValue]] = None,
    functions: Iterable[Any] = (),
) -> OrderBy:
    """Parse one `order_by` entry string into an `OrderBy`.

    The entry is a column reference written as it would be in `select` --
    a flat column (`surname`), a path (`birth.date.sortval`), or a
    `count(...)`/`len(...)` -- sorted ascending, or descending with a
    leading `-`:

    >>> from gramps_object_query_language.query import PERSON
    >>> parse_order_by_entry(PERSON, "-birth.date.sortval")
    OrderBy(column=RelatedObject(...), direction='desc')

    An `as` alias means nothing for a sort, so it's rejected rather than
    ignored. `env` supplies `Env.NAME` values, as in `parse_select_entry`.
    """
    text = entry.strip()
    direction = "asc"
    if text.startswith("-"):
        text, direction = text[1:].strip(), "desc"
    if not text:
        raise QueryLangError(f"empty order_by entry {entry!r}")
    if _SELECT_ALIAS_SEPARATOR in f" {text} ":
        raise QueryLangError(f"invalid order_by entry {entry!r}: 'as' has no meaning in order_by")
    try:
        node = ast.parse(text, mode="eval").body
    except SyntaxError as error:
        raise _syntax_error(f"could not parse order_by entry", text, error) from error
    try:
        with _quoting(text):
            ref = json_column_to_ref(
                _translate_column_or_computed(
                    _desugar_comprehensions(_substitute(node, env, functions)), spec
                ),
                spec,
            )
    except (QueryLangError, QueryError) as error:
        raise QueryLangError(f"invalid order_by entry {entry!r}: {error}") from error
    return OrderBy(ref, direction)


def parse_order_by(
    spec: ObjectTypeSpec, entries: Sequence[str], env: Optional[Mapping[str, EnvValue]] = None,
    functions: Iterable[Any] = (),
) -> List[OrderBy]:
    """Parse an `order_by` list of entry strings (see `parse_order_by_entry`),
    most significant first, ready for `Query(order_by=...)`.

    >>> from gramps_object_query_language.query import PERSON
    >>> parse_order_by(PERSON, ["surname", "given_name", "-birth.date.sortval"])
    """
    return [parse_order_by_entry(spec, entry, env, functions) for entry in entries]


def parse_select(
    spec: ObjectTypeSpec, entries: Sequence[str], env: Optional[Mapping[str, EnvValue]] = None,
    functions: Iterable[Any] = (),
) -> List[Tuple[SelectRef, str]]:
    """Parse a `select` list of entry strings into `(column_ref, key)` pairs,
    ready for `Query(select=[ref, ...])` plus the response keys to zip each
    result row against.

    >>> from gramps_object_query_language.query import PERSON
    >>> parse_select(PERSON, ["handle", "birth.place.title as birthplace"])
    [('handle', 'handle'), (RelatedObject(...), 'birthplace')]

    Duplicate response keys are rejected: two entries writing to the same
    key would silently drop one of them from every result row, and which
    one won would depend on nothing the caller can see.
    """
    parsed = [parse_select_entry(spec, entry, env, functions) for entry in entries]
    seen: set = set()
    for _, key in parsed:
        if key in seen:
            raise QueryLangError(f"duplicate select key: {key!r}")
        seen.add(key)
    return parsed
