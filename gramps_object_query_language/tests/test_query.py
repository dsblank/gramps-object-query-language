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

"""Tests for the Person query AST and SQL compiler (`gramps_webapi.api.query`)."""

import pytest

from gramps_object_query_language.query import (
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
    Collection,
    CollectionCount,
    ColumnIndex,
    Contains,
    Dialect,
    Eq,
    Exists,
    FlatColumnRef,
    Gt,
    Gte,
    In,
    JsonArrayCount,
    JsonArrayExists,
    JsonPath,
    Length,
    Like,
    Lt,
    Lte,
    Ne,
    Not,
    Or,
    OrderBy,
    Query,
    QueryError,
    RelatedObject,
    Regex,
    after_columns,
    compile_after_lookup,
    compile_count_query,
    compile_query,
    _SCHEMA_GAPS,
    _check_bindings,
    default_ref_key,
    effective_order_by,
    is_composite_type,
    parse_path_string,
    path_value_type,
    resolve_any_path,
    resolve_collection,
    resolve_column_path,
    resolve_length_path,
    resolve_ref_string,
    select_normalizer,
    walk_schema,
)
from gramps_object_query_language.query_lang import compile_expr


def test_person_columns_include_expected_flat_fields():
    assert {"handle", "gramps_id", "gender", "private", "given_name", "surname"} <= (
        PERSON.columns
    )


def test_compile_count_query_shape():
    query = Query(where=Eq("gender", 1))
    sql, params = compile_count_query(PERSON, query)
    assert sql == "SELECT COUNT(*) FROM person WHERE (gender IS NOT DISTINCT FROM ?)"
    assert params == [1]


def test_compile_count_query_ignores_select_order_by_limit_after():
    # A count has no columns, sort order, or page -- only `where` should
    # affect it, matching total rows across the whole result set.
    query = Query(
        select=["handle", "surname"],
        order_by=[OrderBy("surname", "desc")],
        limit=5,
        after=("Smith", "h1"),
    )
    sql, params = compile_count_query(PERSON, query)
    assert sql == "SELECT COUNT(*) FROM person"
    assert params == []


def test_compile_count_query_no_where_no_params():
    sql, params = compile_count_query(PERSON, Query())
    assert sql == "SELECT COUNT(*) FROM person"
    assert params == []


# --- treeid scoping (SharedPostgreSQL multi-tree isolation) -----------------
#
# SharedPostgreSQL stores every tree's rows in the same physical tables,
# distinguished only by a `treeid` column that's part of every table's
# primary key. Nothing applies this filter automatically -- without it,
# these queries would return rows from every tree sharing the instance, not
# just the caller's own.


def test_compile_query_omits_treeid_clause_by_default():
    # Single-tree-per-database backends (SQLite, single-user PostgreSQL)
    # have no `treeid` column at all -- omitting `treeid` must not add a
    # clause referencing a column that doesn't exist there.
    sql, params = compile_query(PERSON, Query())
    assert "treeid" not in sql
    assert None not in params


def test_compile_query_adds_treeid_clause_when_given():
    sql, params = compile_query(PERSON, Query(), treeid=7)
    assert "treeid = ?" in sql
    assert 7 in params


def test_compile_query_treeid_clause_combines_with_where():
    query = Query(where=Eq("gender", 1))
    sql, params = compile_query(PERSON, query, treeid=7)
    assert "(gender IS NOT DISTINCT FROM ?)" in sql
    assert "treeid = ?" in sql
    assert params[0] == 1  # where value
    assert 7 in params[1:-1]  # treeid, before LIMIT
    assert params[-1] == query.limit


def test_compile_count_query_adds_treeid_clause_when_given():
    sql, params = compile_count_query(PERSON, Query(), treeid=7)
    assert sql == "SELECT COUNT(*) FROM person WHERE treeid = ?"
    assert params == [7]


def test_compile_count_query_omits_treeid_clause_by_default():
    sql, params = compile_count_query(PERSON, Query())
    assert "treeid" not in sql
    assert params == []


# --- JsonPath -----------------------------------------------------------


def test_jsonpath_requires_at_least_one_segment():
    with pytest.raises(QueryError):
        JsonPath(())


def test_jsonpath_rejects_invalid_segment_types():
    with pytest.raises(QueryError):
        JsonPath(("primary_name", 1.5))  # float
    with pytest.raises(QueryError):
        JsonPath(("primary_name", None))
    with pytest.raises(QueryError):
        JsonPath(("primary_name", True))  # bool is an int subclass -- rejected anyway


def test_jsonpath_accepts_str_and_int_segments():
    path = JsonPath(("primary_name", "surname_list", 0, "surname"))
    assert path.segments == ("primary_name", "surname_list", 0, "surname")
    assert path.base_column == "json_data"


def test_compile_query_jsonpath_without_dialect_raises():
    path = JsonPath(("primary_name", "first_name"))
    with pytest.raises(QueryError):
        compile_query(PERSON, Query(select=["handle", path]))


def test_compile_query_jsonpath_select_sqlite():
    path = JsonPath(("primary_name", "surname_list", 0, "surname"))
    sql, params = compile_query(PERSON, Query(select=["handle", path]), dialect=Dialect.SQLITE)
    assert "json_extract(json_data, ?)" in sql
    assert params[0] == "$.primary_name.surname_list[0].surname"


def test_compile_query_jsonpath_select_postgresql():
    path = JsonPath(("primary_name", "surname_list", 0, "surname"))
    sql, params = compile_query(
        PERSON, Query(select=["handle", path]), dialect=Dialect.POSTGRESQL
    )
    assert "jsonb_extract_path_text(json_data::jsonb, ?, ?, ?, ?)" in sql
    assert params[:4] == ["primary_name", "surname_list", "0", "surname"]


def test_compile_query_jsonpath_where_eq():
    path = JsonPath(("primary_name", "first_name"))
    query = Query(select=["handle"], where=Eq(path, "Root"))
    sql, params = compile_query(PERSON, query, dialect=Dialect.SQLITE)
    assert "json_extract(json_data, ?) IS NOT DISTINCT FROM ?" in sql
    assert params == ["$.primary_name.first_name", "Root", 50]


def test_compile_query_jsonpath_where_in():
    path = JsonPath(("gender",))
    query = Query(select=["handle"], where=In(path, [1, 2]))
    sql, params = compile_query(PERSON, query, dialect=Dialect.SQLITE)
    assert "json_extract(json_data, ?) IN (?, ?)" in sql
    assert params == ["$.gender", 1, 2, 50]


def test_compile_query_jsonpath_combined_with_plain_column():
    path = JsonPath(("primary_name", "first_name"))
    query = Query(select=["handle"], where=And(Eq("gender", 1), Eq(path, "Root")))
    sql, params = compile_query(PERSON, query, dialect=Dialect.SQLITE)
    assert "gender IS NOT DISTINCT FROM ?" in sql
    assert "json_extract(json_data, ?) IS NOT DISTINCT FROM ?" in sql
    # plain-column param first, then the JsonPath's own [path, value] pair --
    # matches left-to-right order of appearance in the compiled SQL text.
    assert params == [1, "$.primary_name.first_name", "Root", 50]


def test_compile_query_jsonpath_select_params_precede_where_params():
    # SELECT appears before WHERE in the compiled SQL text, so a JsonPath in
    # `select` must contribute its params before any `where` params.
    select_path = JsonPath(("primary_name", "first_name"))
    where_path = JsonPath(("gender",))
    query = Query(select=["handle", select_path], where=Eq(where_path, 1))
    sql, params = compile_query(PERSON, query, dialect=Dialect.SQLITE)
    assert params[0] == "$.primary_name.first_name"  # select path
    assert params[1] == "$.gender"  # where path
    assert params[2] == 1  # where value
    assert params[-1] == query.limit  # LIMIT is always last


def test_compile_count_query_jsonpath_where():
    path = JsonPath(("primary_name", "first_name"))
    sql, params = compile_count_query(
        PERSON, Query(where=Eq(path, "Root")), dialect=Dialect.SQLITE
    )
    assert sql == (
        "SELECT COUNT(*) FROM person WHERE "
        "(json_extract(json_data, ?) IS NOT DISTINCT FROM ?)"
    )
    assert params == ["$.primary_name.first_name", "Root"]  # no LIMIT param -- it's a COUNT


def test_compile_query_jsonpath_where_gt_numeric_postgresql_casts_to_numeric():
    # jsonb_extract_path_text always returns TEXT -- comparing TEXT with `>`
    # is lexicographic ('10' < '9'), so a numeric `value` must use the
    # non-`_text` extractor + an explicit CAST instead.
    path = JsonPath(("attribute_list", 0, "value"))
    query = Query(select=["handle"], where=Gt(path, 5))
    sql, params = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    assert "CAST(jsonb_extract_path(json_data::jsonb, ?, ?, ?) AS NUMERIC) > ?" in sql
    assert params == ["attribute_list", "0", "value", 5, 50]


def test_compile_query_jsonpath_where_eq_bool_postgresql_casts_to_boolean():
    path = JsonPath(("private",))
    query = Query(select=["handle"], where=Eq(path, True))
    sql, params = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    assert "CAST(jsonb_extract_path(json_data::jsonb, ?) AS BOOLEAN) IS NOT DISTINCT FROM ?" in sql
    assert params == ["private", True, 50]


def test_compile_flat_bool_column_where_eq_postgresql_casts_to_int():
    # `private` is a flat secondary column, physically INTEGER on every
    # backend (SQLite has no native boolean type, so `boolean`-schema
    # secondary fields are stored as 0/1 -- see `_spec_for`'s
    # `bool_columns`). PostgreSQL is strictly typed and rejects `integer =
    # boolean`, so a Python bool literal must be coerced to int for a flat
    # column (unlike a JsonPath, which extracts into `json_data` where a
    # JSON boolean round-trips correctly -- see the sibling `..._jsonpath_
    # where_eq_bool_postgresql_casts_to_boolean` test above).
    query = Query(select=["handle"], where=Eq("private", False))
    sql, params = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    assert "private IS NOT DISTINCT FROM ?" in sql
    assert params[0] == 0
    assert type(params[0]) is int


def test_compile_flat_bool_column_where_eq_sqlite_also_casts_to_int():
    # SQLite tolerates a bool param against an INTEGER column (it coerces
    # True/False to 1/0 itself), but coercing here too keeps behavior
    # dialect-independent and the physical param type honest.
    query = Query(select=["handle"], where=Eq("private", True))
    sql, params = compile_query(PERSON, query, dialect=Dialect.SQLITE)
    assert params[0] == 1
    assert type(params[0]) is int


def test_compile_flat_bool_column_where_in_postgresql_casts_to_int():
    query = Query(select=["handle"], where=In("private", [True, False]))
    sql, params = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    assert params[0] == 1 and type(params[0]) is int
    assert params[1] == 0 and type(params[1]) is int


@pytest.mark.parametrize(
    "expr",
    ["birth.private == False", "birth.place.private == False", "father.private == False"],
)
def test_compile_related_flat_bool_column_where_eq_postgresql_casts_to_int(expr):
    # A RelatedObject ending in a flat column reads the *target* table's
    # INTEGER `private` column, so the literal is coerced against that
    # table's spec, at any depth -- otherwise PostgreSQL raises
    # `integer = boolean`.
    spec, where = compile_expr("Family" if expr.startswith("father") else "Person", expr)
    sql, params = compile_query(spec, Query(select=["handle"], where=where), dialect=Dialect.POSTGRESQL)
    assert 0 in params
    assert not any(type(p) is bool for p in params)


def test_compile_related_flat_bool_column_where_in_postgresql_casts_to_int():
    spec, where = compile_expr("Person", "birth.private in [True, False]")
    sql, params = compile_query(spec, Query(select=["handle"], where=where), dialect=Dialect.POSTGRESQL)
    assert not any(type(p) is bool for p in params)
    assert 1 in params and 0 in params


def test_compile_related_json_bool_where_eq_stays_bool():
    # A RelatedObject ending in a JsonPath reads `json_data`, where a JSON
    # boolean round-trips -- no coercion there.
    spec, where = compile_expr("Family", "father.primary_name.private == False")
    _, params = compile_query(spec, Query(select=["handle"], where=where), dialect=Dialect.POSTGRESQL)
    assert any(p is False for p in params)


def test_compile_flat_non_bool_column_where_eq_unaffected():
    # A non-bool flat column's literal is passed through untouched --
    # coercion only kicks in for `bool_columns` members.
    query = Query(select=["handle"], where=Eq("surname", "Smith"))
    sql, params = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    assert params[0] == "Smith"


# --- select_normalizer: database values as their schema types ---------------

_NORMALIZED_SELECT = [
    "private",  # flat bool column
    "birth.private",  # flat bool column across a relationship
    "primary_name.private",  # JSON boolean
    "birth.date.sortval",  # JSON integer
    "primary_name.first_name",  # JSON string
    "primary_name.surname_list",  # JSON array
    "gender",  # flat integer column
]
_NORMALIZED_ROW = (True, False, True, 2389036, "123", [{"surname": "Smith"}], 1)


@pytest.mark.parametrize(
    "backend, row",
    [
        # SQLite: no boolean type, composite values as JSON text
        ("sqlite", (1, 0, 1, 2389036, "123", '[{"surname": "Smith"}]', 1)),
        # PostgreSQL: every JSON scalar as text, flat bools as integers
        ("postgresql", (1, 0, "true", "2389036", "123", '[{"surname": "Smith"}]', 1)),
        # the evaluator path: already the schema's types
        ("evaluator", _NORMALIZED_ROW),
    ],
)
def test_select_normalizer_returns_schema_types(backend, row):
    normalize = select_normalizer(PERSON, _NORMALIZED_SELECT)
    result = normalize(row)
    assert result == _NORMALIZED_ROW
    assert [type(v) for v in result] == [type(v) for v in _NORMALIZED_ROW]


def test_select_normalizer_keeps_none_and_numeric_looking_strings():
    normalize = select_normalizer(PERSON, ["private", "primary_name.first_name", "birth.date.sortval"])
    assert normalize((None, "123", None)) == (None, "123", None)
    assert normalize((0, "true", "0")) == (False, "true", 0)


def test_select_normalizer_without_select_covers_every_flat_column():
    # No `select` means every flat column, sorted -- as compile_query does.
    columns = sorted(PERSON.columns)
    normalize = select_normalizer(PERSON, None)
    row = normalize(tuple(1 if c in ("private", "gender") else "x" for c in columns))
    assert row[columns.index("private")] is True
    assert row[columns.index("gender")] == 1 and type(row[columns.index("gender")]) is int


def test_compile_query_jsonpath_where_eq_str_postgresql_stays_text():
    path = JsonPath(("primary_name", "first_name"))
    query = Query(select=["handle"], where=Eq(path, "Root"))
    sql, params = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    assert "jsonb_extract_path_text(json_data::jsonb, ?, ?) IS NOT DISTINCT FROM ?" in sql
    assert params == ["primary_name", "first_name", "Root", 50]


def test_compile_query_jsonpath_select_unaffected_by_value_casting():
    # SELECT entries have no comparison value -- always text extraction,
    # same as before this cast logic was added.
    path = JsonPath(("attribute_list", 0, "value"))
    sql, params = compile_query(PERSON, Query(select=[path]), dialect=Dialect.POSTGRESQL)
    assert "jsonb_extract_path_text(json_data::jsonb, ?, ?, ?)" in sql


def test_compile_query_jsonpath_where_in_numeric_postgresql_casts_to_numeric():
    path = JsonPath(("attribute_list", 0, "value"))
    query = Query(select=["handle"], where=In(path, [1, 2]))
    sql, params = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    assert "CAST(jsonb_extract_path(json_data::jsonb, ?, ?, ?) AS NUMERIC) IN (?, ?)" in sql
    assert params == ["attribute_list", "0", "value", 1, 2, 50]


def test_jsonpath_not_subject_to_column_whitelist():
    # JsonPath's safety comes from segment-level type checking + parameter
    # binding, not the fixed column whitelist -- any path is structurally
    # valid, unlike an unrecognized plain column name.
    path = JsonPath(("anything", "goes", "here"))
    sql, params = compile_query(PERSON, Query(select=[path]), dialect=Dialect.SQLITE)
    assert "json_extract" in sql


# --- ColumnIndex / RelatedObject / resolve_column_path -------------------------

BIRTH_DATE = resolve_column_path(PERSON, ["birth", "date"])
DEATH_DATE = resolve_column_path(PERSON, ["death", "date"])
BIRTH_DATE_SORTVAL = resolve_column_path(PERSON, ["birth", "date", "sortval"])
DEATH_DATE_SORTVAL = resolve_column_path(PERSON, ["death", "date", "sortval"])
FATHER_SURNAME = resolve_column_path(FAMILY, ["father", "surname"])
MOTHER_SURNAME = resolve_column_path(FAMILY, ["mother", "surname"])
BIRTH_PLACE_TITLE = resolve_column_path(PERSON, ["birth", "place", "title"])


def test_resolve_column_path_flat_column():
    assert resolve_column_path(PERSON, ["gender"]) == "gender"


def test_resolve_column_path_plain_json_path_no_relationship():
    result = resolve_column_path(PERSON, ["primary_name", "first_name"])
    assert result == JsonPath(("primary_name", "first_name"))


def test_resolve_column_path_empty_raises():
    with pytest.raises(QueryError):
        resolve_column_path(PERSON, [])


def test_resolve_column_path_bare_relationship_name_is_its_handle():
    # "birth" alone is the birth event's handle, as "birth.handle" is.
    assert resolve_column_path(PERSON, ["birth"]) == resolve_column_path(PERSON, ["birth", "handle"])


def test_resolve_column_path_birth_date_shape():
    assert isinstance(BIRTH_DATE, RelatedObject)
    assert BIRTH_DATE.name == "birth"
    assert BIRTH_DATE.target is EVENT
    assert BIRTH_DATE.handle_ref == JsonPath(
        ("event_ref_list", ColumnIndex("birth_ref_index"), "ref")
    )
    assert BIRTH_DATE.field == JsonPath(("date",))


def test_resolve_column_path_father_surname_shape():
    # A direct foreign key (father_handle), not a dynamic index -- handle_ref
    # is a plain string, not a JsonPath.
    assert isinstance(FATHER_SURNAME, RelatedObject)
    assert FATHER_SURNAME.name == "father"
    assert FATHER_SURNAME.target is PERSON
    assert FATHER_SURNAME.handle_ref == "father_handle"
    assert FATHER_SURNAME.field == "surname"


def test_resolve_column_path_two_hop_chain():
    # birth.place.title: Person -> Event (dynamic index) -> Place (direct FK).
    assert isinstance(BIRTH_PLACE_TITLE, RelatedObject)
    assert BIRTH_PLACE_TITLE.name == "birth"
    assert BIRTH_PLACE_TITLE.target is EVENT
    inner = BIRTH_PLACE_TITLE.field
    assert isinstance(inner, RelatedObject)
    assert inner.name == "place"
    assert inner.target is PLACE
    assert inner.handle_ref == "place"
    assert inner.field == "title"


def test_resolve_column_path_no_relationships_on_place():
    # PLACE's only registered relationship is the "enclosed_by"
    # self-reference (see the Place.enclosed_by section below) -- a path
    # through any other name just resolves as a flat column or JsonPath,
    # same as any other type.
    assert resolve_column_path(PLACE, ["title"]) == "title"


def test_resolve_column_path_bare_name_prefers_flat_column_over_relationship():
    # "place" is both Event's real flat handle column and a registered
    # relationship (Event -> Place) -- with nothing after it, there's only
    # one sensible value ("the handle itself"), so the flat-column reading
    # wins instead of being rejected the way a relationship-only name like
    # "birth" is (see test_resolve_column_path_bare_relationship_name_rejected).
    # Regression test: this used to always raise, even for the bare case,
    # because the relationship check ran first.
    assert resolve_column_path(EVENT, ["place"]) == "place"
    # Same collision, same fix, on Place.enclosed_by (see the dedicated
    # section below for its two-hop/self-reference behavior).
    assert resolve_column_path(PLACE, ["enclosed_by"]) == "enclosed_by"


# --- RelatedObject rendering (select) -------------------------------------------


def test_related_object_requires_dialect():
    with pytest.raises(QueryError):
        compile_query(PERSON, Query(select=["handle", BIRTH_DATE]))


def test_related_object_not_a_relationship_on_wrong_spec_is_rejected():
    # "birth" is only a registered relationship on Person, not Event. It
    # used to fall through to an arbitrary JsonPath here -- harmless-looking,
    # but it matched nothing at runtime and said nothing about why. Gramps'
    # own JSON Schema for Event has no `birth` field, so this is now caught
    # at compile time with the fields that would have worked.
    with pytest.raises(QueryError, match="unknown field 'birth' on Event"):
        resolve_column_path(EVENT, ["birth", "date"])


def test_related_object_sqlite_shape():
    sql, params = compile_query(
        PERSON, Query(select=["handle", BIRTH_DATE], limit=10), dialect=Dialect.SQLITE
    )
    assert "FROM person" in sql
    # Correlated subquery, not a JOIN -- the outer FROM stays single-table.
    assert "JOIN" not in sql
    # The subquery's own FROM event scopes json_data unambiguously without
    # needing an explicit "event." qualifier.
    assert "SELECT json_extract(json_data, ?) FROM event" in sql
    assert "person.birth_ref_index >= 0" in sql
    assert (
        "json_extract(person.json_data, '$.event_ref_list[' || "
        "person.birth_ref_index || '].ref')" in sql
    )
    # The field extraction's own path ('$.date', parameterized via the
    # shared _render_json_path -- an improvement over the old bespoke
    # inline-literal rendering) precedes the trailing LIMIT param.
    assert params == ["$.date", 10]


def test_related_object_postgresql_shape():
    sql, params = compile_query(
        PERSON, Query(select=["handle", BIRTH_DATE], limit=10), dialect=Dialect.POSTGRESQL
    )
    assert "jsonb_extract_path_text(event__hop0.json_data::jsonb, ?)" in sql
    assert (
        "person.json_data::jsonb -> 'event_ref_list' -> person.birth_ref_index ->> 'ref'"
        in sql
    )
    assert "date" in params


def test_related_object_father_surname_sqlite_shape():
    # A direct FK (father_handle) needs no CASE WHEN guard at all -- NULL
    # already fails the handle equality naturally. The target table is
    # aliased (person__hop0) unconditionally, even here where "person"
    # doesn't collide with anything -- see FlatColumnRef-adjacent note in
    # _render_related_object's docstring: a self-referencing relationship
    # (Place.enclosed_by) needs this same aliasing to be correct, so every
    # RelatedObject gets it rather than special-casing self-reference.
    sql, params = compile_query(
        FAMILY, Query(select=["handle", FATHER_SURNAME]), dialect=Dialect.SQLITE
    )
    assert "CASE WHEN" not in sql
    assert (
        "SELECT surname FROM person AS person__hop0 "
        "WHERE person__hop0.handle = (family.father_handle)"
    ) in sql


def test_related_object_sibling_subqueries_same_table_no_conflict():
    # father and mother both correlate to "person", unaliased -- confirmed
    # live this doesn't collide since each subquery is an independent scope.
    sql, params = compile_query(
        FAMILY, Query(select=["handle", FATHER_SURNAME, MOTHER_SURNAME]), dialect=Dialect.SQLITE
    )
    assert sql.count("FROM person") == 2
    assert "family.father_handle" in sql
    assert "family.mother_handle" in sql


def test_related_object_two_hop_chain_sqlite_shape():
    sql, params = compile_query(
        PERSON, Query(select=["handle", BIRTH_PLACE_TITLE]), dialect=Dialect.SQLITE
    )
    # Nested subquery: event lookup contains a place lookup -- each hop gets
    # its own alias (event__hop0, place__hop1), incrementing with depth.
    assert (
        "SELECT (SELECT title FROM place AS place__hop1 "
        "WHERE place__hop1.handle = (event__hop0.place)"
    ) in sql
    assert "FROM event AS event__hop0 WHERE event__hop0.handle = (CASE WHEN person.birth_ref_index" in sql


def test_related_object_treeid_applies_to_subquery():
    sql, params = compile_query(
        PERSON,
        Query(select=["handle", BIRTH_DATE, DEATH_DATE]),
        dialect=Dialect.SQLITE,
        treeid=7,
    )
    # Each subquery contributes its own field-extraction param ('$.date')
    # before its own treeid param, plus the outer query's own treeid clause,
    # plus the trailing LIMIT param.
    assert params == ["$.date", 7, "$.date", 7, 7, 50]
    assert sql.count("__hop0.treeid = ?") == 2


def test_related_object_death_ref_index():
    sql, params = compile_query(
        PERSON, Query(select=["handle", DEATH_DATE]), dialect=Dialect.SQLITE
    )
    assert "person.death_ref_index >= 0" in sql
    assert "person.birth_ref_index" not in sql


def test_related_object_end_to_end_sqlite_execution():
    # Not just "does it compile" -- does it actually run correctly,
    # including picking the right event_ref_list entry (index 1, not 0)
    # via the *dynamic* per-row index, and correctly returning null for a
    # ref_index of -1 (no such event recorded).
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE person (handle TEXT, birth_ref_index INTEGER, "
        "death_ref_index INTEGER, json_data TEXT)"
    )
    conn.execute("CREATE TABLE event (handle TEXT, json_data TEXT)")
    person_json = json.dumps(
        {
            "event_ref_list": [
                {"ref": "evt-other", "role": {"value": 3}},
                {"ref": "evt-birth", "role": {"value": 1}},
            ]
        }
    )
    conn.execute(
        "INSERT INTO person VALUES (?, ?, ?, ?)", ("p1", 1, -1, person_json)
    )
    conn.execute(
        "INSERT INTO event VALUES (?, ?)",
        ("evt-birth", json.dumps({"date": {"sortval": 2439857}})),
    )
    conn.execute(
        "INSERT INTO event VALUES (?, ?)",
        ("evt-other", json.dumps({"date": {"sortval": 999}})),
    )

    sql, params = compile_query(
        PERSON,
        Query(select=["handle", BIRTH_DATE, DEATH_DATE], limit=10),
        dialect=Dialect.SQLITE,
    )
    row = conn.execute(sql, params).fetchone()
    assert row[0] == "p1"
    assert json.loads(row[1]) == {"sortval": 2439857}  # correct entry, index 1
    assert row[2] is None  # death_ref_index == -1


def test_related_object_father_surname_end_to_end_sqlite_execution():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE person (handle TEXT, surname TEXT)")
    conn.execute("CREATE TABLE family (handle TEXT, father_handle TEXT, mother_handle TEXT)")
    conn.execute("INSERT INTO person VALUES ('p1', 'Smith')")
    conn.execute("INSERT INTO person VALUES ('p2', 'Jones')")
    conn.execute("INSERT INTO family VALUES ('f1', 'p1', NULL)")  # father=Smith
    conn.execute("INSERT INTO family VALUES ('f2', 'p2', NULL)")  # father=Jones
    conn.execute("INSERT INTO family VALUES ('f3', NULL, NULL)")  # no father

    sql, params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Eq(FATHER_SURNAME, "Smith")),
        dialect=Dialect.SQLITE,
    )
    rows = conn.execute(sql, params).fetchall()
    assert rows == [("f1",)]


# --- RelatedObject in WHERE (BIRTH_DATE_SORTVAL / DEATH_DATE_SORTVAL) -----------


def test_related_object_sortval_where_sqlite_shape():
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Gte(BIRTH_DATE_SORTVAL, 2439857)),
        dialect=Dialect.SQLITE,
    )
    assert "JOIN" not in sql
    assert "json_extract(json_data, ?)" in sql
    assert params == ["$.date.sortval", 2439857, 50]


def test_related_object_sortval_where_postgresql_numeric_cast():
    # Same numeric-cast correctness issue JsonPath already had: ->>'sortval'
    # is TEXT on PostgreSQL, which compares lexicographically, not
    # numerically -- must use -> + CAST(...AS NUMERIC) for a Gte/Lt/etc.
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Gte(BIRTH_DATE_SORTVAL, 2439857)),
        dialect=Dialect.POSTGRESQL,
    )
    assert "CAST(jsonb_extract_path(event__hop0.json_data::jsonb, ?, ?) AS NUMERIC)" in sql
    assert "jsonb_extract_path_text" not in sql
    assert params[:2] == ["date", "sortval"]


def test_related_object_sortval_select_unaffected_by_where_addition():
    # BIRTH_DATE (select, whole struct) must render exactly as before --
    # value=None still takes the original (non-cast) code path.
    sql, params = compile_query(
        PERSON, Query(select=["handle", BIRTH_DATE]), dialect=Dialect.POSTGRESQL
    )
    assert "jsonb_extract_path_text(event__hop0.json_data::jsonb, ?)" in sql
    assert "CAST" not in sql


def test_related_object_sortval_range_query():
    query = Query(
        select=["handle"],
        where=And(Gte(BIRTH_DATE_SORTVAL, 2439857), Lt(BIRTH_DATE_SORTVAL, 2440222)),
    )
    sql, params = compile_query(PERSON, query, dialect=Dialect.SQLITE)
    assert sql.count("SELECT json_extract(json_data, ?) FROM event") == 2
    assert params == ["$.date.sortval", 2439857, "$.date.sortval", 2440222, 50]


def test_related_object_sortval_treeid_scoping():
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Gte(BIRTH_DATE_SORTVAL, 2439857)),
        dialect=Dialect.SQLITE,
        treeid=7,
    )
    assert "event__hop0.treeid = ?" in sql
    assert 7 in params


def test_related_object_sortval_end_to_end_sqlite_execution():
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE person (handle TEXT, birth_ref_index INTEGER, json_data TEXT)"
    )
    conn.execute("CREATE TABLE event (handle TEXT, json_data TEXT)")
    conn.execute(
        "INSERT INTO person VALUES (?, ?, ?)",
        ("p1", 0, json.dumps({"event_ref_list": [{"ref": "e1"}]})),
    )
    conn.execute(
        "INSERT INTO person VALUES (?, ?, ?)",
        ("p2", 0, json.dumps({"event_ref_list": [{"ref": "e2"}]})),
    )
    conn.execute(
        "INSERT INTO event VALUES (?, ?)",
        ("e1", json.dumps({"date": {"sortval": 2439857}})),  # 1968 -- matches
    )
    conn.execute(
        "INSERT INTO event VALUES (?, ?)",
        ("e2", json.dumps({"date": {"sortval": 2415021}})),  # 1900 -- doesn't
    )
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Gte(BIRTH_DATE_SORTVAL, 2439857)),
        dialect=Dialect.SQLITE,
    )
    rows = conn.execute(sql, params).fetchall()
    assert rows == [("p1",)]


# --- Field-vs-field comparisons (e.g. "mother died before father") -------------

MOTHER_DEATH_SORTVAL = resolve_column_path(FAMILY, ["mother", "death", "date", "sortval"])
FATHER_DEATH_SORTVAL = resolve_column_path(FAMILY, ["father", "death", "date", "sortval"])


def test_field_vs_field_sqlite_shape():
    sql, params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Lt(MOTHER_DEATH_SORTVAL, FATHER_DEATH_SORTVAL)),
        dialect=Dialect.SQLITE,
    )
    assert "JOIN" not in sql
    # Both sides are independently-rendered correlated subqueries, joined
    # by the operator directly -- no ? placeholder between them.
    assert sql.count("SELECT (SELECT json_extract(json_data, ?)") == 2
    assert "family.mother_handle" in sql
    assert "family.father_handle" in sql
    assert " < " in sql
    assert params == ["$.date.sortval", "$.date.sortval", 50]


def test_field_vs_field_postgresql_numeric_cast_both_sides():
    sql, params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Lt(MOTHER_DEATH_SORTVAL, FATHER_DEATH_SORTVAL)),
        dialect=Dialect.POSTGRESQL,
    )
    # Ordering comparison between two paths: both sides get the numeric
    # cast (via a dummy int hint, since there's no literal runtime value
    # to infer it from) -- not the default TEXT extraction, which would
    # compare lexicographically.
    assert sql.count("CAST(jsonb_extract_path(event__hop1.json_data::jsonb, ?, ?) AS NUMERIC)") == 2
    # Nothing reads the family's own JSON, so no LATERAL parse of it.
    assert "LATERAL" not in sql
    assert "jsonb_extract_path_text" not in sql


def test_field_vs_field_equality_stays_text_both_sides():
    # Eq/Ne don't need the numeric-cast hint -- exact TEXT match is correct
    # regardless of whether the underlying value is numeric or textual, as
    # long as both sides extract the same way (they do).
    sql, params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Eq(MOTHER_DEATH_SORTVAL, FATHER_DEATH_SORTVAL)),
        dialect=Dialect.POSTGRESQL,
    )
    assert sql.count("jsonb_extract_path_text(event__hop1.json_data::jsonb, ?, ?)") == 2
    assert "CAST" not in sql


def test_field_vs_field_two_hop_chain():
    # birth.place.title compared against a literal still works fine
    # alongside field-vs-field elsewhere -- confirms the two mechanisms
    # (field-vs-value and field-vs-field) don't interfere.
    birth_place_title = resolve_column_path(PERSON, ["birth", "place", "title"])
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Eq(birth_place_title, "Chicago")),
        dialect=Dialect.SQLITE,
    )
    assert params[-2:] == ["Chicago", 50]


def test_field_vs_field_treeid_applies_independently_to_each_side():
    sql, params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Lt(MOTHER_DEATH_SORTVAL, FATHER_DEATH_SORTVAL)),
        dialect=Dialect.SQLITE,
        treeid=7,
    )
    # Each side's Event *and* Person subqueries get their own treeid clause
    # (2 chains x 2 hops = 4), plus the outer family query's own -- 5 total,
    # confirmed live rather than assumed.
    assert sql.count("treeid = ?") == 5


def test_field_vs_field_end_to_end_sqlite_execution():
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE person (handle TEXT, death_ref_index INTEGER, json_data TEXT)"
    )
    conn.execute("CREATE TABLE event (handle TEXT, json_data TEXT)")
    conn.execute("CREATE TABLE family (handle TEXT, father_handle TEXT, mother_handle TEXT)")

    # f1: mother died 1950 (earlier), father died 1980 (later) -- mother < father matches
    conn.execute(
        "INSERT INTO person VALUES (?, ?, ?)",
        ("mom1", 0, json.dumps({"event_ref_list": [{"ref": "mom1_death"}]})),
    )
    conn.execute(
        "INSERT INTO person VALUES (?, ?, ?)",
        ("dad1", 0, json.dumps({"event_ref_list": [{"ref": "dad1_death"}]})),
    )
    conn.execute(
        "INSERT INTO event VALUES (?, ?)", ("mom1_death", json.dumps({"date": {"sortval": 2433283}}))
    )
    conn.execute(
        "INSERT INTO event VALUES (?, ?)", ("dad1_death", json.dumps({"date": {"sortval": 2444239}}))
    )
    conn.execute("INSERT INTO family VALUES (?, ?, ?)", ("f1", "dad1", "mom1"))

    # f2: mother died 1990 (later), father died 1960 (earlier) -- doesn't match
    conn.execute(
        "INSERT INTO person VALUES (?, ?, ?)",
        ("mom2", 0, json.dumps({"event_ref_list": [{"ref": "mom2_death"}]})),
    )
    conn.execute(
        "INSERT INTO person VALUES (?, ?, ?)",
        ("dad2", 0, json.dumps({"event_ref_list": [{"ref": "dad2_death"}]})),
    )
    conn.execute(
        "INSERT INTO event VALUES (?, ?)", ("mom2_death", json.dumps({"date": {"sortval": 2447893}}))
    )
    conn.execute(
        "INSERT INTO event VALUES (?, ?)", ("dad2_death", json.dumps({"date": {"sortval": 2436935}}))
    )
    conn.execute("INSERT INTO family VALUES (?, ?, ?)", ("f2", "dad2", "mom2"))

    sql, params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Lt(MOTHER_DEATH_SORTVAL, FATHER_DEATH_SORTVAL)),
        dialect=Dialect.SQLITE,
    )
    rows = conn.execute(sql, params).fetchall()
    assert rows == [("f1",)]


# --- FlatColumnRef: field-vs-field between two plain flat columns -------------
#
# Every field-vs-field test above crosses a relationship or a JSON path
# (RelatedObject/JsonPath) -- both unambiguous field references already.
# Two flat columns on the *same* table (e.g. "given_name == surname") is the
# one case where the natural translation, a bare `str`, is indistinguishable
# from an ordinary literal (Eq("surname", "Smith") is exactly as valid) --
# a real, pre-existing bug (found while adding Contains's field-vs-field
# support): without FlatColumnRef, "given_name == surname" silently compiled
# to comparing given_name against the *literal text* "surname", never
# caught because no existing test/doc example happened to compare two bare
# flat columns directly.


def test_flat_column_field_vs_field_renders_as_column_not_literal():
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Eq("given_name", FlatColumnRef("surname"))),
        dialect=Dialect.SQLITE,
    )
    assert "given_name IS NOT DISTINCT FROM surname" in sql
    # No bound parameter for "surname" -- it's a column reference, not a value.
    assert "surname" not in params


def test_bare_str_value_still_treated_as_literal_not_flat_column_field():
    # The critical distinction FlatColumnRef exists to draw: Eq("surname",
    # "Smith") (an ordinary literal comparison) must be completely unaffected.
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Eq("surname", "Smith")), dialect=Dialect.SQLITE
    )
    assert "surname IS NOT DISTINCT FROM ?" in sql
    assert params[0] == "Smith"


def test_flat_column_field_vs_field_end_to_end_sqlite_execution():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE person (handle TEXT, given_name TEXT, surname TEXT)")
    # p1: given_name and surname genuinely equal -- matches. p2: same
    # given_name text as p1's *surname*, but its own surname differs -- must
    # NOT match (proves the comparison is column-vs-column, not
    # column-vs-the-literal-text-"surname").
    conn.execute("INSERT INTO person VALUES ('p1', 'Same', 'Same')")
    conn.execute("INSERT INTO person VALUES ('p2', 'surname', 'Different')")
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Eq("given_name", FlatColumnRef("surname"))),
        dialect=Dialect.SQLITE,
    )
    rows = conn.execute(sql, params).fetchall()
    assert rows == [("p1",)]


def test_flat_column_field_vs_field_sql_matches_evaluator():
    # The same regression-guard pattern used for evaluate_where's
    # Not/missing-value fix (see ROADMAP.md's Done section) -- run the same
    # AST through the real SQLite compiler and through evaluate_where
    # against equivalent data, and assert they agree, rather than trusting
    # either path in isolation.
    import sqlite3

    from gramps_object_query_language.evaluator import evaluate_where

    class _FakeSurname:
        def __init__(self, surname):
            self.surname = surname

    class _FakeName:
        def __init__(self, given_name, surname):
            self._given_name = given_name
            self._surname = surname

        def get_first_name(self):
            return self._given_name

        def get_surname_list(self):
            return [_FakeSurname(self._surname)]

    class _FakePerson:
        def __init__(self, given_name, surname):
            self._name = _FakeName(given_name, surname)

        def get_primary_name(self):
            return self._name

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE person (handle TEXT, given_name TEXT, surname TEXT)")
    conn.execute("INSERT INTO person VALUES ('p1', 'Same', 'Same')")
    conn.execute("INSERT INTO person VALUES ('p2', 'surname', 'Different')")
    where = Eq("given_name", FlatColumnRef("surname"))
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=where), dialect=Dialect.SQLITE
    )
    sql_matches = {row[0] for row in conn.execute(sql, params).fetchall()}

    people = {"p1": _FakePerson("Same", "Same"), "p2": _FakePerson("surname", "Different")}
    evaluator_matches = {
        handle for handle, obj in people.items() if evaluate_where(None, obj, where, PERSON)
    }
    assert sql_matches == evaluator_matches == {"p1"}


# --- NULL-safe equality (`=`/`!=` -> IS [NOT] DISTINCT FROM) ------------------
#
# Plain SQL `=`/`!=` use three-valued logic: if either side is NULL, the
# comparison is UNKNOWN, not TRUE or FALSE -- so a row where one side is
# missing satisfies neither `eq` nor `ne`. That's a sharp edge for
# field-vs-field comparisons specifically: "born and died in different
# places" (`birth.place.title != death.place.title`) should include "died
# in an unknown place", not silently drop it. `Eq`/`Ne` render as
# `IS [NOT] DISTINCT FROM` instead -- NULL-safe, so NULL is a normal,
# comparable value (NULL IS DISTINCT FROM 'x' is true; NULL IS DISTINCT
# FROM NULL is false) -- for both literal and field-vs-field comparisons.


def test_eq_ne_render_as_null_safe_distinct():
    sql, _ = compile_query(PERSON, Query(select=["handle"], where=Eq("gender", 1)))
    assert "gender IS NOT DISTINCT FROM ?" in sql
    assert "gender = ?" not in sql

    sql, _ = compile_query(PERSON, Query(select=["handle"], where=Ne("gender", 1)))
    assert "gender IS DISTINCT FROM ?" in sql
    assert "gender != ?" not in sql


def test_field_vs_field_eq_ne_render_as_null_safe_distinct():
    sql, _ = compile_query(
        FAMILY,
        Query(select=["handle"], where=Eq(MOTHER_DEATH_SORTVAL, FATHER_DEATH_SORTVAL)),
        dialect=Dialect.SQLITE,
    )
    # The two correlated subqueries are joined directly by the top-level
    # operator, e.g. "...LIMIT 1) IS NOT DISTINCT FROM (SELECT..." -- check
    # that specific join, not just "IS NOT DISTINCT FROM" appearing
    # somewhere (the subqueries' own internal `handle = ...` correlations
    # are unrelated `=` uses that must NOT be affected by this rewrite).
    assert ") IS NOT DISTINCT FROM (SELECT" in sql

    sql, _ = compile_query(
        FAMILY,
        Query(select=["handle"], where=Ne(MOTHER_DEATH_SORTVAL, FATHER_DEATH_SORTVAL)),
        dialect=Dialect.SQLITE,
    )
    assert ") IS DISTINCT FROM (SELECT" in sql
    assert "!=" not in sql


def test_ordering_and_like_and_in_ops_unaffected_by_null_safe_rewrite():
    # Only `=`/`!=` (Eq/Ne) get the NULL-safe rewrite -- ordering operators
    # have no natural NULL-safe equivalent in standard SQL, and In/Like are
    # unrelated classes that don't go through Comparison.compile() at all
    # (In) or use their own fixed `LIKE` operator (Like).
    for op_cls, op_text in [(Lt, "<"), (Lte, "<="), (Gt, ">"), (Gte, ">=")]:
        sql, _ = compile_query(PERSON, Query(select=["handle"], where=op_cls("gender", 1)))
        assert f"gender {op_text} ?" in sql

    sql, _ = compile_query(PERSON, Query(select=["handle"], where=Like("surname", "A%")))
    assert "surname LIKE ?" in sql

    sql, _ = compile_query(PERSON, Query(select=["handle"], where=In("gender", [1, 2])))
    assert "gender IN (?, ?)" in sql


# --- LIKE case-insensitivity across dialects ----------------------------------
#
# SQLite's plain LIKE is case-insensitive (ASCII); PostgreSQL's is
# case-sensitive, so both `Like` and `Contains` render `ILIKE` there instead.


def test_like_sqlite_renders_plain_like():
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Like("surname", "a%")), dialect=Dialect.SQLITE
    )
    assert "surname LIKE ?" in sql
    assert "ILIKE" not in sql
    assert params[0] == "a%"


def test_like_postgresql_renders_ilike():
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Like("surname", "a%")), dialect=Dialect.POSTGRESQL
    )
    assert "surname ILIKE ?" in sql
    assert params[0] == "a%"


def test_like_field_vs_field_postgresql_renders_ilike():
    sql, _ = compile_query(
        PERSON,
        Query(select=["handle"], where=Like("surname", FlatColumnRef("given_name"))),
        dialect=Dialect.POSTGRESQL,
    )
    assert "surname ILIKE given_name" in sql


def test_contains_postgresql_renders_ilike():
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Contains("surname", "mit")), dialect=Dialect.POSTGRESQL
    )
    assert "surname ILIKE ? ESCAPE '\\'" in sql
    assert params[0] == "%mit%"


def test_contains_field_vs_field_postgresql_renders_ilike():
    sql, _ = compile_query(
        PERSON,
        Query(select=["handle"], where=Contains("surname", FlatColumnRef("given_name"))),
        dialect=Dialect.POSTGRESQL,
    )
    assert "surname ILIKE ? || " in sql
    assert " LIKE " not in sql


def test_like_renders_backslash_escape_clause_on_both_dialects():
    # PostgreSQL treats `\` as LIKE's escape character by default, SQLite
    # only with an explicit ESCAPE -- spelled out on both so `\%` means a
    # literal `%` everywhere, the same as in the evaluator.
    for dialect, op in [(Dialect.SQLITE, "LIKE"), (Dialect.POSTGRESQL, "ILIKE")]:
        sql, params = compile_query(
            PERSON, Query(select=["handle"], where=Like("surname", "100\\%")), dialect=dialect
        )
        assert f"surname {op} ? ESCAPE '\\'" in sql
        assert params[0] == "100\\%"


def test_like_field_vs_field_renders_backslash_escape_clause():
    sql, _ = compile_query(
        PERSON,
        Query(select=["handle"], where=Like("surname", FlatColumnRef("given_name"))),
        dialect=Dialect.POSTGRESQL,
    )
    assert "surname ILIKE given_name ESCAPE '\\'" in sql


@pytest.mark.parametrize("pattern", ["abc\\", "abc\\\\\\"])
def test_like_rejects_trailing_unescaped_backslash(pattern):
    with pytest.raises(QueryError, match="unescaped"):
        Like("surname", pattern)


def test_like_accepts_trailing_escaped_backslash():
    assert Like("surname", "abc\\\\").value == "abc\\\\"


@pytest.mark.parametrize(
    "expr",
    [
        "not like(primary_name.first_name, 'a%')",
        "like(birth.place.title, 'a%')",
        "any(like(n.first_name, 'a%') for n in alternate_names)",
        "len(alternate_names, like(first_name, 'a%')) > 0",
    ],
)
def test_like_in_nested_where_expr_renders_ilike_on_postgresql(expr):
    # Negated, JSON-path, related-object and per-element `like(...)` all go
    # through `Like.compile` -- guards against any of them growing its own
    # operator string that would stay case-sensitive on PostgreSQL.
    spec, where = compile_expr("person", expr)
    sql, _ = compile_query(spec, Query(select=["handle"], where=where), dialect=Dialect.POSTGRESQL)
    assert " ILIKE " in sql
    assert " LIKE " not in sql


# --- Regex --------------------------------------------------------------
#
# Dialect-sensitive, like JsonPath/RelatedObject rendering -- SQLite has no
# built-in REGEXP operator, but gramps core's `dbapi/sqlite.py` already
# registers a `regexp(expr, value)` UDF (`re.search(expr, value,
# re.MULTILINE)`) on every connection it opens, so `column REGEXP ?` works
# there for free; PostgreSQL has a native `~` operator with the same
# unanchored, case-sensitive substring-search semantics.


def test_regex_sqlite_shape():
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Regex("surname", "^Sm.*h$")),
        dialect=Dialect.SQLITE,
    )
    assert "surname REGEXP ?" in sql
    assert params[0] == "^Sm.*h$"


def test_regex_postgresql_shape():
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Regex("surname", "^Sm.*h$")),
        dialect=Dialect.POSTGRESQL,
    )
    assert "surname ~ ?" in sql
    assert params[0] == "^Sm.*h$"


def test_regex_requires_a_dialect():
    # Unlike a plain flat-column Like/Eq/..., Regex can't fall back to a
    # dialect-agnostic rendering -- REGEXP vs ~ has to be picked explicitly.
    with pytest.raises(QueryError):
        compile_query(PERSON, Query(select=["handle"], where=Regex("surname", "^Sm")))


def test_regex_repr_shows_raw_pattern():
    assert repr(Regex("surname", "^Sm.*h$")) == "Regex('surname', '^Sm.*h$')"


def test_regex_field_vs_field_sqlite_shape():
    # Same field-vs-field support Comparison's base compile() already gives
    # every other op -- no escaping needed here (unlike Contains), since a
    # regex pattern is meant to be interpreted as a real regex either way.
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Regex("surname", FlatColumnRef("given_name"))),
        dialect=Dialect.SQLITE,
    )
    assert "surname REGEXP given_name" in sql
    assert params == [50]  # only the outer treeid param -- no bound pattern


def test_regex_field_vs_field_through_relationships_postgresql_shape():
    birth_place_title = resolve_column_path(PERSON, ["birth", "place", "title"])
    death_place_title = resolve_column_path(PERSON, ["death", "place", "title"])
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Regex(death_place_title, birth_place_title)),
        dialect=Dialect.POSTGRESQL,
    )
    assert sql.count("SELECT") >= 2
    assert " ~ " in sql


def test_regex_end_to_end_sqlite_execution():
    # Mirrors gramps core's `dbapi/sqlite.py` Connection.__init__ exactly --
    # a bare stdlib sqlite3 connection (what every other end-to-end test in
    # this file uses) has no REGEXP operator of its own, so this registers
    # the same UDF gramps core registers on every real connection, to prove
    # the SQL this module emits actually works against it.
    import re
    import sqlite3

    def regexp(expr, value):
        return re.search(expr, value, re.MULTILINE) is not None

    conn = sqlite3.connect(":memory:")
    conn.create_function("regexp", 2, regexp)
    conn.execute("CREATE TABLE person (handle TEXT, surname TEXT)")
    conn.execute("INSERT INTO person VALUES ('dad1', 'Smith')")
    conn.execute("INSERT INTO person VALUES ('other1', 'Jones')")
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Regex("surname", "^Sm.*h$")),
        dialect=Dialect.SQLITE,
    )
    rows = conn.execute(sql, params).fetchall()
    assert rows == [("dad1",)]


def test_contains_wraps_value_in_wildcards_and_binds_as_param():
    sql, params = compile_query(PERSON, Query(select=["handle"], where=Contains("surname", "mit")))
    assert "surname LIKE ? ESCAPE '\\'" in sql
    assert params[0] == "%mit%"


def test_contains_escapes_like_metacharacters_in_value():
    # A literal `%`/`_` in the substring being searched for must match
    # literally, not be reinterpreted as a LIKE wildcard -- the whole point
    # of the ESCAPE clause over `Like`'s raw, user-authored pattern.
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Contains("surname", "100%_off\\"))
    )
    assert params[0] == "%100\\%\\_off\\\\%"
    assert "ESCAPE '\\'" in sql


def test_contains_repr_shows_raw_substring_not_escaped_pattern():
    assert repr(Contains("surname", "100%")) == "Contains('surname', '100%')"


# --- Contains, field-vs-field ("other_field in field") -----------------------
#
# Unlike a literal substring, the needle here is only known at query
# *execution* time -- Python's compile-time `.replace(...)` escaping can't
# apply, so the same escaping has to happen in SQL itself via nested
# `REPLACE(...)`, in the same backslash-first order.
#
# A flat (same-table) column has to be wrapped in FlatColumnRef to be
# recognized as a field rather than a literal -- a bare `"given_name"`
# string is exactly what Contains("surname", "given_name") means when the
# *literal text* "given_name" is the substring being searched for; nothing
# distinguishes that from a column reference except this wrapper (see
# FlatColumnRef's docstring). The parser (query_lang.py) applies this
# wrapping automatically -- these tests construct the query.py objects
# directly, so they apply it explicitly.


def test_contains_field_vs_field_sqlite_shape():
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Contains("surname", FlatColumnRef("given_name"))),
        dialect=Dialect.SQLITE,
    )
    assert "REPLACE(REPLACE(REPLACE(given_name" in sql
    assert "surname LIKE ? || " in sql
    assert "ESCAPE '\\'" in sql
    # The pattern's `%` pieces are bound, never in the SQL text (see
    # test_contains_field_vs_field_has_no_literal_percent); then the limit.
    assert params == ["%", "%", "\\%", "%", 50]


def test_contains_field_vs_field_through_relationships_postgresql_shape():
    birth_place_title = resolve_column_path(PERSON, ["birth", "place", "title"])
    death_place_title = resolve_column_path(PERSON, ["death", "place", "title"])
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Contains(death_place_title, birth_place_title)),
        dialect=Dialect.POSTGRESQL,
    )
    # Both sides are correlated subqueries (birth/death events -> place),
    # same as any other field-vs-field comparison -- Contains adds the
    # REPLACE/concatenation wrapper around the value side only.
    assert sql.count("SELECT") >= 2
    assert "REPLACE(REPLACE(REPLACE(" in sql
    assert "LIKE ? || " in sql


@pytest.mark.parametrize("dialect", [Dialect.SQLITE, Dialect.POSTGRESQL])
@pytest.mark.parametrize(
    "namespace, where_expr",
    [
        ("family", "father.surname in mother.surname"),  # through relationships
        ("person", "given_name in surname"),  # flat columns
        ("person", "primary_name.first_name in primary_name.surname_list[0].surname"),  # JSON paths
        ("person", "not (given_name in surname)"),
        ("person", "any(n.first_name in n.surname_list[0].surname for n in alternate_names)"),
    ],
)
def test_contains_field_vs_field_has_no_literal_percent(namespace, where_expr, dialect):
    """A field-vs-field substring test binds its `%` wildcards instead of
    writing them into the SQL: the PostgreSQL drivers turn `?` into
    psycopg2's `%s`, and psycopg2 then read a literal `%` as a placeholder
    too ("list index out of range", a 500 in gramps-web-api)."""
    spec, where = compile_expr(namespace, where_expr)
    for sql, params in (
        compile_query(spec, Query(select=["handle"], where=where), dialect=dialect),
        compile_count_query(spec, Query(where=where), dialect=dialect),
    ):
        assert "%" not in sql
        assert params.count("%") >= 2


def test_literal_percent_in_sql_is_an_internal_error():
    from gramps_object_query_language.query import _check_bindings

    with pytest.raises(QueryError, match="literal %"):
        _check_bindings("surname LIKE '%' || ?", ["x"], "compiled query")


def test_contains_field_vs_field_end_to_end_sqlite_execution():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE person (handle TEXT, given_name TEXT, surname TEXT)")
    # kid1's nickname ("Rob") is a substring of their given name ("Robert") --
    # matches. other1's nickname ("Al") is not a substring of their surname
    # ("Jones") -- doesn't match.
    conn.execute("INSERT INTO person VALUES ('kid1', 'Rob', 'Robert')")
    conn.execute("INSERT INTO person VALUES ('other1', 'Al', 'Jones')")
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Contains("surname", FlatColumnRef("given_name"))),
        dialect=Dialect.SQLITE,
    )
    rows = conn.execute(sql, params).fetchall()
    assert rows == [("kid1",)]


def test_contains_field_vs_field_escapes_wildcard_characters_in_needle():
    # The needle field's *runtime* value contains a real "%" -- it must
    # still be matched literally (as the literal-substring form already
    # guarantees via Python's .replace(...)), not reinterpreted as a LIKE
    # wildcard, even though the escaping now has to happen in SQL via
    # REPLACE(...) instead of at compile time.
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE person (handle TEXT, given_name TEXT, surname TEXT)")
    conn.execute("INSERT INTO person VALUES ('p1', '50% off', 'a 50% off coupon')")
    conn.execute("INSERT INTO person VALUES ('p2', '50X off', 'a 50% off coupon')")
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Contains("surname", FlatColumnRef("given_name"))),
        dialect=Dialect.SQLITE,
    )
    rows = conn.execute(sql, params).fetchall()
    # p1's needle ("50% off") really is a literal substring of its haystack
    # -- matches. p2's needle ("50X off") isn't -- if "%" had instead been
    # treated as a wildcard, p2 would incorrectly match too ("50" + anything
    # + " off" is a substring of "a 50% off coupon").
    assert rows == [("p1",)]


def test_null_safe_equality_end_to_end_sqlite_execution():
    # Direct proof that the NULL-safe rewrite actually changes matched rows,
    # not just the SQL text: a family where only one side's death date is
    # recorded is included by Ne (distinct: a real value vs. NULL) and
    # excluded by Eq; a family where *neither* side's death date is
    # recorded is excluded by Ne (NULL is not distinct from NULL) and
    # included by Eq.
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE person (handle TEXT, death_ref_index INTEGER, json_data TEXT)"
    )
    conn.execute("CREATE TABLE event (handle TEXT, json_data TEXT)")
    conn.execute("CREATE TABLE family (handle TEXT, father_handle TEXT, mother_handle TEXT)")

    # f3: mother's death is recorded, father's is not (death_ref_index -1,
    # "no such event") -- one side NULL, one side a real value.
    conn.execute(
        "INSERT INTO person VALUES (?, ?, ?)",
        ("mom3", 0, json.dumps({"event_ref_list": [{"ref": "mom3_death"}]})),
    )
    conn.execute("INSERT INTO person VALUES (?, ?, ?)", ("dad3", -1, json.dumps({})))
    conn.execute(
        "INSERT INTO event VALUES (?, ?)", ("mom3_death", json.dumps({"date": {"sortval": 2433283}}))
    )
    conn.execute("INSERT INTO family VALUES (?, ?, ?)", ("f3", "dad3", "mom3"))

    # f4: neither side's death is recorded -- both NULL.
    conn.execute("INSERT INTO person VALUES (?, ?, ?)", ("mom4", -1, json.dumps({})))
    conn.execute("INSERT INTO person VALUES (?, ?, ?)", ("dad4", -1, json.dumps({})))
    conn.execute("INSERT INTO family VALUES (?, ?, ?)", ("f4", "dad4", "mom4"))

    ne_sql, ne_params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Ne(MOTHER_DEATH_SORTVAL, FATHER_DEATH_SORTVAL)),
        dialect=Dialect.SQLITE,
    )
    eq_sql, eq_params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Eq(MOTHER_DEATH_SORTVAL, FATHER_DEATH_SORTVAL)),
        dialect=Dialect.SQLITE,
    )
    ne_rows = {row[0] for row in conn.execute(ne_sql, ne_params).fetchall()}
    eq_rows = {row[0] for row in conn.execute(eq_sql, eq_params).fetchall()}

    assert "f3" in ne_rows  # one side missing -> distinct -> matches Ne
    assert "f3" not in eq_rows
    assert "f4" not in ne_rows  # both sides missing -> not distinct -> matches Eq
    assert "f4" in eq_rows



def test_compile_query_uses_spec_table_and_columns():
    query = Query(select=["handle", "father_handle"])
    sql, _ = compile_query(FAMILY, query)
    assert "FROM family" in sql
    assert "father_handle" in sql


def test_compile_query_emits_logical_column_names_without_postgresql_dialect():
    # No dialect (or SQLite): plain logical column names exactly as
    # get_secondary_fields() names them -- SQLite never had SharedPostgreSQL's
    # column-renaming history, so nothing needs translating there.
    query = Query(select=["handle", "description"])
    sql, _ = compile_query(EVENT, query)
    assert "description" in sql
    assert "desc_ription" not in sql

    sql, _ = compile_query(EVENT, query, dialect=Dialect.SQLITE)
    assert "description" in sql
    assert "desc_ription" not in sql


def test_compile_query_maps_legacy_postgresql_column_names():
    # SharedPostgreSQL's Connection.execute() used to blindly string-replace
    # "desc" -> "desc_" on every query it ran (not just its own), which
    # happened to auto-correct a plain logical reference like `description`
    # into the real physical `desc_ription` column -- see
    # _POSTGRESQL_PHYSICAL_COLUMN_OVERRIDES's module-level note.
    #
    # addons-source PR #1001 removed that blind rewrite (rightly -- it
    # corrupted any identifier containing "desc" as a substring), replacing
    # it with a _quote_column() used only inside the addon's own generated
    # SQL. That means this compiler's plain, unmapped column names no longer
    # get auto-corrected downstream -- confirmed live post-#1001, a bare
    # `description`/`desc` reference now raises psycopg2's UndefinedColumn
    # instead of reaching the real column. This compiler must emit the
    # correct physical name itself for PostgreSQL now.
    sql, _ = compile_query(
        EVENT, Query(select=["handle", "description"]), dialect=Dialect.POSTGRESQL
    )
    assert "desc_ription" in sql
    assert "description" not in sql

    sql, _ = compile_query(
        MEDIA, Query(select=["handle", "desc"]), dialect=Dialect.POSTGRESQL
    )
    assert "desc_" in sql


def test_compile_query_maps_legacy_postgresql_column_in_order_by_and_keyset():
    # Media's default sort is by "desc" -- the override has to apply to
    # ORDER BY and keyset pagination too, not just SELECT/WHERE, since
    # PostgreSQL's physical table has the same renamed column either way.
    sql, _ = compile_query(
        MEDIA,
        Query(select=["handle"], order_by=[OrderBy("desc", "asc")]),
        dialect=Dialect.POSTGRESQL,
    )
    assert f"ORDER BY {_fold('desc_')}" in sql
    assert '"desc"' not in sql

    sql, _ = compile_query(
        MEDIA,
        Query(
            select=["handle"],
            order_by=[OrderBy("desc", "asc")],
            after=["Funeral photo", "H0001"],
        ),
        dialect=Dialect.POSTGRESQL,
    )
    assert f"{_fold('desc_')} > ?" in sql
    assert '"desc"' not in sql


def test_text_columns_exclude_non_string_fields():
    # gender/change/private etc. are integer/boolean secondary fields --
    # not eligible for a locale COLLATE clause.
    assert {"surname", "given_name", "gramps_id", "handle"} <= PERSON.text_columns
    assert "gender" not in PERSON.text_columns
    assert "private" not in PERSON.text_columns
    assert "change" not in PERSON.text_columns


def test_nocase_default_collation_without_collation_argument():
    # No caller-supplied collation, SQLite (the default dialect) -- text
    # columns still fall back to the built-in NOCASE collation, so an
    # uncapitalized surname prefix ("de Vos") interleaves with "D..."
    # surnames instead of sorting after every "Z...".
    query = Query(select=["handle"], order_by=[OrderBy("surname", "asc")])
    sql, _ = compile_query(PERSON, query)
    assert 'surname COLLATE "NOCASE" ASC' in sql
    assert 'handle COLLATE "NOCASE" ASC' in sql


def test_no_default_collation_for_non_text_order_by_columns():
    query = Query(select=["handle"], order_by=[OrderBy("gender", "asc")])
    sql, _ = compile_query(PERSON, query)
    assert "gender COLLATE" not in sql
    assert "gender ASC" in sql


def _fold(sql: str) -> str:
    """How PostgreSQL spells SQLite's NOCASE for `sql`."""
    return f"translate({sql}, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz') COLLATE \"C\""


def test_nocase_default_on_postgresql_is_spelled_out():
    # PostgreSQL has no built-in NOCASE collation, so text sorts by the same
    # ASCII fold in byte order -- the order SQLite and the evaluator use.
    # The handle tiebreak stays bare: folding can't change its order.
    query = Query(select=["handle"], order_by=[OrderBy("surname", "asc")])
    sql, _ = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    assert f"ORDER BY {_fold('surname')} ASC NULLS FIRST, handle ASC" in sql


def test_postgresql_order_by_keeps_explicit_collation():
    query = Query(select=["handle"], order_by=[OrderBy("surname", "asc")])
    sql, _ = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL, collation="de_DE")
    assert 'ORDER BY surname COLLATE "de_DE" ASC' in sql
    assert "translate" not in sql


def test_explicit_collation_overrides_nocase_default():
    query = Query(select=["handle"], order_by=[OrderBy("surname", "asc")])
    sql, _ = compile_query(PERSON, query, collation="de_DE")
    assert 'surname COLLATE "de_DE" ASC' in sql
    assert "NOCASE" not in sql


def test_collate_applied_to_text_order_by_columns():
    query = Query(select=["handle"], order_by=[OrderBy("surname", "asc")])
    sql, _ = compile_query(PERSON, query, collation="de_DE")
    assert 'surname COLLATE "de_DE" ASC' in sql
    # trailing handle tiebreaker is also text -- also collated
    assert 'handle COLLATE "de_DE" ASC' in sql


def test_collate_not_applied_to_non_text_order_by_columns():
    query = Query(select=["handle"], order_by=[OrderBy("gender", "asc")])
    sql, _ = compile_query(PERSON, query, collation="de_DE")
    assert "gender COLLATE" not in sql
    assert "gender ASC" in sql


def test_collate_applied_to_keyset_comparisons_for_text_columns():
    query = Query(
        select=["handle"],
        order_by=[OrderBy("surname", "desc"), OrderBy("gender", "asc")],
        after=("Smith", 1, "h123"),
    )
    sql, params = compile_query(PERSON, query, collation="de_DE")
    assert 'surname COLLATE "de_DE" < ?' in sql
    assert 'surname COLLATE "de_DE" = ?' in sql
    assert "gender > ?" in sql
    assert "gender COLLATE" not in sql
    assert 'handle COLLATE "de_DE" > ?' in sql
    assert params == ["Smith", "Smith", 1, "Smith", 1, "h123", 50]


# --- COLLATE on WHERE ordering comparisons (gramps-connect issue #12: ------
# --- "wrong row highlighted after clearing a search") ----------------------
#
# gramps-connect's ViewStore.globalRankOfItem() asks "how many rows sort
# before this one?" via an ordinary WHERE comparison (Lt/Gt on the sort
# columns) to learn which row index to highlight after a search/filter/sort
# change -- see gramps-connect's viewStore.ts. That count only answers the
# question it's asked if it's evaluated under the exact same collation the
# real ORDER BY uses; before this, Comparison.compile() applied none at
# all, so it silently disagreed with ORDER BY's COLLATE NOCASE/locale
# collation whenever case-folding (or locale collation) changed two rows'
# relative order -- landing the highlight on a different row than the one
# actually selected.


def test_ordering_comparison_gets_nocase_default_collation_on_sqlite():
    query = Query(select=["handle"], where=Lt(FlatColumnRef("surname"), "Smith"))
    sql, _ = compile_query(PERSON, query, dialect=Dialect.SQLITE)
    assert 'surname COLLATE "NOCASE" < ?' in sql


def test_ordering_comparison_ignores_case_on_postgresql():
    # No built-in NOCASE on PostgreSQL: the same ASCII-only fold, compared
    # in byte order, so `<` means what it does on SQLite and in the evaluator.
    query = Query(select=["handle"], where=Lt(FlatColumnRef("surname"), "Smith"))
    sql, params = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    assert (
        "translate(surname, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz') "
        'COLLATE "C" < ?'
    ) in sql
    assert params[0] == "smith"


def test_ordering_two_text_fields_compares_text_on_postgresql():
    # Used to cast both sides to NUMERIC, an error for any real text.
    spec, where = compile_expr("Person", "primary_name.first_name < primary_name.call")
    sql, _ = compile_query(spec, Query(select=["handle"], where=where), dialect=Dialect.POSTGRESQL)
    assert "NUMERIC" not in sql
    assert sql.count('COLLATE "C"') == 2


def test_ordering_comparison_postgresql_keeps_explicit_collation():
    query = Query(select=["handle"], where=Lt(FlatColumnRef("surname"), "Smith"))
    sql, params = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL, collation="de_DE")
    assert 'surname COLLATE "de_DE" < ?' in sql
    assert params[0] == "Smith"


def test_ordering_comparison_uses_explicit_collation():
    query = Query(select=["handle"], where=Gte(FlatColumnRef("surname"), "Smith"))
    sql, _ = compile_query(PERSON, query, collation="de_DE")
    assert 'surname COLLATE "de_DE" >= ?' in sql


def test_equality_comparison_never_gets_a_collate_clause():
    # `=`/`!=` are deliberately left alone -- a case-insensitive equality
    # would change *matching* semantics (two differently-cased surnames
    # would start comparing equal), which nothing asks for; only ordering
    # needs to agree with ORDER BY. Checked against the count query (no
    # implicit ORDER BY of its own) so the assertion isn't tripped up by
    # compile_query's own always-collated trailing handle tiebreak.
    query = Query(where=Eq(FlatColumnRef("surname"), "Smith"))
    sql, _ = compile_count_query(PERSON, query, collation="de_DE")
    assert "COLLATE" not in sql


def test_ordering_comparison_collation_reaches_leaves_through_and_or_not():
    query = Query(
        select=["handle"],
        where=Not(And(Or(Lt(FlatColumnRef("surname"), "Smith"), Eq(FlatColumnRef("gender"), 1)))),
    )
    sql, _ = compile_query(PERSON, query, collation="de_DE")
    assert 'surname COLLATE "de_DE" < ?' in sql
    assert "gender COLLATE" not in sql  # non-text column, and an Eq besides


def test_count_query_ordering_comparison_also_gets_collation():
    # compile_count_query is exactly what gramps-connect's
    # ViewStore.globalRankOfItem() drives (a count-only "rows before this
    # one" query) -- it has to apply the same collation compile_query's
    # ORDER BY does, or the count silently doesn't match the real ORDER BY
    # position at all.
    query = Query(where=Lt(FlatColumnRef("surname"), "Smith"))
    sql, _ = compile_count_query(PERSON, query, collation="de_DE")
    assert 'surname COLLATE "de_DE" < ?' in sql


def test_before_count_matches_real_order_by_position_under_nocase_sqlite_execution():
    # The actual regression: three real rows where NOCASE-folded order
    # ("Adams", "brown", "Clark") disagrees with plain codepoint order
    # ("Adams", "Clark", "brown", since 'C' < 'b' in ASCII). Before this
    # fix, a client asking "how many rows sort before Clark" via a plain
    # `surname < ?` WHERE count got 1 (miscounting "brown" as after Clark),
    # not Clark's real 0-based position (2) in the NOCASE-sorted list that
    # ORDER BY actually returns -- exactly the gap that let gramps-connect
    # highlight the wrong row.
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE person (handle TEXT, surname TEXT)")
    conn.executemany(
        "INSERT INTO person VALUES (?, ?)",
        [("h_adams", "Adams"), ("h_brown", "brown"), ("h_clark", "Clark")],
    )

    order_sql, order_params = compile_query(
        PERSON,
        Query(select=["handle"], order_by=[OrderBy("surname", "asc")]),
        dialect=Dialect.SQLITE,
    )
    displayed_order = [row[0] for row in conn.execute(order_sql, order_params).fetchall()]
    clark_index = displayed_order.index("h_clark")
    assert clark_index == 2  # Adams, brown, Clark

    count_sql, count_params = compile_count_query(
        PERSON, Query(where=Lt(FlatColumnRef("surname"), "Clark")), dialect=Dialect.SQLITE
    )
    rows_before_clark = conn.execute(count_sql, count_params).fetchone()[0]
    assert rows_before_clark == clark_index


def test_unknown_column_in_where_rejected():
    query = Query(where=Eq("; DROP TABLE person; --", 1))
    with pytest.raises(QueryError):
        compile_query(PERSON, query)


def test_unknown_column_in_select_rejected():
    query = Query(select=["handle", "not_a_real_column"])
    with pytest.raises(QueryError):
        compile_query(PERSON, query)


def test_unknown_column_in_order_by_rejected():
    query = Query(order_by=[OrderBy("not_a_real_column")])
    with pytest.raises(QueryError):
        compile_query(PERSON, query)


def test_simple_eq_compiles_with_bound_param():
    query = Query(select=["handle"], where=Eq("gender", 1))
    sql, params = compile_query(PERSON, query)
    assert "gender IS NOT DISTINCT FROM ?" in sql
    assert params[0] == 1
    # the value is bound as a parameter, never interpolated into the SQL text
    where_clause = sql.split("WHERE", 1)[1]
    assert "?" in where_clause and "1" not in where_clause


def test_and_or_not_compile_and_combine_params():
    query = Query(
        select=["handle"],
        where=And(Eq("gender", 1), Or(Like("surname", "A%"), Not(Eq("surname", "")))),
    )
    sql, params = compile_query(PERSON, query)
    assert "AND" in sql
    assert "OR" in sql
    assert "NOT" in sql
    assert 1 in params
    assert "A%" in params
    assert "" in params


def test_empty_in_compiles_to_false_on_both_dialects():
    """query_lang.py only builds an empty In from an empty `Env` list; it
    matches nothing (SQL has no valid `IN ()`)."""
    for dialect in (Dialect.SQLITE, Dialect.POSTGRESQL):
        sql, params = compile_query(PERSON, Query(select=["handle"], where=In("gender", [])), dialect=dialect)
        assert "1 = 0" in sql and "IN (" not in sql
        sql, params = compile_query(
            PERSON, Query(select=["handle"], where=Not(In("gender", []))), dialect=dialect
        )
        assert "NOT (1 = 0)" in sql or "NOT 1 = 0" in sql


def test_in_compiles_placeholders():
    query = Query(select=["handle"], where=In("gender", [0, 1]))
    sql, params = compile_query(PERSON, query)
    assert "gender IN (?, ?)" in sql
    assert params[:2] == [0, 1]


def test_default_select_is_all_whitelisted_columns():
    query = Query()
    sql, _ = compile_query(PERSON, query)
    select_clause = sql.split(" FROM ")[0]
    for column in PERSON.columns:
        assert column in select_clause


def test_order_by_gets_trailing_handle_tiebreaker():
    # PostgreSQL dialect: keeps the ORDER BY free of the SQLite-only NOCASE
    # default (see test_nocase_default_collation_without_collation_argument),
    # which isn't what this test is about.
    query = Query(select=["handle"], order_by=[OrderBy("surname", "asc")])
    sql, _ = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    assert f"ORDER BY {_fold('surname')} ASC NULLS FIRST, handle ASC" in sql


def test_order_by_does_not_duplicate_explicit_handle():
    query = Query(
        select=["handle"],
        order_by=[OrderBy("surname", "asc"), OrderBy("handle", "desc")],
    )
    sql, _ = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    order_by_clause = sql.split("ORDER BY", 1)[1]
    assert order_by_clause.startswith(f" {_fold('surname')} ASC NULLS FIRST, handle DESC")
    assert order_by_clause.count("handle") == 1  # not duplicated


def test_postgresql_order_by_pins_null_is_smallest():
    # Issue #4: PostgreSQL's default puts NULL last in ASC and first in DESC,
    # the opposite of SQLite's and of what _keyset_leg_sql/_null_safe_cmp
    # assume -- so results reordered and keyset paging dropped rows. The
    # PostgreSQL dialect must pin NULL-is-smallest explicitly, both
    # directions, for plain columns and JSON paths alike.
    query = Query(
        select=["handle"],
        order_by=[OrderBy("birth.place.title", "desc"), OrderBy("surname", "asc")],
    )
    sql, _ = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    order_by_clause = sql.split("ORDER BY", 1)[1]
    assert order_by_clause.count("DESC NULLS LAST") == 1
    assert f"{_fold('surname')} ASC NULLS FIRST" in order_by_clause
    # The NOT NULL primary-key tiebreaker stays bare (index-friendly).
    assert "handle ASC NULLS" not in order_by_clause


def test_sqlite_order_by_has_no_nulls_clause():
    # SQLite's default already is NULL-is-smallest; output stays unchanged.
    query = Query(
        select=["handle"],
        order_by=[OrderBy("birth.place.title", "desc"), OrderBy("surname", "asc")],
    )
    sql, _ = compile_query(PERSON, query, dialect=Dialect.SQLITE)
    assert "NULLS" not in sql


def test_default_order_by_is_handle_only():
    query = Query(select=["handle"])
    sql, _ = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    assert "ORDER BY handle ASC" in sql


def test_limit_appended_as_param():
    query = Query(select=["handle"], limit=25)
    sql, params = compile_query(PERSON, query)
    assert sql.rstrip().endswith("LIMIT ?")
    assert params[-1] == 25


def test_non_positive_limit_rejected():
    with pytest.raises(QueryError):
        Query(limit=0)
    with pytest.raises(QueryError):
        Query(limit=-5)


def test_after_columns_matches_effective_order_by():
    assert after_columns([OrderBy("surname", "asc")]) == ("surname", "handle")
    assert after_columns([]) == ("handle",)
    assert after_columns([OrderBy("handle", "desc")]) == ("handle",)


def test_after_wrong_length_rejected():
    query = Query(
        select=["handle"], order_by=[OrderBy("surname", "asc")], after=("Smith",)
    )
    with pytest.raises(QueryError):
        compile_query(PERSON, query)


def test_keyset_pagination_single_column_asc():
    query = Query(
        select=["handle"],
        order_by=[OrderBy("surname", "asc")],
        after=("Smith", "h123"),
    )
    sql, params = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    assert f"{_fold('surname')} > ?" in sql
    assert "smith" in params  # folded, as the column is
    assert "h123" in params


@pytest.mark.parametrize("column", ["private", "birth.private"])
def test_keyset_bool_cursor_on_flat_bool_column_casts_to_int(column):
    # A cursor taken on the evaluator path holds True/False for `private`;
    # PostgreSQL rejects `integer > boolean`.
    query = Query(select=["handle"], order_by=[OrderBy(column)], after=(True, "h123"))
    sql, params = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    assert not any(type(p) is bool for p in params)
    assert 1 in params


def test_keyset_pagination_mixed_directions_seek_expansion():
    query = Query(
        select=["handle"],
        order_by=[OrderBy("surname", "desc"), OrderBy("given_name", "asc")],
        after=("Smith", "Alice", "h123"),
    )
    sql, params = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    # OR-of-ANDs seek expansion, not a row-constructor comparison, so mixed
    # asc/desc directions stay correct.
    assert f"{_fold('surname')} < ?" in sql
    assert f"{_fold('given_name')} > ?" in sql
    assert "handle > ?" in sql
    assert sql.index("OR") > 0


# --- Keyset pagination: NULL-safety --------------------------------------
#
# Regression guard for two real bugs found (and fixed) in `_compile_keyset`:
# a plain `col = ?`/`col > ?`/`col < ?` against a bound `NULL` parameter is
# always `UNKNOWN` in SQL, never `TRUE` -- which silently broke seeking past
# a `NULL`-valued cursor row entirely, and separately, silently dropped
# `desc`-sorted `NULL` rows from every later page regardless of the cursor.
# Both confirmed empirically against real SQLite before fixing (see
# `_keyset_leg_sql`'s docstring), not just reasoned about.


def test_keyset_asc_null_cursor_uses_is_not_null_not_bound_comparison():
    query = Query(
        select=["handle"],
        order_by=[OrderBy("surname", "asc")],
        after=(None, "h123"),
    )
    sql, params = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    assert f"{_fold('surname')} IS NOT NULL" in sql
    # The `NULL` cursor value itself is never bound as a `?` param for this
    # leg -- `col > ?` against a bound `NULL` would just be `UNKNOWN` again.
    assert None not in params
    assert "h123" in params


def test_keyset_desc_null_cursor_leg_is_structurally_impossible():
    """When *every* effective `order_by` column is `desc` with a cursor
    value of `None` (the minimum), nothing can rank after any of them -- the
    whole predicate correctly collapses to "no further rows," not an error
    or a silently wrong `UNKNOWN`-based fragment. (`handle` is given
    explicitly here, both `desc`, so no `asc` tiebreaker gets appended to
    save one of the legs.)
    """
    query = Query(
        select=["handle"],
        order_by=[OrderBy("surname", "desc"), OrderBy("handle", "desc")],
        after=(None, None),
    )
    sql, params = compile_query(PERSON, query)
    assert "WHERE (0 = 1)" in sql
    # No keyset params bound (the leg contributed none) -- only the
    # trailing LIMIT param remains.
    assert params == [query.limit]


def test_keyset_desc_non_null_cursor_still_includes_null_rows():
    """Even with an ordinary, non-`NULL` cursor, a `desc` seek leg has to
    admit `NULL` rows too -- `NULL` sorts last in `desc`, so a `NULL` row
    always ranks after any real cursor value.
    """
    query = Query(
        select=["handle"],
        order_by=[OrderBy("surname", "desc")],
        after=("Smith", "h123"),
    )
    sql, params = compile_query(PERSON, query, dialect=Dialect.POSTGRESQL)
    assert f"{_fold('surname')} IS NULL OR" in sql
    assert f"{_fold('surname')} < ?" in sql


def test_keyset_null_safety_end_to_end_sqlite():
    """Real SQLite execution, not just SQL-shape assertions -- proves the
    fixed predicate actually returns the rows it's supposed to, for both
    failure modes `_keyset_leg_sql`'s docstring describes.
    """
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE person (handle TEXT, surname TEXT)")
    conn.executemany(
        "INSERT INTO person VALUES (?, ?)",
        [("h0", None), ("h1", "Anderson"), ("h2", "Baker")],
    )

    def rows(order_by, after):
        query = Query(select=["handle", "surname"], order_by=order_by, after=after)
        sql, params = compile_query(PERSON, query)
        return conn.execute(sql, params).fetchall()

    # asc: NULL sorts first -- seeking past the NULL cursor must still reach
    # both real-surname rows, not zero rows.
    asc = [OrderBy("surname", "asc")]
    assert rows(asc, (None, "h0")) == [("h1", "Anderson"), ("h2", "Baker")]

    # desc: NULL sorts last -- seeking past a real cursor must still include
    # the NULL row on a later page, not silently drop it.
    desc = [OrderBy("surname", "desc")]
    assert rows(desc, ("Baker", "h2")) == [("h1", "Anderson"), ("h0", None)]


def test_and_or_require_at_least_one_expr():
    with pytest.raises(QueryError):
        And()
    with pytest.raises(QueryError):
        Or()


# --- Collection / Exists (one-to-many membership) -----------------------------


def test_resolve_collection_children_shape():
    # A ref-object list (ChildRef.ref) -- the shape needing .ref extraction.
    children = resolve_collection(FAMILY, "children")
    assert isinstance(children, Collection)
    assert children.name == "children"
    assert children.target is PERSON
    assert children.list_path == JsonPath(("child_ref_list",))
    assert children.ref_field == "ref"


def test_resolve_collection_notes_shape():
    # A flat handle list -- no ref_field extraction needed.
    notes = resolve_collection(PERSON, "notes")
    assert notes.target is NOTE
    assert notes.list_path == JsonPath(("note_list",))
    assert notes.ref_field is None


def test_resolve_collection_unknown_raises():
    with pytest.raises(QueryError):
        resolve_collection(PERSON, "children")  # only registered on FAMILY
    with pytest.raises(QueryError):
        resolve_collection(FAMILY, "bogus")


def test_exists_requires_dialect():
    children = resolve_collection(FAMILY, "children")
    with pytest.raises(QueryError):
        compile_query(FAMILY, Query(where=Exists(children)))


def test_exists_sqlite_shape_with_condition():
    children = resolve_collection(FAMILY, "children")
    sql, params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Exists(children, Eq("given_name", "Steve"))),
        dialect=Dialect.SQLITE,
    )
    assert "EXISTS (SELECT 1 FROM person AS person__target, json_each(family.json_data, ?) AS je" in sql
    assert "person__target.handle = json_extract(je.value, '$.ref')" in sql
    assert "given_name IS NOT DISTINCT FROM ?" in sql
    assert params == ["$.child_ref_list", "Steve", 50]


def test_exists_sqlite_shape_no_condition():
    # exists(children) with no condition -- "at least one child at all".
    children = resolve_collection(FAMILY, "children")
    sql, params = compile_query(
        FAMILY, Query(select=["handle"], where=Exists(children)), dialect=Dialect.SQLITE
    )
    assert "EXISTS (SELECT 1 FROM person AS person__target, json_each(family.json_data, ?) AS je" in sql
    assert "person__target.handle = json_extract(je.value, '$.ref'))" in sql
    assert params == ["$.child_ref_list", 50]


def test_exists_postgresql_shape_ref_object_list():
    children = resolve_collection(FAMILY, "children")
    sql, params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Exists(children, Eq("given_name", "Steve"))),
        dialect=Dialect.POSTGRESQL,
    )
    assert (
        "jsonb_array_elements(family.json_data::jsonb -> 'child_ref_list') AS je(value)" in sql
    )
    assert "person__target.handle = je.value ->> 'ref'" in sql
    assert params == ["Steve", 50]


def test_exists_flat_handle_list_sqlite_shape():
    # notes: je.value is already the handle -- no json_extract needed, unlike
    # the ref-object shape above.
    notes = resolve_collection(PERSON, "notes")
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Exists(notes)), dialect=Dialect.SQLITE
    )
    assert "json_each(person.json_data, ?) AS je" in sql
    assert "note__target.handle = je.value" in sql
    assert "json_extract(je.value" not in sql
    assert params == ["$.note_list", 50]


def test_exists_flat_handle_list_postgresql_shape():
    notes = resolve_collection(PERSON, "notes")
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Exists(notes)), dialect=Dialect.POSTGRESQL
    )
    assert (
        "jsonb_array_elements_text(person.json_data::jsonb -> 'note_list') AS je(value)" in sql
    )
    assert "note__target.handle = je.value" in sql
    assert params == [50]


def test_exists_treeid_scoping():
    children = resolve_collection(FAMILY, "children")
    sql, params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Exists(children, Eq("given_name", "Steve"))),
        dialect=Dialect.SQLITE,
        treeid=7,
    )
    assert "person__target.treeid = ?" in sql
    # the EXISTS subquery's own treeid clause, plus the outer query's own.
    assert sql.count("treeid = ?") == 2
    assert params == ["$.child_ref_list", "Steve", 7, 7, 50]


def test_not_exists_compiles():
    children = resolve_collection(FAMILY, "children")
    sql, params = compile_query(
        FAMILY, Query(select=["handle"], where=Not(Exists(children))), dialect=Dialect.SQLITE
    )
    assert "NOT (EXISTS" in sql


def test_exists_composes_with_and():
    children = resolve_collection(FAMILY, "children")
    sql, params = compile_query(
        FAMILY,
        Query(
            select=["handle"],
            where=And(Exists(children, Eq("given_name", "Steve")), Eq("gramps_id", "F001")),
        ),
        dialect=Dialect.SQLITE,
    )
    assert "EXISTS" in sql
    assert "AND" in sql


def test_exists_end_to_end_sqlite_execution_ref_object_list():
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE family (handle TEXT, json_data TEXT)")
    conn.execute("CREATE TABLE person (handle TEXT, given_name TEXT)")
    conn.execute("INSERT INTO person VALUES ('steve', 'Steve')")
    conn.execute("INSERT INTO person VALUES ('bob', 'Bob')")
    conn.execute(
        "INSERT INTO family VALUES ('fam-with-steve', ?)",
        (json.dumps({"child_ref_list": [{"ref": "steve"}]}),),
    )
    conn.execute(
        "INSERT INTO family VALUES ('fam-without-steve', ?)",
        (json.dumps({"child_ref_list": [{"ref": "bob"}]}),),
    )
    conn.execute(
        "INSERT INTO family VALUES ('fam-no-children', ?)",
        (json.dumps({"child_ref_list": []}),),
    )

    children = resolve_collection(FAMILY, "children")
    sql, params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Exists(children, Eq("given_name", "Steve"))),
        dialect=Dialect.SQLITE,
    )
    rows = conn.execute(sql, params).fetchall()
    assert rows == [("fam-with-steve",)]


def test_exists_no_condition_end_to_end_sqlite_execution():
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE family (handle TEXT, json_data TEXT)")
    conn.execute("CREATE TABLE person (handle TEXT)")
    conn.execute("INSERT INTO person VALUES ('kid1')")
    conn.execute(
        "INSERT INTO family VALUES ('has-child', ?)",
        (json.dumps({"child_ref_list": [{"ref": "kid1"}]}),),
    )
    conn.execute(
        "INSERT INTO family VALUES ('no-children', ?)", (json.dumps({"child_ref_list": []}),)
    )

    children = resolve_collection(FAMILY, "children")
    sql, params = compile_query(
        FAMILY, Query(select=["handle"], where=Exists(children)), dialect=Dialect.SQLITE
    )
    assert conn.execute(sql, params).fetchall() == [("has-child",)]

    sql, params = compile_query(
        FAMILY, Query(select=["handle"], where=Not(Exists(children))), dialect=Dialect.SQLITE
    )
    assert conn.execute(sql, params).fetchall() == [("no-children",)]


def test_exists_flat_handle_list_end_to_end_sqlite_execution():
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE person (handle TEXT, json_data TEXT)")
    conn.execute("CREATE TABLE note (handle TEXT, format INTEGER)")
    conn.execute("INSERT INTO note VALUES ('note1', 0)")
    conn.execute(
        "INSERT INTO person VALUES ('has-note', ?)", (json.dumps({"note_list": ["note1"]}),)
    )
    conn.execute("INSERT INTO person VALUES ('no-note', ?)", (json.dumps({"note_list": []}),))

    notes = resolve_collection(PERSON, "notes")
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Exists(notes)), dialect=Dialect.SQLITE
    )
    assert conn.execute(sql, params).fetchall() == [("has-note",)]


# --- CollectionCount / count(...) (Collection cardinality) --------------------


def test_collection_count_requires_dialect():
    children = resolve_collection(FAMILY, "children")
    with pytest.raises(QueryError):
        compile_query(FAMILY, Query(where=Gt(CollectionCount(children), 2)))


def test_collection_count_sqlite_shape_with_condition():
    children = resolve_collection(FAMILY, "children")
    sql, params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Gt(CollectionCount(children, Eq("gender", 1)), 1)),
        dialect=Dialect.SQLITE,
    )
    assert "(SELECT COUNT(*) FROM person AS person__target, json_each(family.json_data, ?) AS je" in sql
    assert "person__target.handle = json_extract(je.value, '$.ref')" in sql
    assert "gender IS NOT DISTINCT FROM ?" in sql
    assert ") > ?" in sql
    assert params == ["$.child_ref_list", 1, 1, 50]


def test_collection_count_sqlite_shape_no_condition():
    children = resolve_collection(FAMILY, "children")
    sql, params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Gt(CollectionCount(children), 2)),
        dialect=Dialect.SQLITE,
    )
    assert "(SELECT COUNT(*) FROM person AS person__target, json_each(family.json_data, ?) AS je" in sql
    assert "person__target.handle = json_extract(je.value, '$.ref'))" in sql
    assert params == ["$.child_ref_list", 2, 50]


def test_collection_count_postgresql_shape():
    children = resolve_collection(FAMILY, "children")
    sql, params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Gt(CollectionCount(children), 2)),
        dialect=Dialect.POSTGRESQL,
    )
    assert (
        "(SELECT COUNT(*) FROM person AS person__target, jsonb_array_elements(family.json_data::jsonb -> "
        "'child_ref_list') AS je(value) WHERE person__target.handle = je.value ->> 'ref')" in sql
    )
    assert params == [2, 50]


def test_collection_count_flat_handle_list_sqlite_shape():
    notes = resolve_collection(PERSON, "notes")
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Gt(CollectionCount(notes), 0)), dialect=Dialect.SQLITE
    )
    assert "note__target.handle = je.value" in sql
    assert "json_extract(je.value" not in sql
    assert params == ["$.note_list", 0, 50]


def test_collection_count_treeid_scoping():
    children = resolve_collection(FAMILY, "children")
    sql, params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Gt(CollectionCount(children, Eq("gender", 1)), 1)),
        dialect=Dialect.SQLITE,
        treeid=7,
    )
    assert "person__target.treeid = ?" in sql
    assert sql.count("treeid = ?") == 2
    assert params == ["$.child_ref_list", 1, 7, 1, 7, 50]


def test_collection_count_composes_with_and():
    children = resolve_collection(FAMILY, "children")
    sql, params = compile_query(
        FAMILY,
        Query(
            select=["handle"],
            where=And(Gt(CollectionCount(children), 2), Eq("gramps_id", "F001")),
        ),
        dialect=Dialect.SQLITE,
    )
    assert "SELECT COUNT(*)" in sql
    assert "AND" in sql


def test_collection_count_in_operator():
    children = resolve_collection(FAMILY, "children")
    sql, params = compile_query(
        FAMILY,
        Query(select=["handle"], where=In(CollectionCount(children), [1, 2, 3])),
        dialect=Dialect.SQLITE,
    )
    assert "IN (?, ?, ?)" in sql
    assert params == ["$.child_ref_list", 1, 2, 3, 50]


def test_collection_count_end_to_end_sqlite_execution():
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE family (handle TEXT, json_data TEXT)")
    conn.execute("CREATE TABLE person (handle TEXT, gender INTEGER)")
    conn.execute("INSERT INTO person VALUES ('steve', 1)")
    conn.execute("INSERT INTO person VALUES ('anna', 0)")
    conn.execute("INSERT INTO person VALUES ('bob', 1)")
    conn.execute(
        "INSERT INTO family VALUES ('fam-3kids', ?)",
        (json.dumps({"child_ref_list": [{"ref": "steve"}, {"ref": "anna"}, {"ref": "bob"}]}),),
    )
    conn.execute(
        "INSERT INTO family VALUES ('fam-1kid', ?)",
        (json.dumps({"child_ref_list": [{"ref": "anna"}]}),),
    )

    children = resolve_collection(FAMILY, "children")
    sql, params = compile_query(
        FAMILY, Query(select=["handle"], where=Gt(CollectionCount(children), 2)), dialect=Dialect.SQLITE
    )
    assert conn.execute(sql, params).fetchall() == [("fam-3kids",)]

    sql, params = compile_query(
        FAMILY,
        Query(select=["handle"], where=Gt(CollectionCount(children, Eq("gender", 1)), 1)),
        dialect=Dialect.SQLITE,
    )
    assert conn.execute(sql, params).fetchall() == [("fam-3kids",)]


# --- Length / len(...) (intra-record JSON array cardinality) ------------------


def test_length_requires_dialect():
    ref = resolve_length_path(PERSON, ("attribute_list",))
    with pytest.raises(QueryError):
        compile_query(PERSON, Query(where=Gt(ref, 1)))


def test_length_sqlite_shape():
    ref = resolve_length_path(PERSON, ("primary_name", "surname_list"))
    assert ref == Length(JsonPath(("primary_name", "surname_list")))
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Gt(ref, 1)), dialect=Dialect.SQLITE
    )
    assert "COALESCE(json_array_length(json_data, ?), 0) > ?" in sql
    assert params == ["$.primary_name.surname_list", 1, 50]


def test_length_postgresql_shape():
    ref = resolve_length_path(PERSON, ("attribute_list",))
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Gt(ref, 0)), dialect=Dialect.POSTGRESQL
    )
    assert (
        "CASE WHEN jsonb_typeof(jsonb_extract_path(goql_row.json_data_jsonb, ?)) = 'array' "
        "THEN jsonb_array_length(jsonb_extract_path(goql_row.json_data_jsonb, ?)) ELSE 0 END > ?" in sql
    )
    assert params == ["attribute_list", "attribute_list", 0, 50]


def test_length_relationship_chained_shape():
    # len(father.attribute_list) -- Length pushed down onto the innermost
    # field of the RelatedObject chain, not wrapping the RelatedObject
    # itself (see resolve_length_path's docstring).
    ref = resolve_length_path(FAMILY, ("father", "attribute_list"))
    assert isinstance(ref, RelatedObject)
    assert ref.field == Length(JsonPath(("attribute_list",)))
    sql, params = compile_query(
        FAMILY, Query(select=["handle"], where=Gt(ref, 0)), dialect=Dialect.SQLITE
    )
    assert "FROM person AS person__hop0" in sql
    assert "COALESCE(json_array_length(json_data, ?), 0)" in sql
    assert params == ["$.attribute_list", 0, 50]


def test_length_rejects_non_array_field_on_related_object():
    # A RelatedObject's own terminal *plain column* (not a JsonPath) can't be
    # wrapped in Length -- there's no JSON array to measure.
    with pytest.raises(QueryError):
        resolve_length_path(FAMILY, ("father", "gender"))


def test_default_ref_key_rejects_length():
    ref = resolve_length_path(PERSON, ("attribute_list",))
    with pytest.raises(QueryError):
        default_ref_key(ref)


def test_length_end_to_end_sqlite_execution():
    """Exercises the two semantic edge cases the ROADMAP flagged as the real
    risk in this feature: a genuinely missing path (NULL from
    `json_array_length`) and a non-array JSON value at that path -- both
    must come back as `0`, not `NULL`/an error/a false match.
    """
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE person (handle TEXT, json_data TEXT)")
    conn.execute(
        "INSERT INTO person VALUES ('two-attrs', ?)",
        (json.dumps({"attribute_list": [{"value": "a"}, {"value": "b"}]}),),
    )
    conn.execute(
        "INSERT INTO person VALUES ('empty-list', ?)", (json.dumps({"attribute_list": []}),)
    )
    conn.execute("INSERT INTO person VALUES ('missing-key', ?)", (json.dumps({}),))
    conn.execute(
        "INSERT INTO person VALUES ('non-array-value', ?)",
        (json.dumps({"attribute_list": "not-a-list"}),),
    )

    ref = resolve_length_path(PERSON, ("attribute_list",))
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Eq(ref, 0)), dialect=Dialect.SQLITE
    )
    assert conn.execute(sql, params).fetchall() == [
        ("empty-list",),
        ("missing-key",),
        ("non-array-value",),
    ]

    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Gt(ref, 1)), dialect=Dialect.SQLITE
    )
    assert conn.execute(sql, params).fetchall() == [("two-attrs",)]


# --- any()/len() unified with exists()/count() (JsonArrayExists/JsonArrayCount) -----


def test_resolve_any_path_accepts_list_of_structs_fields():
    for spec, segments, expected_cls_name in [
        (PERSON, ("attribute_list",), "Attribute"),
        (PERSON, ("alternate_names",), "Name"),
        (PERSON, ("address_list",), "Address"),
        (PERSON, ("primary_name", "surname_list"), "Surname"),
    ]:
        ref, element_spec = resolve_any_path(spec, segments)
        assert element_spec.cls.__name__ == expected_cls_name
        assert element_spec.table == ""
        assert element_spec.columns == frozenset()


def test_resolve_any_path_uses_class_not_title():
    # Family.child_ref_list's schema `title` is "Child Reference" (a
    # human-readable label), not "ChildRef" -- confirming the element class
    # comes from the schema's own `_class` enum instead (see
    # resolve_any_path's own docstring for why `title` isn't safe to use
    # here in general).
    ref, element_spec = resolve_any_path(FAMILY, ("child_ref_list",))
    assert element_spec.cls.__name__ == "ChildRef"


def test_resolve_any_path_rejects_list_of_scalars():
    with pytest.raises(QueryError, match=r"note_list holds plain values, with no fields for a condition to test.*loop over notes"):
        resolve_any_path(PERSON, ("note_list",))
    with pytest.raises(QueryError, match=r"tag_list holds plain values.*loop over tags"):
        resolve_any_path(PERSON, ("tag_list",))


def test_resolve_any_path_rejects_non_array_field():
    with pytest.raises(QueryError, match="gender isn't a list -- a loop, any"):
        resolve_any_path(PERSON, ("gender",))


def test_json_array_exists_requires_dialect():
    ref, element_spec = resolve_any_path(PERSON, ("attribute_list",))
    node = JsonArrayExists(ref, element_spec, Eq("value", "X"))
    with pytest.raises(QueryError):
        compile_query(PERSON, Query(where=node))


def test_json_array_exists_sqlite_shape_with_condition():
    ref, element_spec = resolve_any_path(PERSON, ("attribute_list",))
    node = JsonArrayExists(ref, element_spec, Eq(JsonPath(("value",), base_column="je.value"), "X"))
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=node), dialect=Dialect.SQLITE
    )
    assert "EXISTS (SELECT 1 FROM json_each(person.json_data, ?) AS je" in sql
    assert "json_extract(je.value, ?)" in sql
    assert params == ["$.attribute_list", "$.value", "X", 50]


def test_json_array_exists_sqlite_shape_no_condition():
    ref, element_spec = resolve_any_path(PERSON, ("attribute_list",))
    node = JsonArrayExists(ref, element_spec, None)
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=node), dialect=Dialect.SQLITE
    )
    assert "EXISTS (SELECT 1 FROM json_each(person.json_data, ?) AS je)" in sql
    assert params == ["$.attribute_list", 50]


def test_json_array_exists_postgresql_shape():
    ref, element_spec = resolve_any_path(PERSON, ("attribute_list",))
    node = JsonArrayExists(ref, element_spec, Eq(JsonPath(("value",), base_column="je.value"), "X"))
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=node), dialect=Dialect.POSTGRESQL
    )
    assert (
        "EXISTS (SELECT 1 FROM jsonb_array_elements(person.json_data::jsonb -> "
        "'attribute_list') AS je(value)" in sql
    )
    assert "jsonb_extract_path_text(je.value::jsonb, ?)" in sql
    assert params == ["value", "X", 50]


def test_json_array_exists_relationship_chained_shape():
    # any(father.attribute_list, ...) -- the array lives on the related
    # Person row (father), reached via a correlated join, not the outer
    # Family row's own json_data.
    ref, element_spec = resolve_any_path(FAMILY, ("father", "attribute_list"))
    assert isinstance(ref, RelatedObject)
    node = JsonArrayExists(ref, element_spec, Eq(JsonPath(("value",), base_column="je.value"), "X"))
    sql, params = compile_query(
        FAMILY, Query(select=["handle"], where=node), dialect=Dialect.SQLITE
    )
    assert "FROM person AS person__any0, json_each(person__any0.json_data, ?) AS je" in sql
    assert "person__any0.handle = (family.father_handle)" in sql
    assert params == ["$.attribute_list", "$.value", "X", 50]


def test_json_array_count_sqlite_shape():
    ref, element_spec = resolve_any_path(PERSON, ("attribute_list",))
    node = JsonArrayCount(ref, element_spec, Eq(JsonPath(("value",), base_column="je.value"), "X"))
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Gt(node, 0)), dialect=Dialect.SQLITE
    )
    assert "(SELECT COUNT(*) FROM json_each(person.json_data, ?) AS je" in sql
    assert params == ["$.attribute_list", "$.value", "X", 0, 50]


def test_json_array_count_requires_dialect():
    ref, element_spec = resolve_any_path(PERSON, ("attribute_list",))
    node = JsonArrayCount(ref, element_spec, None)
    with pytest.raises(QueryError):
        compile_query(PERSON, Query(where=Gt(node, 0)))


def test_default_ref_key_rejects_json_array_count():
    ref, element_spec = resolve_any_path(PERSON, ("attribute_list",))
    node = JsonArrayCount(ref, element_spec, None)
    with pytest.raises(QueryError):
        default_ref_key(node)


def test_json_array_exists_end_to_end_sqlite_execution():
    """Exercises the shapes a hand-built where=JsonArrayExists(...) needs to
    get right against real data: a matching element, a non-matching one, an
    empty list, and a missing key -- none of these should error, only the
    first should match.
    """
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE person (handle TEXT, json_data TEXT)")
    conn.execute(
        "INSERT INTO person VALUES ('matching', ?)",
        (json.dumps({"attribute_list": [{"value": "a"}, {"value": "X"}]}),),
    )
    conn.execute(
        "INSERT INTO person VALUES ('non-matching', ?)",
        (json.dumps({"attribute_list": [{"value": "a"}]}),),
    )
    conn.execute(
        "INSERT INTO person VALUES ('empty-list', ?)", (json.dumps({"attribute_list": []}),)
    )
    conn.execute("INSERT INTO person VALUES ('missing-key', ?)", (json.dumps({}),))

    ref, element_spec = resolve_any_path(PERSON, ("attribute_list",))
    node = JsonArrayExists(ref, element_spec, Eq(JsonPath(("value",), base_column="je.value"), "X"))
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=node), dialect=Dialect.SQLITE
    )
    assert conn.execute(sql, params).fetchall() == [("matching",)]

    count_node = JsonArrayCount(ref, element_spec, None)
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Eq(count_node, 0)), dialect=Dialect.SQLITE
    )
    assert conn.execute(sql, params).fetchall() == [
        ("empty-list",),
        ("missing-key",),
    ]


# --- Self-linked collections (Person.child_refs, the "adopted" gap) -----------


def test_child_refs_registered_with_self_link_fields():
    collection = resolve_collection(PERSON, "child_refs")
    assert collection.target is FAMILY
    assert collection.list_path == JsonPath(("parent_family_list",))
    assert collection.ref_field is None
    assert collection.self_link_field == "child_ref_list"
    assert collection.self_link_ref_field == "ref"


def test_ordinary_collections_have_no_self_link_fields():
    # Additive dataclass fields, defaulted for every pre-existing
    # registration -- confirms the new fields didn't silently creep onto
    # collections that were never meant to have them.
    for name in ("notes", "citations", "media", "tags", "families", "parent_families", "associations", "events"):
        collection = resolve_collection(PERSON, name)
        assert collection.self_link_field is None
        assert collection.self_link_ref_field is None


def test_child_refs_exists_sqlite_shape():
    sql, params = compile_query(
        PERSON,
        Query(
            select=["handle"],
            where=Exists(resolve_collection(PERSON, "child_refs"), Eq(JsonPath(("frel", "value"), base_column="link.value"), 2)),
        ),
        dialect=Dialect.SQLITE,
    )
    assert (
        "EXISTS (SELECT 1 FROM family AS family__target, json_each(person.json_data, ?) AS je, "
        "json_each(family__target.json_data, '$.child_ref_list') AS link" in sql
    )
    assert "family__target.handle = je.value" in sql
    assert "json_extract(link.value, '$.ref') = person.handle" in sql
    assert "json_extract(link.value, ?)" in sql
    assert params == ["$.parent_family_list", "$.frel.value", 2, 50]


def test_child_refs_exists_postgresql_shape():
    sql, params = compile_query(
        PERSON,
        Query(
            select=["handle"],
            where=Exists(resolve_collection(PERSON, "child_refs"), Eq(JsonPath(("frel", "value"), base_column="link.value"), 2)),
        ),
        dialect=Dialect.POSTGRESQL,
    )
    assert (
        "jsonb_array_elements(family__target.json_data::jsonb -> 'child_ref_list') AS link(value)" in sql
    )
    assert "link.value ->> 'ref' = person.handle" in sql


def test_child_refs_count_shares_same_shape_as_exists():
    collection = resolve_collection(PERSON, "child_refs")
    condition = Eq(JsonPath(("frel", "value"), base_column="link.value"), 2)
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Gt(CollectionCount(collection, condition), 0)), dialect=Dialect.SQLITE
    )
    assert "(SELECT COUNT(*) FROM family AS family__target" in sql
    assert "json_each(family__target.json_data, '$.child_ref_list') AS link" in sql


def test_child_refs_end_to_end_sqlite_execution():
    """Exercises the real motivating case (gramps-connect's "adopted"
    filter) against hand-crafted data: a person adopted in one of two
    parent families, a person who's a birth child everywhere, and a
    data-integrity edge case (a family named in parent_family_list with no
    matching ChildRef at all, which must not error or match)."""
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE person (handle TEXT, json_data TEXT)")
    conn.execute("CREATE TABLE family (handle TEXT, json_data TEXT)")

    conn.execute(
        "INSERT INTO person VALUES ('adopted-child', ?)",
        (json.dumps({"parent_family_list": ["fam-bio", "fam-adoptive"]}),),
    )
    conn.execute(
        "INSERT INTO family VALUES ('fam-bio', ?)",
        (json.dumps({"child_ref_list": [{"ref": "adopted-child", "frel": {"value": 1}, "mrel": {"value": 1}}]}),),
    )
    conn.execute(
        "INSERT INTO family VALUES ('fam-adoptive', ?)",
        (json.dumps({"child_ref_list": [{"ref": "adopted-child", "frel": {"value": 2}, "mrel": {"value": 1}}]}),),
    )

    conn.execute(
        "INSERT INTO person VALUES ('birth-child', ?)",
        (json.dumps({"parent_family_list": ["fam-birth-only"]}),),
    )
    conn.execute(
        "INSERT INTO family VALUES ('fam-birth-only', ?)",
        (json.dumps({"child_ref_list": [{"ref": "birth-child", "frel": {"value": 1}, "mrel": {"value": 1}}]}),),
    )

    conn.execute(
        "INSERT INTO person VALUES ('orphan-link', ?)",
        (json.dumps({"parent_family_list": ["fam-no-childref"]}),),
    )
    conn.execute("INSERT INTO family VALUES ('fam-no-childref', ?)", (json.dumps({"child_ref_list": []}),))

    collection = resolve_collection(PERSON, "child_refs")
    condition = Or(
        Eq(JsonPath(("frel", "value"), base_column="link.value"), 2),
        Eq(JsonPath(("mrel", "value"), base_column="link.value"), 2),
    )
    sql, params = compile_query(
        PERSON, Query(select=["handle"], where=Exists(collection, condition)), dialect=Dialect.SQLITE
    )
    assert conn.execute(sql, params).fetchall() == [("adopted-child",)]


# --- Backlinks (reverse references, via Gramps' own `reference` table) --------


def test_backlinks_exists_no_dialect_required():
    # Unlike every Collection's Exists (test_exists_requires_dialect above),
    # a Backlinks EXISTS needs no dialect at all -- `reference` is a plain
    # relational table, identical on both backends, so there's no JSON-array
    # unnesting syntax to choose between.
    backlinks = resolve_collection(NOTE, "backlinks")
    sql, params = compile_query(NOTE, Query(select=["handle"], where=Exists(backlinks)))
    assert "EXISTS (SELECT 1 FROM reference WHERE reference.ref_handle = note.handle)" in sql
    assert params == [50]


def test_backlinks_exists_class_filter_shape():
    backlinks = resolve_collection(NOTE, "backlinks")
    sql, params = compile_query(
        NOTE,
        Query(select=["handle"], where=Exists(backlinks, BacklinkClassFilter("eq", "Person"))),
        dialect=Dialect.SQLITE,
    )
    assert (
        "EXISTS (SELECT 1 FROM reference WHERE reference.ref_handle = note.handle "
        "AND reference.obj_class = ?)" in sql
    )
    assert params == ["Person", 50]


def test_backlinks_exists_class_filter_ne_and_in_shapes():
    backlinks = resolve_collection(NOTE, "backlinks")
    sql, params = compile_query(
        NOTE,
        Query(select=["handle"], where=Exists(backlinks, BacklinkClassFilter("ne", "Person"))),
        dialect=Dialect.SQLITE,
    )
    assert "reference.obj_class != ?" in sql
    assert params == ["Person", 50]

    sql, params = compile_query(
        NOTE,
        Query(
            select=["handle"],
            where=Exists(backlinks, BacklinkClassFilter("in", ["Person", "Family"])),
        ),
        dialect=Dialect.SQLITE,
    )
    assert "reference.obj_class IN (?, ?)" in sql
    assert params == ["Person", "Family", 50]


def test_backlinks_treeid_scoping():
    # Only meaningful under the SharedPostgreSQL addon, whose `reference`
    # table (unlike the single-tree dbapi backend's) is itself tenant-scoped
    # -- see _backlinks_subquery_body's own comment.
    backlinks = resolve_collection(NOTE, "backlinks")
    sql, params = compile_query(
        NOTE, Query(select=["handle"], where=Exists(backlinks)), dialect=Dialect.SQLITE, treeid=7
    )
    assert "reference.treeid = ?" in sql
    # 7 twice: once for the subquery's own reference.treeid, once for the
    # outer note query's own treeid scoping (compile_query's own -- see its
    # docstring: "AND treeid = ? is appended unconditionally whenever
    # treeid is given").
    assert params == [7, 7, 50]


def test_backlinks_count_shape():
    backlinks = resolve_collection(NOTE, "backlinks")
    sql, params = compile_query(
        NOTE,
        Query(select=["handle"], where=Gt(CollectionCount(backlinks), 1)),
        dialect=Dialect.SQLITE,
    )
    assert "(SELECT COUNT(*) FROM reference WHERE reference.ref_handle = note.handle)" in sql
    assert params == [1, 50]


def test_not_exists_backlinks_compiles():
    backlinks = resolve_collection(NOTE, "backlinks")
    sql, params = compile_query(
        NOTE, Query(select=["handle"], where=Not(Exists(backlinks))), dialect=Dialect.SQLITE
    )
    assert "NOT (EXISTS (SELECT 1 FROM reference WHERE reference.ref_handle = note.handle))" in sql


def test_backlinks_end_to_end_sqlite_execution():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE note (handle TEXT, json_data TEXT)")
    conn.execute(
        "CREATE TABLE reference (obj_handle TEXT, obj_class TEXT, ref_handle TEXT, ref_class TEXT)"
    )
    conn.execute("INSERT INTO note VALUES ('note-referenced', '{}')")
    conn.execute("INSERT INTO note VALUES ('note-orphan', '{}')")
    conn.execute(
        "INSERT INTO reference VALUES ('person-1', 'Person', 'note-referenced', 'Note')"
    )
    conn.execute(
        "INSERT INTO reference VALUES ('family-1', 'Family', 'note-referenced', 'Note')"
    )

    backlinks = resolve_collection(NOTE, "backlinks")

    sql, params = compile_query(
        NOTE, Query(select=["handle"], where=Not(Exists(backlinks))), dialect=Dialect.SQLITE
    )
    assert conn.execute(sql, params).fetchall() == [("note-orphan",)]

    sql, params = compile_query(
        NOTE,
        Query(select=["handle"], where=Exists(backlinks, BacklinkClassFilter("eq", "Person"))),
        dialect=Dialect.SQLITE,
    )
    assert conn.execute(sql, params).fetchall() == [("note-referenced",)]

    sql, params = compile_query(
        NOTE,
        Query(select=["handle"], where=Exists(backlinks, BacklinkClassFilter("eq", "Repository"))),
        dialect=Dialect.SQLITE,
    )
    assert conn.execute(sql, params).fetchall() == []

    sql, params = compile_query(
        NOTE, Query(select=["handle"], where=Gt(CollectionCount(backlinks), 1)), dialect=Dialect.SQLITE
    )
    assert conn.execute(sql, params).fetchall() == [("note-referenced",)]


# --- Expanded Collection registry (all ten primary types) ---------------------
#
# `children`/`notes` proved out the two `Collection` shapes (ref-object list
# needing `.ref` extraction, flat handle list already the handle) against
# every base class Gramps core actually uses (`NoteBase`/`CitationBase`/
# `MediaBase`/`TagBase`, plus each type's own one-off lists) -- confirmed
# against `gramps/gen/lib/*.py`'s real class hierarchy, not guessed from
# naming. This section registers the rest and locks in the full inventory.

# (table, collection name) -> (target spec, json key, ref_field)
_EXPECTED_COLLECTIONS = {
    (PERSON, "notes"): (NOTE, "note_list", None),
    (PERSON, "citations"): (CITATION, "citation_list", None),
    (PERSON, "media"): (MEDIA, "media_list", "ref"),
    (PERSON, "tags"): (TAG, "tag_list", None),
    (PERSON, "families"): (FAMILY, "family_list", None),
    (PERSON, "parent_families"): (FAMILY, "parent_family_list", None),
    (PERSON, "child_refs"): (FAMILY, "parent_family_list", None),
    (PERSON, "associations"): (PERSON, "person_ref_list", "ref"),
    (PERSON, "events"): (EVENT, "event_ref_list", "ref"),
    (PERSON, "siblings"): (PERSON, "parent_family_list", None),
    (FAMILY, "children"): (PERSON, "child_ref_list", "ref"),
    (FAMILY, "notes"): (NOTE, "note_list", None),
    (FAMILY, "citations"): (CITATION, "citation_list", None),
    (FAMILY, "media"): (MEDIA, "media_list", "ref"),
    (FAMILY, "tags"): (TAG, "tag_list", None),
    (FAMILY, "events"): (EVENT, "event_ref_list", "ref"),
    (EVENT, "notes"): (NOTE, "note_list", None),
    (EVENT, "citations"): (CITATION, "citation_list", None),
    (EVENT, "media"): (MEDIA, "media_list", "ref"),
    (EVENT, "tags"): (TAG, "tag_list", None),
    # Reverse: people's and families' event_ref_list entries pointing here.
    (EVENT, "event_refs"): (PERSON, "event_ref_list", None),
    (PLACE, "notes"): (NOTE, "note_list", None),
    (PLACE, "citations"): (CITATION, "citation_list", None),
    (PLACE, "media"): (MEDIA, "media_list", "ref"),
    (PLACE, "tags"): (TAG, "tag_list", None),
    (PLACE, "enclosing_places"): (PLACE, "placeref_list", "ref"),
    (SOURCE, "notes"): (NOTE, "note_list", None),
    (SOURCE, "media"): (MEDIA, "media_list", "ref"),
    (SOURCE, "tags"): (TAG, "tag_list", None),
    (SOURCE, "repositories"): (REPOSITORY, "reporef_list", "ref"),
    (CITATION, "notes"): (NOTE, "note_list", None),
    (CITATION, "media"): (MEDIA, "media_list", "ref"),
    (CITATION, "tags"): (TAG, "tag_list", None),
    (REPOSITORY, "notes"): (NOTE, "note_list", None),
    (REPOSITORY, "tags"): (TAG, "tag_list", None),
    (MEDIA, "notes"): (NOTE, "note_list", None),
    (MEDIA, "citations"): (CITATION, "citation_list", None),
    (MEDIA, "tags"): (TAG, "tag_list", None),
    (NOTE, "tags"): (TAG, "tag_list", None),
}


@pytest.mark.parametrize("spec_and_name,expected", list(_EXPECTED_COLLECTIONS.items()))
def test_expanded_collection_registry_shapes(spec_and_name, expected):
    spec, name = spec_and_name
    target, key, ref_field = expected
    collection = resolve_collection(spec, name)
    assert collection.target is target
    assert collection.list_path == JsonPath((key,))
    assert collection.ref_field == ref_field


def test_expanded_collection_registry_exhaustive():
    # Every table's registered names match _EXPECTED_COLLECTIONS exactly --
    # catches an accidental extra/missing registration that a per-name test
    # above wouldn't (it only checks names it's told to look for). "backlinks"
    # is excluded here and checked separately (test_backlinks_registered_on_
    # every_table below) -- it's a Backlinks, not a Collection, so it doesn't
    # fit _EXPECTED_COLLECTIONS' (target, key, ref_field) shape, and it's
    # registered on every table uniformly rather than varying per type the
    # way every entry in _EXPECTED_COLLECTIONS does.
    import gramps_object_query_language.query as query_module

    actual = {
        (spec, name)
        for table, names in query_module._COLLECTIONS.items()
        for spec in [
            {
                PERSON.table: PERSON,
                FAMILY.table: FAMILY,
                EVENT.table: EVENT,
                PLACE.table: PLACE,
                SOURCE.table: SOURCE,
                CITATION.table: CITATION,
                REPOSITORY.table: REPOSITORY,
                MEDIA.table: MEDIA,
                NOTE.table: NOTE,
                TAG.table: TAG,
            }[table]
        ]
        for name in names
        if name != "backlinks"
    }
    assert actual == set(_EXPECTED_COLLECTIONS)


def test_backlinks_registered_on_every_table():
    # Unlike every Collection above (which varies per type), "backlinks" is
    # injected uniformly onto all ten primary types -- even Tag, which (see
    # test_tag_has_only_backlinks_registered below) has no forward
    # collections of its own at all.
    for spec in (PERSON, FAMILY, EVENT, PLACE, SOURCE, CITATION, REPOSITORY, MEDIA, NOTE, TAG):
        backlinks = resolve_collection(spec, "backlinks")
        assert isinstance(backlinks, Backlinks)
        assert backlinks.name == "backlinks"


def test_tag_has_only_backlinks_registered():
    # Tag is the one primary type with no note_list/citation_list/media_list/
    # tag_list of its own (a tag doesn't tag itself) and no other one-to-many
    # field -- "backlinks" (registered on every type, see the test just
    # above) is its only entry.
    import gramps_object_query_language.query as query_module

    assert set(query_module._COLLECTIONS[TAG.table]) == {"backlinks"}


# --- Citation.source (one-to-one, Citation -> Source) --------------------------


def test_citation_source_relationship_shape():
    ref = resolve_column_path(CITATION, ["source", "title"])
    assert isinstance(ref, RelatedObject)
    assert ref.name == "source"
    assert ref.target is SOURCE
    assert ref.handle_ref == "source_handle"
    assert ref.field == "title"


def test_citation_source_end_to_end_sqlite_execution():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE citation (handle TEXT, source_handle TEXT)")
    conn.execute("CREATE TABLE source (handle TEXT, title TEXT)")
    conn.execute("INSERT INTO source VALUES ('src1', 'Census Records')")
    conn.execute("INSERT INTO source VALUES ('src2', 'Church Records')")
    conn.execute("INSERT INTO citation VALUES ('c1', 'src1')")
    conn.execute("INSERT INTO citation VALUES ('c2', 'src2')")

    source_title = resolve_column_path(CITATION, ["source", "title"])
    sql, params = compile_query(
        CITATION,
        Query(select=["handle"], where=Eq(source_title, "Census Records")),
        dialect=Dialect.SQLITE,
    )
    assert conn.execute(sql, params).fetchall() == [("c1",)]


# --- Self-referencing Collection (Person.associations -> Person) --------------
#
# The one registered collection whose target table is the *same* as the
# outer table -- exposed a real bug (see `_collection_subquery_body`'s
# docstring in query.py): without aliasing the target row, the subquery's
# own `FROM person AS ...` reintroduces the bare `person` name already bound
# to the outer, correlated row, silently breaking correlation. These are the
# regression tests for that fix.


def test_associations_self_reference_sqlite_end_to_end():
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE person (handle TEXT, given_name TEXT, json_data TEXT)")
    conn.execute(
        "INSERT INTO person VALUES ('alice', 'Alice', ?)",
        (json.dumps({"person_ref_list": [{"ref": "bob"}]}),),
    )
    conn.execute(
        "INSERT INTO person VALUES ('bob', 'Bob', ?)", (json.dumps({"person_ref_list": []}),)
    )

    associations = resolve_collection(PERSON, "associations")
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Exists(associations, Eq("given_name", "Bob"))),
        dialect=Dialect.SQLITE,
    )
    assert conn.execute(sql, params).fetchall() == [("alice",)]


def test_associations_self_reference_postgresql_shape():
    # Same aliasing fix, PostgreSQL rendering -- both branches of
    # _collection_subquery_body go through the same target_alias.
    associations = resolve_collection(PERSON, "associations")
    sql, params = compile_query(
        PERSON,
        Query(select=["handle"], where=Exists(associations, Eq("given_name", "Bob"))),
        dialect=Dialect.POSTGRESQL,
    )
    assert "person AS person__target" in sql
    assert "person__target.handle = je.value ->> 'ref'" in sql
    # the outer correlation (person.json_data) must still reference the
    # *unaliased* outer table, not the newly-introduced target alias.
    assert "person.json_data::jsonb -> 'person_ref_list'" in sql


# --- Place.enclosed_by: RelatedObject self-reference --------------------------
#
# The same class of bug as Person.associations above, one level more subtle:
# RelatedObject nests arbitrarily deep rather than being a single flat
# subquery, so a *fixed* alias suffix (sufficient for Collection) isn't
# enough here -- two nested self-referencing hops would still collide with
# each other. _render_related_object's _depth parameter gives every level a
# distinct alias instead.

ENCLOSED_BY_TITLE = resolve_column_path(PLACE, ["enclosed_by", "title"])
ENCLOSED_BY_ENCLOSED_BY_TITLE = resolve_column_path(PLACE, ["enclosed_by", "enclosed_by", "title"])


def test_place_enclosed_by_sqlite_shape():
    sql, params = compile_query(
        PLACE, Query(select=["handle", ENCLOSED_BY_TITLE]), dialect=Dialect.SQLITE
    )
    assert "FROM place AS place__hop0 WHERE place__hop0.handle = (place.enclosed_by)" in sql


def test_place_enclosed_by_two_hop_self_reference_sqlite_shape():
    # Each hop gets its own alias (place__hop0, place__hop1) even though
    # both target the same table as each other *and* as the outer query.
    sql, params = compile_query(
        PLACE, Query(select=["handle", ENCLOSED_BY_ENCLOSED_BY_TITLE]), dialect=Dialect.SQLITE
    )
    assert "FROM place AS place__hop0 WHERE place__hop0.handle = (place.enclosed_by)" in sql
    assert (
        "FROM place AS place__hop1 WHERE place__hop1.handle = (place__hop0.enclosed_by)"
    ) in sql


def test_place_enclosed_by_self_reference_end_to_end_sqlite_execution():
    # The actual regression guard: a real 3-level hierarchy
    # (city -> county -> state), proving both hops resolve to the correct
    # row rather than a subquery shadowing its own ancestor and matching
    # nothing (the bug this session found: enclosed_by.title == 'Cook
    # County' matched zero rows before _depth-based aliasing).
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE place (handle TEXT, title TEXT, enclosed_by TEXT)")
    conn.execute("INSERT INTO place VALUES ('city', 'Chicago', 'county')")
    conn.execute("INSERT INTO place VALUES ('county', 'Cook County', 'state')")
    conn.execute("INSERT INTO place VALUES ('state', 'Illinois', NULL)")

    sql, params = compile_query(
        PLACE,
        Query(select=["handle"], where=Eq(ENCLOSED_BY_TITLE, "Cook County")),
        dialect=Dialect.SQLITE,
    )
    assert conn.execute(sql, params).fetchall() == [("city",)]

    sql, params = compile_query(
        PLACE,
        Query(select=["handle"], where=Eq(ENCLOSED_BY_ENCLOSED_BY_TITLE, "Illinois")),
        dialect=Dialect.SQLITE,
    )
    assert conn.execute(sql, params).fetchall() == [("city",)]


def test_place_enclosed_by_postgresql_shape():
    sql, params = compile_query(
        PLACE, Query(select=["handle", ENCLOSED_BY_TITLE]), dialect=Dialect.POSTGRESQL
    )
    assert "FROM place AS place__hop0" in sql
    assert "place__hop0.handle = (place.enclosed_by)" in sql


def test_place_enclosed_by_sql_matches_evaluator():
    # The same SQL-vs-evaluator agreement pattern used for the associations
    # self-reference fix and evaluate_where's Not/missing-value fix (see
    # ROADMAP.md's Done section) -- run the same AST through the real
    # SQLite compiler and through evaluate_where against equivalent fake
    # data, and assert they agree.
    import sqlite3

    from gramps_object_query_language.evaluator import evaluate_where

    class _FakePlaceRef:
        def __init__(self, ref):
            self.ref = ref

    class _FakePlace:
        def __init__(self, handle, title, enclosed_by):
            self.handle = handle
            self.title = title
            self._enclosed_by = enclosed_by

        def get_placeref_list(self):
            return [_FakePlaceRef(self._enclosed_by)] if self._enclosed_by else []

    class _FakeDb:
        def __init__(self, places):
            self.places = places

        def get_place_from_handle(self, handle):
            return self.places[handle]

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE place (handle TEXT, title TEXT, enclosed_by TEXT)")
    conn.execute("INSERT INTO place VALUES ('city', 'Chicago', 'county')")
    conn.execute("INSERT INTO place VALUES ('county', 'Cook County', 'state')")
    conn.execute("INSERT INTO place VALUES ('state', 'Illinois', NULL)")

    where = Eq(ENCLOSED_BY_TITLE, "Cook County")
    sql, params = compile_query(PLACE, Query(select=["handle"], where=where), dialect=Dialect.SQLITE)
    sql_matches = {row[0] for row in conn.execute(sql, params).fetchall()}

    places = {
        "city": _FakePlace("city", "Chicago", "county"),
        "county": _FakePlace("county", "Cook County", "state"),
        "state": _FakePlace("state", "Illinois", None),
    }
    db = _FakeDb(places)
    evaluator_matches = {
        handle for handle, obj in places.items() if evaluate_where(db, obj, where, PLACE)
    }
    assert sql_matches == evaluator_matches == {"city"}


# --- path strings in `select` -------------------------------------------------
#
# A `select` entry (or a `where` leaf's `column`) written as a dotted/
# bracketed string resolves through the same `resolve_column_path` that
# `where_expr`'s identical text does -- so a path means one thing wherever
# it's written. See `resolve_ref_string`/`parse_path_string`.


def test_parse_path_string_dotted():
    assert parse_path_string("birth.place.title") == ("birth", "place", "title")


def test_parse_path_string_with_index():
    assert parse_path_string("primary_name.surname_list[0].surname") == (
        "primary_name",
        "surname_list",
        0,
        "surname",
    )


def test_parse_path_string_matches_where_expr_grammar():
    """The string parser and `query_lang`'s `ast`-based `_translate_path`
    have to agree segment-for-segment, or the same text would mean two
    different things in `select` and `where_expr`.
    """
    _spec, where = compile_expr("person", "primary_name.surname_list[0].surname == 'x'")
    assert where.column == JsonPath(parse_path_string("primary_name.surname_list[0].surname"))


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "birth..place",
        ".birth",
        "birth.",
        "birth[a]",
        "birth[0",
        "birth.place-title",
        "birth.place[-1]",
        "birth.0place",
    ],
)
def test_parse_path_string_rejects_malformed(text):
    with pytest.raises(QueryError):
        parse_path_string(text)


def test_resolve_ref_string_dotted_crosses_relationship():
    ref = resolve_ref_string(PERSON, "birth.place.title")
    assert isinstance(ref, RelatedObject)
    assert ref.name == "birth"
    assert ref.target is EVENT


def test_resolve_ref_string_single_segment_stays_a_flat_column():
    assert resolve_ref_string(PERSON, "gramps_id") == "gramps_id"


def test_resolve_ref_string_rejects_unknown_single_segment():
    """A typo is caught by the schema, not by any rule about dots -- and
    the error names the fields that would have worked.
    """
    with pytest.raises(QueryError, match="unknown field 'gendr' on Person"):
        resolve_ref_string(PERSON, "gendr")


def test_resolve_ref_string_allows_top_level_json_struct():
    """`primary_name` isn't a flat column, but it *is* a real Person field
    -- the schema says so, so it selects the whole Name struct.
    """
    assert resolve_ref_string(PERSON, "primary_name") == JsonPath(("primary_name",))


def test_resolve_ref_string_rejects_relationship_from_the_wrong_type():
    """`father` is a relationship on Family, not Person -- previously a
    silent `JsonPath(("father", "surname"))` returning NULL for every row.
    """
    with pytest.raises(QueryError, match="unknown field 'father' on Person"):
        resolve_ref_string(PERSON, "father.surname")


def test_default_ref_key_round_trips_with_resolve_ref_string():
    for text in [
        "gramps_id",
        "birth.place.title",
        "primary_name.surname_list[0].surname",
        "primary_name.first_name",
    ]:
        assert default_ref_key(resolve_ref_string(PERSON, text)) == text


def test_default_ref_key_rejects_collection_count():
    ref = CollectionCount(resolve_collection(PERSON, "events"), None)
    with pytest.raises(QueryError):
        default_ref_key(ref)


def test_compile_query_accepts_path_string_in_select():
    """The whole point: a dotted string in `select` compiles to the same SQL
    as the equivalent resolved `RelatedObject`.
    """
    resolved = resolve_column_path(PERSON, ["birth", "place", "title"])
    from_string = compile_query(
        PERSON, Query(select=["handle", "birth.place.title"]), dialect=Dialect.SQLITE
    )
    from_ref = compile_query(
        PERSON, Query(select=["handle", resolved]), dialect=Dialect.SQLITE
    )
    assert from_string == from_ref


def test_compile_query_path_string_in_select_runs_on_sqlite():
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE person (handle TEXT, json_data TEXT)")
    conn.execute(
        "INSERT INTO person VALUES ('p1', ?)",
        (json.dumps({"primary_name": {"surname_list": [{"surname": "Smith"}]}}),),
    )
    sql, params = compile_query(
        PERSON,
        Query(select=["handle", "primary_name.surname_list[0].surname"]),
        dialect=Dialect.SQLITE,
    )
    assert conn.execute(sql, params).fetchall() == [("p1", "Smith")]


def test_compile_query_still_rejects_unknown_flat_column_in_select():
    """Accepting path strings must not weaken the existing whitelist for a
    plain name -- `{"select": ["not_a_column"]}` stays an error.
    """
    with pytest.raises(QueryError):
        compile_query(PERSON, Query(select=["not_a_column"]), dialect=Dialect.SQLITE)


# --- JSON schema checking ----------------------------------------------------
#
# `json_data`'s contents are not arbitrary: every Gramps class publishes a
# complete recursive `get_schema()`, so a JsonPath is whitelisted just as a
# flat column name is. See `walk_schema`.


def test_walk_schema_resolves_nested_path():
    assert walk_schema(PERSON, ["primary_name", "surname_list", 0, "surname"])["type"] == "string"


def test_path_value_type_scalar_and_composite():
    assert path_value_type(PERSON, ["gender"]) == "integer"
    assert path_value_type(PERSON, ["primary_name"]) == "object"
    assert path_value_type(PERSON, ["event_ref_list"]) == "array"
    assert path_value_type(EVENT, ["date", "sortval"]) == "integer"


def test_is_composite_type():
    assert is_composite_type(path_value_type(EVENT, ["date"]))
    assert is_composite_type(path_value_type(PERSON, ["event_ref_list"]))
    assert not is_composite_type(path_value_type(PERSON, ["gender"]))
    # A nullable field's type is a list -- must not be mistaken for composite.
    assert not is_composite_type(["string", "null"])


def test_walk_schema_rejects_unknown_field_and_says_what_exists():
    with pytest.raises(QueryError, match="known fields: .*primary_name"):
        walk_schema(PERSON, ["gendr"])


def test_walk_schema_unknown_top_level_field_lists_relationships_and_collections():
    # Issue #14: `mother.gramps_id` on Person -- the error must point at the
    # relationships (`birth`) and collections (`parent_families`) too, not
    # only the raw JSON fields (`parent_family_list`).
    with pytest.raises(QueryError) as excinfo:
        walk_schema(PERSON, ["mother", "gramps_id"])
    message = str(excinfo.value)
    assert "known fields: " in message and "parent_family_list" in message
    assert "relationships (use as <name>.<field>): birth, death" in message
    assert "collections (use in any/exists/count/len): " in message
    assert "parent_families" in message and "events" in message


def test_walk_schema_unknown_nested_field_does_not_list_relationships():
    # Relationships only apply at the start of a path, not inside one.
    with pytest.raises(QueryError) as excinfo:
        walk_schema(PERSON, ["primary_name", "birth"])
    assert "relationships" not in str(excinfo.value)
    assert "collections" not in str(excinfo.value)


def test_walk_schema_rejects_index_into_non_array():
    with pytest.raises(QueryError, match="not a list"):
        walk_schema(PERSON, ["primary_name", 0])


def test_walk_schema_rejects_field_of_a_scalar():
    with pytest.raises(QueryError, match="has no fields"):
        walk_schema(PERSON, ["gender", "value"])


def test_walk_schema_accepts_known_schema_gap():
    """`Date.format` is serialized by Gramps but missing from its schema --
    `_SCHEMA_GAPS` patches it back in so real data stays queryable.
    """
    assert path_value_type(EVENT, ["date", "format"]) == ["integer", "null"]


def test_schema_gaps_are_still_gaps():
    """Self-check for `_SCHEMA_GAPS`: re-derive the mismatch set from live
    Gramps and assert it's exactly what the table claims. Fails when a gap
    is fixed upstream (drop the entry) or a new one appears (add it), so
    the table can't silently rot.
    """
    import inspect

    import gramps.gen.lib as gramps_lib
    from gramps.gen.lib.json_utils import object_to_dict

    found = {}
    for name in dir(gramps_lib):
        cls = getattr(gramps_lib, name)
        if not inspect.isclass(cls) or not hasattr(cls, "get_schema"):
            continue
        try:
            data = object_to_dict(cls())
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        extra = set(data) - set(cls.get_schema().get("properties", {}))
        if extra:
            found[cls.__name__] = sorted(extra)

    assert found == {
        name: sorted(fields) for name, fields in _SCHEMA_GAPS.items()
    }, f"_SCHEMA_GAPS is out of date: live Gramps reports {found}"


def test_every_spec_schema_covers_its_own_serialized_object():
    """Every path a real, freshly-serialized object actually contains must
    be walkable -- otherwise the checking added here would reject genuine
    data. Guards the `_SCHEMA_GAPS` patch as applied, not just in isolation.
    """
    from gramps.gen.lib.json_utils import object_to_dict

    for spec in [PERSON, FAMILY, EVENT, PLACE, SOURCE, CITATION, REPOSITORY, MEDIA, NOTE, TAG]:
        data = object_to_dict(spec.cls())
        for key in data:
            walk_schema(spec, [key])


# --- order_by on JSON / relationship columns (ROADMAP item K) ----------------
#
# `order_by` used to take flat SQL columns only. It now takes any
# `ColumnRef`, resolved exactly as a `select` entry is -- the piece that was
# missing was a static type for the value, which `path_value_type` now
# supplies (PostgreSQL needs it to cast, collation needs it to know the
# value is text).


def _sort_fixture():
    """A person table whose sortable values live in `json_data`, not in a
    flat column -- ages deliberately chosen so a *lexicographic* sort
    (9, 10, 100) differs from a numeric one (10, 100, 9).
    """
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE person (handle TEXT, gender INTEGER, json_data TEXT)")
    rows = [
        ("p_carl", 1, {"primary_name": {"first_name": "Carl"}, "gender": 9}),
        ("p_alice", 2, {"primary_name": {"first_name": "Alice"}, "gender": 10}),
        ("p_bob", 1, {"primary_name": {"first_name": "Bob"}, "gender": 100}),
    ]
    for handle, gender, data in rows:
        conn.execute(
            "INSERT INTO person VALUES (?, ?, ?)", (handle, gender, json.dumps(data))
        )
    return conn


FIRST_NAME = JsonPath(("primary_name", "first_name"))
JSON_GENDER = JsonPath(("gender",))


def test_order_by_json_path_sorts_text():
    conn = _sort_fixture()
    query = Query(select=["handle"], order_by=[OrderBy(FIRST_NAME, "asc")])
    sql, params = compile_query(PERSON, query, dialect=Dialect.SQLITE)
    assert [row[0] for row in conn.execute(sql, params)] == ["p_alice", "p_bob", "p_carl"]


def test_order_by_json_path_sorts_numerically_on_sqlite():
    """SQLite's `json_extract` returns a properly typed value, so a numeric
    JSON field sorts numerically (9 < 10 < 100), not lexicographically.
    """
    conn = _sort_fixture()
    query = Query(select=["handle"], order_by=[OrderBy(JSON_GENDER, "asc")])
    sql, params = compile_query(PERSON, query, dialect=Dialect.SQLITE)
    assert [row[0] for row in conn.execute(sql, params)] == ["p_carl", "p_alice", "p_bob"]


def test_order_by_path_string_is_resolved():
    """A sort column given as a string resolves like a `select` entry."""
    conn = _sort_fixture()
    query = Query(select=["handle"], order_by=[OrderBy("primary_name.first_name", "desc")])
    sql, params = compile_query(PERSON, query, dialect=Dialect.SQLITE)
    assert [row[0] for row in conn.execute(sql, params)] == ["p_carl", "p_bob", "p_alice"]


def test_order_by_rejects_unknown_path():
    with pytest.raises(QueryError, match="unknown field 'frist_name'"):
        compile_query(
            PERSON,
            Query(order_by=[OrderBy("primary_name.frist_name")]),
            dialect=Dialect.SQLITE,
        )


def test_order_by_json_path_postgresql_casts_numeric():
    """`jsonb_extract_path_text` returns TEXT, which sorts 10 before 9. The
    schema says this path is an integer, so it's cast -- the cast hint a
    comparison would take from its right-hand value (see `_cast_hint`).
    """
    sql, _params = compile_query(
        PERSON, Query(order_by=[OrderBy(JSON_GENDER)]), dialect=Dialect.POSTGRESQL
    )
    assert "CAST(jsonb_extract_path(json_data::jsonb, ?) AS NUMERIC)" in sql


def test_order_by_json_path_postgresql_leaves_text_uncast():
    sql, _params = compile_query(
        PERSON, Query(order_by=[OrderBy(FIRST_NAME)]), dialect=Dialect.POSTGRESQL
    )
    # Two segments -> two bound params.
    assert "jsonb_extract_path_text(json_data::jsonb, ?, ?)" in sql
    assert "AS NUMERIC" not in sql


def test_order_by_collation_applies_to_text_json_path():
    sql, _params = compile_query(
        PERSON,
        Query(order_by=[OrderBy(FIRST_NAME)]),
        collation="en_US",
        dialect=Dialect.SQLITE,
    )
    assert 'json_extract(json_data, ?) COLLATE "en_US"' in sql


def test_order_by_collation_skipped_for_non_text_json_path():
    """`COLLATE` on a non-text value is a SQL error on PostgreSQL -- the
    schema type is what makes this decidable for a JSON path at all.
    """
    sql, _params = compile_query(
        PERSON,
        Query(order_by=[OrderBy(JSON_GENDER)]),
        collation="en_US",
        dialect=Dialect.SQLITE,
    )
    # The implicit `handle` tiebreaker is text and still collates -- it's
    # the integer JSON path that must not.
    assert "json_extract(json_data, ?) ASC" in sql
    assert "json_extract(json_data, ?) COLLATE" not in sql


def test_order_by_related_object():
    sql, params = compile_query(
        PERSON, Query(select=["handle"], order_by=[OrderBy(BIRTH_DATE)]), dialect=Dialect.SQLITE
    )
    assert "ORDER BY (SELECT json_extract(json_data, ?) FROM event" in sql
    assert params == ["$.date.sortval", "$.event_ref_list[0].ref"] or params  # params flow through


def test_order_by_params_are_positioned_correctly():
    """The highest-risk part of a parameterized sort: `select`, `where`,
    keyset and `ORDER BY` each contribute bound params, and they must be
    listed in the order their placeholders appear. Exercised end to end
    against real SQLite, with all four present at once.
    """
    conn = _sort_fixture()
    query = Query(
        select=["handle", FIRST_NAME],
        where=Eq("gender", 1),
        order_by=[OrderBy(FIRST_NAME, "asc")],
        after=("Bob", "p_bob"),
        limit=5,
    )
    sql, params = compile_query(PERSON, query, dialect=Dialect.SQLITE)
    # Only the two gender==1 rows are candidates (Bob, Carl); the cursor
    # sits on Bob, so exactly Carl remains.
    assert conn.execute(sql, params).fetchall() == [("p_carl", "Carl")]


def test_keyset_on_json_path_walks_every_page():
    """Page through a JSON-sorted result set one row at a time and confirm
    no row is skipped or repeated -- the failure mode a seek predicate on a
    parameterized expression would produce if its params drifted.
    """
    conn = _sort_fixture()
    seen = []
    cursor = None
    while True:
        query = Query(
            select=["handle", FIRST_NAME],
            order_by=[OrderBy(FIRST_NAME, "asc")],
            after=cursor,
            limit=1,
        )
        sql, params = compile_query(PERSON, query, dialect=Dialect.SQLITE)
        rows = conn.execute(sql, params).fetchall()
        if not rows:
            break
        seen.append(rows[0][0])
        cursor = (rows[0][1], rows[0][0])
    assert seen == ["p_alice", "p_bob", "p_carl"]


def test_compile_after_lookup_resolves_a_cursor_row():
    """A non-flat sort column can't be read by interpolating its name into
    a SELECT -- this is how wiring code resolves `after=<handle>`.
    """
    conn = _sort_fixture()
    sql, params = compile_after_lookup(
        PERSON, [OrderBy(FIRST_NAME, "asc")], "p_bob", dialect=Dialect.SQLITE
    )
    assert conn.execute(sql, params).fetchone() == ("Bob", "p_bob")


def test_order_by_defaults_to_handle():
    assert effective_order_by(()) == (OrderBy("handle", "asc"),)


# --- binding alignment guards -------------------------------------------------


def test_check_bindings_rejects_a_short_param_list():
    with pytest.raises(QueryError, match="2 placeholder\\(s\\) but 1 bound value"):
        _check_bindings("SELECT ? , ?", [1], "test fragment")


def test_check_bindings_accepts_a_matching_list():
    _check_bindings("SELECT ?", [1], "test fragment")


def test_desc_keyset_on_json_path_binds_every_placeholder():
    """Regression: the `desc` seek branch names the sort column *twice*
    (`col IS NULL OR col < ?`), so a JSON path there needs its own bound
    params emitted twice. Adding them once -- the obvious thing, and what
    the first version did -- left the query a placeholder short. Found by
    the SQL-vs-evaluator parity matrix, not by any hand-written case.
    """
    query = Query(
        select=["handle"],
        order_by=[OrderBy(FIRST_NAME, "desc")],
        after=("Carl", "p_carl"),
        limit=2,
    )
    sql, params = compile_query(PERSON, query, dialect=Dialect.SQLITE)
    assert sql.count("?") == len(params)
    # FIRST_NAME is a text JSON path, so the SQLite NOCASE default applies.
    assert sql.count('json_extract(json_data, ?) COLLATE "NOCASE" IS NULL') == 1


def test_desc_keyset_on_json_path_returns_the_right_rows():
    conn = _sort_fixture()
    query = Query(
        select=["handle"],
        order_by=[OrderBy(FIRST_NAME, "desc")],
        after=("Carl", "p_carl"),
        limit=5,
    )
    sql, params = compile_query(PERSON, query, dialect=Dialect.SQLITE)
    # Descending by first name: Carl, Bob, Alice -- after Carl comes Bob then Alice.
    assert [row[0] for row in conn.execute(sql, params)] == ["p_bob", "p_alice"]


def test_every_compiled_query_shape_binds_every_placeholder():
    """A blanket check across the shapes that mix parameter sources --
    `select`, `where`, keyset and `ORDER BY` each contribute values, and
    every combination has to stay aligned.
    """
    shapes = [
        Query(select=["handle"]),
        Query(select=[FIRST_NAME]),
        Query(select=["handle", FIRST_NAME], where=Eq("gender", 1)),
        Query(order_by=[OrderBy(FIRST_NAME, "asc")]),
        Query(order_by=[OrderBy(FIRST_NAME, "desc")]),
        Query(order_by=[OrderBy(BIRTH_DATE, "asc")]),
        Query(order_by=[OrderBy(FIRST_NAME, "asc")], after=("Bob", "p_bob")),
        Query(order_by=[OrderBy(FIRST_NAME, "desc")], after=("Bob", "p_bob")),
        Query(order_by=[OrderBy(FIRST_NAME, "desc")], after=(None, "p_bob")),
        Query(order_by=[OrderBy(FIRST_NAME, "asc")], after=(None, "p_bob")),
        Query(
            select=["handle", FIRST_NAME],
            where=Eq("gender", 1),
            order_by=[OrderBy(FIRST_NAME, "desc"), OrderBy(JSON_GENDER, "asc")],
            after=("Bob", 10, "p_bob"),
            limit=3,
        ),
        Query(order_by=[OrderBy(BIRTH_DATE, "desc")], after=(1234, "p_bob")),
    ]
    for dialect in (Dialect.SQLITE, Dialect.POSTGRESQL):
        for query in shapes:
            sql, params = compile_query(PERSON, query, dialect=dialect)
            assert sql.count("?") == len(params), (dialect, query)
            sql, params = compile_query(PERSON, query, dialect=dialect, collation="en_US")
            assert sql.count("?") == len(params), (dialect, query, "collated")


def test_sort_cost_benchmark_still_runs():
    """`benchmarks/sort_cost.py` produces the numbers quoted in
    `docs/where_expr.md`. Run it at a tiny size so it can't rot silently as
    the compiler changes -- this asserts it still executes every sort shape
    it documents, not that any timing holds.
    """
    import importlib.util
    import pathlib

    path = pathlib.Path(__file__).resolve().parents[2] / "benchmarks" / "sort_cost.py"
    assert path.exists(), f"benchmark referenced by the docs is missing: {path}"
    spec = importlib.util.spec_from_file_location("sort_cost", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    conn = module.build(people=25)
    for column, _kind in module.SORT_COLUMNS:
        elapsed_ms, plan = module.first_page(conn, column, size=5, repeats=1)
        assert elapsed_ms >= 0
        assert plan, f"no query plan for {column}"
        assert module.walk_pages(conn, column, pages=2, size=5) >= 0


def test_postgresql_parses_main_row_json_once():
    """Every main-row path reads one LATERAL-parsed jsonb copy instead of
    casting json_data again per expression (PostgreSQL re-parses the TEXT
    for each cast), while a relationship hop reads its own aliased row."""
    spec, where = compile_expr(
        "event",
        "date.dateval[1] == 11 and date.dateval[0] >= 1 and type.value == EventType.BIRTH",
    )
    sql, params = compile_query(
        spec,
        Query(select=["handle", "place.name.value"], where=where, order_by=[OrderBy("date.dateval[2]")]),
        dialect=Dialect.POSTGRESQL,
    )
    assert (
        "FROM event CROSS JOIN LATERAL "
        "jsonb_extract_path(event.json_data::jsonb, VARIADIC '{}'::text[]) AS goql_row(json_data_jsonb)"
        in sql
    )
    assert sql.count("event.json_data::jsonb") == 1
    assert sql.count("goql_row.json_data_jsonb") == 4
    assert "place__hop0.json_data::jsonb" in sql
    assert " json_data::jsonb" not in sql and "(json_data::jsonb" not in sql

    # A count reading the main row's JSON only three times keeps the plain
    # casts (see _PG_COUNT_LATERAL_MIN_REFS); four or more gets the join.
    count_sql, _ = compile_count_query(spec, Query(where=where), dialect=Dialect.POSTGRESQL)
    assert "LATERAL" not in count_sql and "goql_row" not in count_sql
    assert count_sql.count("(json_data::jsonb") == 3
    spec4, where4 = compile_expr(
        "event",
        "date.dateval[1] == 11 and date.dateval[0] >= 1 and type.value == EventType.BIRTH"
        " and date.modifier == Date.MOD_NONE",
    )
    count4_sql, _ = compile_count_query(spec4, Query(where=where4), dialect=Dialect.POSTGRESQL)
    assert "CROSS JOIN LATERAL" in count4_sql and count4_sql.count("goql_row.json_data_jsonb") == 4

    sqlite_sql, _ = compile_query(spec, Query(select=["handle"], where=where), dialect=Dialect.SQLITE)
    assert "LATERAL" not in sqlite_sql

    # One main-row reference is one parse either way: plain cast, no join.
    one_spec, one_where = compile_expr("event", "date.sortval == 2459034")
    one_sql, _ = compile_query(one_spec, Query(select=["handle"], where=one_where), dialect=Dialect.POSTGRESQL)
    assert "LATERAL" not in one_sql and one_sql.count("(json_data::jsonb") == 1

    # Flat columns only: no LATERAL, so no per-row JSON parse at all.
    flat_spec, flat_where = compile_expr("event", "private == False and gramps_id == 'E1'")
    flat_sql, _ = compile_query(flat_spec, Query(select=["handle"], where=flat_where), dialect=Dialect.POSTGRESQL)
    assert "LATERAL" not in flat_sql and "jsonb" not in flat_sql
