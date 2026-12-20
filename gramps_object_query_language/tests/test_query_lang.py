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

"""Tests for the "almost Python" expression parser (`gramps_webapi.api.query_lang`)."""

import re

import pytest

from gramps_object_query_language.query_lang import (
    VALID_LEAF_OPS,
    QueryLangError,
    compile_expr,
    compile_expr_for_spec,
    parse_expr,
    parse_order_by,
    parse_order_by_entry,
    parse_select,
    parse_select_entry,
    resolve_namespace,
    where_list_to_ast,
)
from gramps_object_query_language.query import (
    PERSON,
    FAMILY,
    FlatColumnRef,
    And,
    CollectionCount,
    Eq,
    Exists,
    Gt,
    Gte,
    JsonArrayCount,
    JsonArrayExists,
    JsonPath,
    Length,
    Lt,
    Not,
    Or,
    OrderBy,
    RelatedObject,
    Regex,
    QueryError,
    Query,
    Dialect,
    compile_query,
    resolve_column_path,
)


# --- namespace resolution -----------------------------------------------------


def test_resolve_namespace_lowercase():
    assert resolve_namespace("person") is PERSON


def test_resolve_namespace_class_name_casing():
    assert resolve_namespace("Person") is PERSON
    assert resolve_namespace("Family") is FAMILY


def test_resolve_namespace_unknown_raises():
    with pytest.raises(QueryLangError):
        resolve_namespace("bogus")


def test_resolve_namespace_no_single_letter_alias():
    with pytest.raises(QueryLangError):
        resolve_namespace("P")


# --- plain-column vs JsonPath resolution --------------------------------------


def test_single_segment_matching_flat_column_becomes_plain_string():
    assert parse_expr("person", "gender == 1") == [
        {"column": "gender", "op": "eq", "value": 1}
    ]


def test_multi_segment_path_becomes_json_path():
    result = parse_expr("person", "primary_name.first_name == 'John'")
    assert result == [
        {
            "column": {"json_path": ["primary_name", "first_name"]},
            "op": "eq",
            "value": "John",
        }
    ]


def test_single_segment_not_matching_flat_column_becomes_json_path():
    # "birth_year" isn't a real flat column on PERSON -- falls back to
    # json_path even though it's a single segment.
    result = parse_expr("person", "birth_year == 1900")
    assert result == [
        {"column": {"json_path": ["birth_year"]}, "op": "eq", "value": 1900}
    ]


def test_integer_subscript_becomes_int_segment():
    result = parse_expr("person", "primary_name.surname_list[0].surname == 'Smith'")
    assert result == [
        {
            "column": {
                "json_path": ["primary_name", "surname_list", 0, "surname"]
            },
            "op": "eq",
            "value": "Smith",
        }
    ]


# --- comparison operators ------------------------------------------------------


@pytest.mark.parametrize(
    "op_src,op_json",
    [
        ("==", "eq"),
        ("!=", "ne"),
        ("<", "lt"),
        ("<=", "lte"),
        (">", "gt"),
        (">=", "gte"),
    ],
)
def test_all_comparison_operators(op_src, op_json):
    result = parse_expr("person", f"gender {op_src} 1")
    assert result == [{"column": "gender", "op": op_json, "value": 1}]


def test_in_operator():
    result = parse_expr("person", "gender in [1, 2]")
    assert result == [{"column": "gender", "op": "in", "value": [1, 2]}]


def test_in_operator_requires_nonempty_list():
    with pytest.raises(QueryLangError):
        parse_expr("person", "gender in []")


def test_in_operator_rejects_non_list_rhs():
    with pytest.raises(QueryLangError):
        parse_expr("person", "gender in (1, 2)")  # tuple, not list


def test_contains_operator():
    result = parse_expr("person", "'Jan' in given_name")
    assert result == [{"column": "given_name", "op": "contains", "value": "Jan"}]


def test_contains_operator_on_json_path():
    result = parse_expr("person", "'accident' in death.description")
    assert result == [
        {
            "column": {"json_path": ["death", "description"]},
            "op": "contains",
            "value": "accident",
        }
    ]


def test_contains_operator_rejects_non_string_literal_lhs():
    with pytest.raises(QueryLangError):
        parse_expr("person", "5 in given_name")


def test_contains_field_vs_field():
    # "other_field in field" -- field-vs-field substring test. given_name is
    # the needle (left); surname the haystack (right), same reversed order
    # as the literal-substring form.
    result = parse_expr("person", "given_name in surname")
    assert result == [
        {"column": "surname", "op": "contains", "value_column": "given_name"}
    ]


def test_like_call():
    result = parse_expr("person", "like(primary_name.first_name, 'Jo%')")
    assert result == [
        {
            "column": {"json_path": ["primary_name", "first_name"]},
            "op": "like",
            "value": "Jo%",
        }
    ]


def test_like_call_wrong_arity_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("person", "like(gender)")


def test_like_call_non_string_pattern_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("person", "like(gender, 5)")


def test_like_call_trailing_unescaped_backslash_rejected():
    with pytest.raises(QueryError, match="unescaped"):
        compile_expr("person", r"like(primary_name.first_name, 'Jo\\')")


def test_like_call_escaped_wildcard_kept_as_written():
    result = parse_expr("person", r"like(primary_name.first_name, '100\\%')")
    assert result[0]["value"] == "100\\%"


def test_regex_call():
    result = parse_expr("person", "regex(primary_name.first_name, '^Jo')")
    assert result == [
        {
            "column": {"json_path": ["primary_name", "first_name"]},
            "op": "regex",
            "value": "^Jo",
        }
    ]


def test_regex_call_wrong_arity_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("person", "regex(gender)")


def test_regex_call_non_string_pattern_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("person", "regex(gender, 5)")


def test_valid_leaf_ops_includes_regex():
    # VALID_LEAF_OPS is also what object_query.py's raw `where` JSON schema
    # validates against (see its own docstring) -- this just locks in that
    # "regex" was actually added there, not just wired into the "almost
    # Python" surface syntax above.
    assert "regex" in VALID_LEAF_OPS


# --- literals --------------------------------------------------------------------


def test_string_int_float_bool_literals():
    assert parse_expr("person", "gender == True") == [
        {"column": "gender", "op": "eq", "value": True}
    ]
    assert parse_expr("person", "gender == 1.5") == [
        {"column": "gender", "op": "eq", "value": 1.5}
    ]
    assert parse_expr("person", "gender == None") == [
        {"column": "gender", "op": "eq", "value": None}
    ]


def test_negative_number_literal():
    result = parse_expr("family", "some_field == -5")
    assert result[0]["value"] == -5


def test_unary_minus_on_non_numeric_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("person", "gender == -'x'")


# --- conjunction (and) -----------------------------------------------------------


def test_and_conjunction_produces_multiple_conditions():
    result = parse_expr("person", "gender == 1 and primary_name.first_name == 'John'")
    assert result == [
        {"column": "gender", "op": "eq", "value": 1},
        {
            "column": {"json_path": ["primary_name", "first_name"]},
            "op": "eq",
            "value": "John",
        },
    ]


def test_and_conjunction_of_three():
    result = parse_expr("person", "gender == 1 and gender != 2 and gender < 3")
    assert len(result) == 3


# --- disjunction (or) --------------------------------------------------------


def test_or_produces_or_node():
    result = parse_expr("person", "gender == 1 or gender == 2")
    assert result == [
        {
            "or": [
                {"column": "gender", "op": "eq", "value": 1},
                {"column": "gender", "op": "eq", "value": 2},
            ]
        }
    ]


def test_or_of_three():
    # A single `BoolOp` node holds all three values, not nested pairs --
    # mirrors how `and` already collapses `a and b and c` into one node.
    result = parse_expr("person", "gender == 1 or gender == 2 or gender == 3")
    assert result == [
        {
            "or": [
                {"column": "gender", "op": "eq", "value": 1},
                {"column": "gender", "op": "eq", "value": 2},
                {"column": "gender", "op": "eq", "value": 3},
            ]
        }
    ]


def test_and_binds_tighter_than_or():
    # Python's own precedence, resolved by ast.parse before this module ever
    # sees the tree: "a and b or c" is "(a and b) or c", not "a and (b or c)".
    result = parse_expr(
        "person", "gender == 1 and surname == 'Smith' or given_name == 'John'"
    )
    assert result == [
        {
            "or": [
                {
                    "and": [
                        {"column": "gender", "op": "eq", "value": 1},
                        {"column": "surname", "op": "eq", "value": "Smith"},
                    ]
                },
                {"column": "given_name", "op": "eq", "value": "John"},
            ]
        }
    ]


def test_parenthesized_or_inside_and_stays_flat_and_list():
    # "(a or b) and c" -- the top-level "and" is still unwrapped into a flat
    # list (implicitly AND'd, exactly like before "or" support existed),
    # with the "or" node as one of its elements rather than changing the
    # top-level shape.
    result = parse_expr(
        "person", "(gender == 1 or gender == 2) and surname == 'Smith'"
    )
    assert result == [
        {
            "or": [
                {"column": "gender", "op": "eq", "value": 1},
                {"column": "gender", "op": "eq", "value": 2},
            ]
        },
        {"column": "surname", "op": "eq", "value": "Smith"},
    ]


def test_or_wraps_like_and_contains():
    # "or" composes with the other leaf shapes (like(...), the substring
    # form of "in"), not just plain comparisons.
    result = parse_expr("person", "like(given_name, 'J%') or 'an' in given_name")
    assert result == [
        {
            "or": [
                {"column": "given_name", "op": "like", "value": "J%"},
                {"column": "given_name", "op": "contains", "value": "an"},
            ]
        }
    ]


# --- negation (not) -----------------------------------------------------------


def test_not_produces_not_node():
    result = parse_expr("person", "not (gender == 1)")
    assert result == [{"not": {"column": "gender", "op": "eq", "value": 1}}]


def test_not_binds_without_parens_same_as_with():
    # "not" is a unary operator applying to the single comparison right
    # after it, same as real Python -- the parens above are optional.
    assert parse_expr("person", "not gender == 1") == parse_expr(
        "person", "not (gender == 1)"
    )


def test_not_binds_tighter_than_and():
    # "not a and b" is "(not a) and b", not "not (a and b)" -- "not" binds
    # tighter than "and", same as real Python.
    result = parse_expr("person", "not gender == 1 and surname == 'Smith'")
    assert result == [
        {"not": {"column": "gender", "op": "eq", "value": 1}},
        {"column": "surname", "op": "eq", "value": "Smith"},
    ]


def test_not_wraps_parenthesized_and():
    result = parse_expr("person", "not (gender == 1 and surname == 'Smith')")
    assert result == [
        {
            "not": {
                "and": [
                    {"column": "gender", "op": "eq", "value": 1},
                    {"column": "surname", "op": "eq", "value": "Smith"},
                ]
            }
        }
    ]


def test_not_composes_with_or():
    result = parse_expr("person", "not gender == 1 or surname == 'Smith'")
    assert result == [
        {
            "or": [
                {"not": {"column": "gender", "op": "eq", "value": 1}},
                {"column": "surname", "op": "eq", "value": "Smith"},
            ]
        }
    ]


def test_double_negation():
    result = parse_expr("person", "not not gender == 1")
    assert result == [{"not": {"not": {"column": "gender", "op": "eq", "value": 1}}}]


def test_not_wraps_like_and_contains():
    result = parse_expr("person", "not like(given_name, 'J%')")
    assert result == [{"not": {"column": "given_name", "op": "like", "value": "J%"}}]


# --- is / is not / not in: pure sugar over already-Done eq/ne/in/not -----------


def test_is_same_as_eq():
    assert parse_expr("person", "gender is None") == parse_expr("person", "gender == None")
    assert parse_expr("person", "gender is Person.MALE") == parse_expr(
        "person", "gender == Person.MALE"
    )


def test_is_not_same_as_ne():
    assert parse_expr("person", "gender is not None") == parse_expr(
        "person", "gender != None"
    )


def test_not_in_wraps_in_with_not():
    result = parse_expr("person", "gender not in [1, 2]")
    assert result == [{"not": {"column": "gender", "op": "in", "value": [1, 2]}}]
    assert result == parse_expr("person", "not (gender in [1, 2])")


def test_not_in_wraps_contains_with_not():
    result = parse_expr("person", "'Jan' not in given_name")
    assert result == [{"not": {"column": "given_name", "op": "contains", "value": "Jan"}}]
    assert result == parse_expr("person", "not ('Jan' in given_name)")


def test_not_in_still_rejects_non_list_non_path_rhs():
    with pytest.raises(QueryLangError):
        parse_expr("person", "gender not in (1, 2)")  # tuple, not list


def test_is_composes_with_not_and_and():
    result = parse_expr("person", "not (gender is None) and surname == 'Smith'")
    assert result == [
        {"not": {"column": "gender", "op": "eq", "value": None}},
        {"column": "surname", "op": "eq", "value": "Smith"},
    ]


# --- operand ordering: a literal/value may sit on either side ------------------


def test_value_on_left_flips_operator():
    assert parse_expr("person", "5 < gender") == [{"column": "gender", "op": "gt", "value": 5}]
    assert parse_expr("person", "5 <= gender") == [
        {"column": "gender", "op": "gte", "value": 5}
    ]
    assert parse_expr("person", "5 > gender") == [{"column": "gender", "op": "lt", "value": 5}]
    assert parse_expr("person", "5 >= gender") == [
        {"column": "gender", "op": "lte", "value": 5}
    ]


def test_value_on_left_eq_ne_stay_symmetric():
    assert parse_expr("person", "5 == gender") == parse_expr("person", "gender == 5")
    assert parse_expr("person", "5 != gender") == parse_expr("person", "gender != 5")


def test_value_on_left_with_date_call():
    result = parse_expr("person", "Date('Jan 1, 1968') < mother.birth.sortval")
    assert result == [
        {
            "column": {"json_path": ["mother", "birth", "sortval"]},
            "op": "gt",
            "value": 2439857,
        }
    ]
    assert result == parse_expr("person", "mother.birth.sortval > Date('Jan 1, 1968')")


def test_value_on_left_with_reversed_constant():
    assert parse_expr("person", "Person.MALE == gender") == parse_expr(
        "person", "gender == Person.MALE"
    )


def test_value_vs_value_rejected():
    # Neither side references a field at all -- nothing to filter on.
    with pytest.raises(QueryLangError):
        parse_expr("person", "5 < 3")


# --- explicitly rejected: things with no wire-format equivalent yet -------------


def test_chained_comparison_desugars_to_and():
    result = parse_expr("person", "1 < gender < 3")
    assert result == parse_expr("person", "gender > 1 and gender < 3")
    assert result == [
        {"column": "gender", "op": "gt", "value": 1},
        {"column": "gender", "op": "lt", "value": 3},
    ]


def test_chained_comparison_combines_with_operand_ordering():
    # The originally-motivating example for splitting operand ordering (B)
    # out from chaining (A) in the first place: a value on the left of the
    # first leg needs both fixes together.
    result = parse_expr(
        "family", "Date('Jan 1, 1968') < mother.birth.sortval < Date('Jan 30, 1968')"
    )
    assert result == [
        {"column": {"json_path": ["mother", "birth", "sortval"]}, "op": "gt", "value": 2439857},
        {"column": {"json_path": ["mother", "birth", "sortval"]}, "op": "lt", "value": 2439886},
    ]


def test_chained_comparison_allows_mixed_operators():
    # Python's own chaining allows mixed operators (`1 < gender != 3`) --
    # each leg is an ordinary two-term Compare, so this falls out for free
    # rather than needing a same-operator restriction.
    result = parse_expr("person", "1 < gender != 3")
    assert result == [
        {"column": "gender", "op": "gt", "value": 1},
        {"column": "gender", "op": "ne", "value": 3},
    ]


def test_not_wraps_chained_comparison():
    result = parse_expr("person", "not (1 < gender < 3)")
    assert result == [
        {
            "not": {
                "and": [
                    {"column": "gender", "op": "gt", "value": 1},
                    {"column": "gender", "op": "lt", "value": 3},
                ]
            }
        }
    ]


def test_bare_name_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("person", "gender")


def test_syntax_error_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("person", "gender == 1 +")


# --- safety: arbitrary code must never be reachable ------------------------------


@pytest.mark.parametrize(
    "expr",
    [
        "__import__('os').system('ls')",
        "foo(gender, 1)",  # arbitrary function call, not the whitelisted `like`
        "lambda x: x",
        "[x for x in range(10)]",
        "{x: x for x in range(10)}",
        "(yield 1)",
        "gender if True else 1",
        "f'{gender}'",
    ],
)
def test_unsupported_node_shapes_rejected(expr):
    with pytest.raises(QueryLangError):
        parse_expr("person", expr)


def test_subscript_with_non_constant_index_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("person", "primary_name.surname_list[i].surname == 'Smith'")


def test_subscript_with_bool_index_rejected():
    # bool is an int subclass -- explicitly excluded, matching JsonPath's own
    # segment validation in query.py.
    with pytest.raises(QueryLangError):
        parse_expr("person", "primary_name.surname_list[True].surname == 'Smith'")


# --- ClassName.CONST value constants --------------------------------------------


def test_person_gender_constants():
    from gramps.gen.lib import Person

    assert parse_expr("person", "gender == Person.MALE") == [
        {"column": "gender", "op": "eq", "value": Person.MALE}
    ]
    assert parse_expr("person", "gender == Person.FEMALE") == [
        {"column": "gender", "op": "eq", "value": Person.FEMALE}
    ]
    assert parse_expr("person", "gender == Person.UNKNOWN") == [
        {"column": "gender", "op": "eq", "value": Person.UNKNOWN}
    ]
    assert parse_expr("person", "gender == Person.OTHER") == [
        {"column": "gender", "op": "eq", "value": Person.OTHER}
    ]


def test_citation_confidence_constants():
    from gramps.gen.lib import Citation

    result = parse_expr("citation", "confidence >= Citation.CONF_HIGH")
    assert result == [{"column": "confidence", "op": "gte", "value": Citation.CONF_HIGH}]


def test_note_format_constants():
    from gramps.gen.lib import Note

    result = parse_expr("note", "format == Note.FLOWED")
    assert result == [{"column": "format", "op": "eq", "value": Note.FLOWED}]


def test_date_modifier_and_quality_constants():
    # `Date` isn't a flat-column field on anything -- `birth.date.modifier`
    # is a `json_path`, so this also proves constants work against
    # `json_path` fields, not just real SQL columns.
    from gramps.gen.lib import Date

    result = parse_expr("person", "birth.date.modifier == Date.MOD_ABOUT")
    assert result == [
        {
            "column": {"json_path": ["birth", "date", "modifier"]},
            "op": "eq",
            "value": Date.MOD_ABOUT,
        }
    ]
    result = parse_expr("person", "birth.date.quality == Date.QUAL_ESTIMATED")
    assert result == [
        {
            "column": {"json_path": ["birth", "date", "quality"]},
            "op": "eq",
            "value": Date.QUAL_ESTIMATED,
        }
    ]


def test_grampstype_constants():
    # One example each for a few of the `GrampsType` subclasses -- these
    # attach to fields that are always nested `json_data` (Event.type,
    # Family's rel_type, a name's type), never a flat column, e.g.
    # `Event.type` is stored as `{"_class": "EventType", "value": 12,
    # "string": ""}`, so the comparison is against `type.value`.
    from gramps.gen.lib import EventType, FamilyRelType, NameType

    assert parse_expr("event", "type.value == EventType.BIRTH") == [
        {"column": {"json_path": ["type", "value"]}, "op": "eq", "value": EventType.BIRTH}
    ]
    assert parse_expr("family", "type.value == FamilyRelType.MARRIED") == [
        {
            "column": {"json_path": ["type", "value"]},
            "op": "eq",
            "value": FamilyRelType.MARRIED,
        }
    ]
    assert parse_expr("person", "primary_name.type.value == NameType.BIRTH") == [
        {
            "column": {"json_path": ["primary_name", "type", "value"]},
            "op": "eq",
            "value": NameType.BIRTH,
        }
    ]


def test_constant_inside_in_list():
    from gramps.gen.lib import Person

    result = parse_expr("person", "gender in [Person.MALE, Person.OTHER]")
    assert result == [
        {"column": "gender", "op": "in", "value": [Person.MALE, Person.OTHER]}
    ]


def test_unknown_constant_namespace_treated_as_path():
    # `Foo.BAR`'s base name isn't a registered constant class, and no
    # field starts with a capital letter, so it can only be a misspelled
    # named value: said so here, rather than as an unknown field later.
    with pytest.raises(QueryLangError, match=r"unknown name 'Foo' -- fields start with a small letter"):
        parse_expr("person", "gender == Foo.BAR")
    with pytest.raises(QueryLangError, match=r"unknown name 'Persn' \(did you mean 'Person'\?\) -- fields start"):
        parse_expr("person", "gender == Persn.MALE")


def test_unknown_constant_namespace_still_rejected_inside_in_list():
    # `in [...]` elements always go through `_translate_value` directly
    # (`_translate_list` never consults `_is_path_node` -- a list literal
    # has no path-shaped elements to disambiguate), so strict constant
    # validation still applies there.
    with pytest.raises(QueryLangError):
        parse_expr("person", "gender in [Foo.BAR]")


def test_unknown_constant_name_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("person", "gender == Person.NOT_A_REAL_CONSTANT")


def test_two_level_attribute_chain_treated_as_path():
    # `_is_path_node` only special-cases a single-level Attribute(Name, attr)
    # as a possible constant; a deeper chain like `a.Person.MALE` is
    # structurally identical to any other multi-segment path (e.g.
    # `birth.place.title`), so it's treated the same permissive way --
    # not an error at this layer.
    result = parse_expr("person", "gender == a.Person.MALE")
    assert result == [
        {
            "column": "gender",
            "op": "eq",
            "value_column": {"json_path": ["a", "Person", "MALE"]},
        }
    ]


def test_two_level_attribute_chain_still_rejected_inside_in_list():
    with pytest.raises(QueryLangError):
        parse_expr("person", "gender in [a.Person.MALE]")


# --- Date(...) call ---------------------------------------------------------------


def test_date_call_resolves_to_sortval():
    result = parse_expr("event", "date.sortval == Date('Jan 1, 1968')")
    assert result == [
        {"column": {"json_path": ["date", "sortval"]}, "op": "eq", "value": 2439857}
    ]


def test_date_call_supports_ordering_comparisons():
    gte = parse_expr("event", "date.sortval >= Date('Jan 1, 1968')")
    assert gte[0]["op"] == "gte"
    assert gte[0]["value"] == 2439857

    lt = parse_expr("event", "date.sortval < Date('Jan 1, 1968')")
    assert lt[0]["op"] == "lt"
    assert lt[0]["value"] == 2439857


def test_date_call_range_via_and():
    result = parse_expr(
        "event",
        "date.sortval >= Date('Jan 1, 1968') and date.sortval <= Date('Dec 31, 1968')",
    )
    assert len(result) == 2
    assert result[0]["value"] < result[1]["value"]


def test_date_call_in_list():
    result = parse_expr("event", "date.sortval in [Date('Jan 1, 1968')]")
    assert result == [
        {"column": {"json_path": ["date", "sortval"]}, "op": "in", "value": [2439857]}
    ]


def test_date_call_unparseable_string_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("event", "date.sortval >= Date('not a real date')")


def test_date_call_wrong_arity_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("event", "date.sortval >= Date()")
    with pytest.raises(QueryLangError):
        parse_expr("event", "date.sortval >= Date('a', 'b')")


def test_date_call_non_string_argument_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("event", "date.sortval >= Date(5)")


def test_date_call_rejected_as_like_pattern():
    # like(...)'s second argument must stay a plain string -- Date()
    # resolves to an int, which the existing string check already rejects.
    with pytest.raises(QueryLangError):
        parse_expr("event", "like(description, Date('Jan 1, 1968'))")


# --- Relationship-crossing paths in where_expr (birth/death/father/mother/place) --
#
# query_lang.py has no relationship-specific knowledge of its own -- a
# multi-segment path always becomes {"json_path": [...]}, the same as any
# other multi-segment path; query.py's resolve_column_path (exercised via
# object_query.py's _parse_column_ref/_build_where, not here) is what
# actually recognizes "birth"/"father"/etc. as relationships. These tests
# only check what this module itself produces: the raw wire JSON.


def test_birth_date_sortval_reference():
    result = parse_expr("person", "birth.date.sortval >= Date('Jan 1, 1968')")
    assert result == [
        {"column": {"json_path": ["birth", "date", "sortval"]}, "op": "gte", "value": 2439857}
    ]


def test_death_date_sortval_reference():
    result = parse_expr("person", "death.date.sortval < Date('Jan 1, 2000')")
    assert result == [
        {"column": {"json_path": ["death", "date", "sortval"]}, "op": "lt", "value": 2451545}
    ]


def test_birth_date_sortval_range_via_and():
    result = parse_expr(
        "person",
        "birth.date.sortval >= Date('Jan 1, 1968') and birth.date.sortval < Date('Jan 1, 1969')",
    )
    assert len(result) == 2
    assert result[0]["column"] == result[1]["column"] == {
        "json_path": ["birth", "date", "sortval"]
    }
    assert result[0]["value"] < result[1]["value"]


def test_birth_date_sortval_in_list():
    result = parse_expr("person", "birth.date.sortval in [Date('Jan 1, 1968')]")
    assert result == [
        {"column": {"json_path": ["birth", "date", "sortval"]}, "op": "in", "value": [2439857]}
    ]


def test_father_surname_reference():
    result = parse_expr("family", "father.surname == 'Smith'")
    assert result == [
        {"column": {"json_path": ["father", "surname"]}, "op": "eq", "value": "Smith"}
    ]


def test_mother_surname_reference():
    result = parse_expr("family", "mother.surname == 'Jones'")
    assert result == [
        {"column": {"json_path": ["mother", "surname"]}, "op": "eq", "value": "Jones"}
    ]


def test_two_hop_chain_reference():
    result = parse_expr("person", "birth.place.title == 'Chicago'")
    assert result == [
        {
            "column": {"json_path": ["birth", "place", "title"]},
            "op": "eq",
            "value": "Chicago",
        }
    ]


def test_place_enclosed_by_self_reference():
    # Place -> Place, the first self-referencing one-to-one relationship --
    # query_lang.py itself has no relationship-specific knowledge either
    # way, so this is identical in shape to father/mother/birth/death.
    result = parse_expr("place", "enclosed_by.title == 'Cook County'")
    assert result == [
        {"column": {"json_path": ["enclosed_by", "title"]}, "op": "eq", "value": "Cook County"}
    ]


def test_place_enclosed_by_chained_self_reference():
    result = parse_expr("place", "enclosed_by.enclosed_by.title == 'Illinois'")
    assert result == [
        {
            "column": {"json_path": ["enclosed_by", "enclosed_by", "title"]},
            "op": "eq",
            "value": "Illinois",
        }
    ]


def test_bare_relationship_name_parses_here_rejected_downstream():
    # query_lang.py itself doesn't know "birth" is special -- a bare
    # relationship name with nothing after it just becomes a single-segment
    # json_path here (there's nothing to compare it to at this layer's
    # level); object_query.py's resolve_column_path is what rejects it, one
    # layer down (see test_object_query_parsing.py).
    result = parse_expr("person", "birth == 5")
    assert result == [{"column": {"json_path": ["birth"]}, "op": "eq", "value": 5}]


# --- Field-vs-field comparisons (value_column) -------------------------------------


def test_field_vs_field_produces_value_column():
    result = parse_expr(
        "family", "mother.death.date.sortval < father.death.date.sortval"
    )
    assert result == [
        {
            "column": {"json_path": ["mother", "death", "date", "sortval"]},
            "op": "lt",
            "value_column": {"json_path": ["father", "death", "date", "sortval"]},
        }
    ]


def test_field_vs_field_all_comparable_operators():
    for op_src, op_json in [
        ("==", "eq"),
        ("!=", "ne"),
        ("<", "lt"),
        ("<=", "lte"),
        (">", "gt"),
        (">=", "gte"),
    ]:
        result = parse_expr("family", f"father.surname {op_src} mother.surname")
        assert result == [
            {
                "column": {"json_path": ["father", "surname"]},
                "op": op_json,
                "value_column": {"json_path": ["mother", "surname"]},
            }
        ]


def test_field_vs_field_flat_column_both_sides():
    # Single-segment paths that happen to match a real flat column name
    # (not a relationship name) stay plain strings on both sides, same as
    # the single-path case.
    result = parse_expr("family", "father_handle == mother_handle")
    assert result == [
        {"column": "father_handle", "op": "eq", "value_column": "mother_handle"}
    ]


def test_field_vs_field_subscript_rhs():
    # A `Subscript` RHS (e.g. an indexed path) is also path-shaped, not a
    # literal -- `_is_path_node` must recognize it too.
    result = parse_expr(
        "person", "primary_name.surname_list[0].surname == primary_name.surname_list[1].surname"
    )
    assert result == [
        {
            "column": {"json_path": ["primary_name", "surname_list", 0, "surname"]},
            "op": "eq",
            "value_column": {"json_path": ["primary_name", "surname_list", 1, "surname"]},
        }
    ]


def test_contains_field_vs_field_through_relationships():
    # Same field-vs-field substring test, crossing a relationship on each
    # side -- resolve_column_path handles "father"/"mother" the same way it
    # would for any other comparison.
    result = parse_expr("family", "father.surname in mother.surname")
    assert result == [
        {
            "column": {"json_path": ["mother", "surname"]},
            "op": "contains",
            "value_column": {"json_path": ["father", "surname"]},
        }
    ]


def test_field_vs_field_rhs_class_constant_still_treated_as_value():
    # The one genuinely ambiguous shape: `Person.MALE` is a single-level
    # Attribute(Name, attr) just like `father.surname` -- must resolve as a
    # constant (plain `value`), not misfire as `value_column`.
    result = parse_expr("person", "gender == Person.MALE")
    assert result == [{"column": "gender", "op": "eq", "value": 1}]


def test_field_vs_field_lhs_and_rhs_paths_combined_with_and():
    result = parse_expr(
        "family",
        "father.surname == mother.surname and father.gender == 1",
    )
    assert len(result) == 2
    assert result[0] == {
        "column": {"json_path": ["father", "surname"]},
        "op": "eq",
        "value_column": {"json_path": ["mother", "surname"]},
    }
    assert result[1] == {
        "column": {"json_path": ["father", "gender"]},
        "op": "eq",
        "value": 1,
    }


# --- exists(...) (one-to-many membership) -------------------------------------


def test_exists_produces_exists_node_with_condition():
    result = parse_expr("family", "exists(children, given_name == 'Steve')")
    assert result == [
        {
            "exists": {
                "relationship": "children",
                "where": [{"column": "given_name", "op": "eq", "value": "Steve"}],
            }
        }
    ]


def test_exists_without_condition_omits_where_key():
    result = parse_expr("family", "exists(children)")
    assert result == [{"exists": {"relationship": "children"}}]


def test_exists_condition_can_chain_relationships():
    # The condition is parsed against the *target* type (Person), so it can
    # cross Person's own relationships (birth -> Event -> Place), the same
    # as any ordinary where_expr against Person directly.
    result = parse_expr("family", "exists(children, birth.place.title == 'Chicago')")
    assert result == [
        {
            "exists": {
                "relationship": "children",
                "where": [
                    {
                        "column": {"json_path": ["birth", "place", "title"]},
                        "op": "eq",
                        "value": "Chicago",
                    }
                ],
            }
        }
    ]


def test_exists_condition_can_use_and_or_not():
    result = parse_expr(
        "family", "exists(children, given_name == 'Steve' and gender == 1)"
    )
    assert result == [
        {
            "exists": {
                "relationship": "children",
                "where": [
                    {"column": "given_name", "op": "eq", "value": "Steve"},
                    {"column": "gender", "op": "eq", "value": 1},
                ],
            }
        }
    ]


def test_not_exists():
    result = parse_expr("person", "not exists(notes)")
    assert result == [{"not": {"exists": {"relationship": "notes"}}}]


def test_exists_composes_with_and():
    result = parse_expr(
        "family", "exists(children, given_name == 'Steve') and father.surname == 'Smith'"
    )
    assert result == [
        {
            "exists": {
                "relationship": "children",
                "where": [{"column": "given_name", "op": "eq", "value": "Steve"}],
            }
        },
        {"column": {"json_path": ["father", "surname"]}, "op": "eq", "value": "Smith"},
    ]


def test_exists_unknown_relationship_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("person", "exists(bogus, gender == 1)")


def test_exists_relationship_not_registered_on_this_type_rejected():
    # "children" is only registered on Family, not Person.
    with pytest.raises(QueryLangError):
        parse_expr("person", "exists(children, gender == 1)")


def test_exists_wrong_arity_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("family", "exists()")
    with pytest.raises(QueryLangError):
        parse_expr("family", "exists(children, a == 1, b == 2)")


def test_exists_first_argument_must_be_bare_name():
    with pytest.raises(QueryLangError):
        parse_expr("family", "exists('children', given_name == 'Steve')")


def test_exists_wrapped_in_or():
    result = parse_expr(
        "family", "exists(children, given_name == 'Steve') or father.surname == 'Smith'"
    )
    assert result == [
        {
            "or": [
                {
                    "exists": {
                        "relationship": "children",
                        "where": [{"column": "given_name", "op": "eq", "value": "Steve"}],
                    }
                },
                {"column": {"json_path": ["father", "surname"]}, "op": "eq", "value": "Smith"},
            ]
        }
    ]


# --- count(...) (Collection cardinality) ---------------------------------------


def test_count_produces_count_of_column_with_no_condition():
    result = parse_expr("family", "count(children) > 2")
    assert result == [
        {"column": {"count_of": {"relationship": "children"}}, "op": "gt", "value": 2}
    ]


def test_count_with_condition():
    result = parse_expr("family", "count(children, gender == 1) >= 1")
    assert result == [
        {
            "column": {
                "count_of": {
                    "relationship": "children",
                    "where": [{"column": "gender", "op": "eq", "value": 1}],
                }
            },
            "op": "gte",
            "value": 1,
        }
    ]


def test_count_condition_can_chain_relationships():
    result = parse_expr("family", "count(children, birth.place.title == 'Chicago') > 0")
    assert result == [
        {
            "column": {
                "count_of": {
                    "relationship": "children",
                    "where": [
                        {
                            "column": {"json_path": ["birth", "place", "title"]},
                            "op": "eq",
                            "value": "Chicago",
                        }
                    ],
                }
            },
            "op": "gt",
            "value": 0,
        }
    ]


def test_count_supports_in_operator():
    result = parse_expr("family", "count(children) in [1, 2, 3]")
    assert result == [
        {"column": {"count_of": {"relationship": "children"}}, "op": "in", "value": [1, 2, 3]}
    ]


def test_count_composes_with_and():
    result = parse_expr(
        "family", "count(children) > 1 and father.surname == 'Smith'"
    )
    assert result == [
        {"column": {"count_of": {"relationship": "children"}}, "op": "gt", "value": 1},
        {"column": {"json_path": ["father", "surname"]}, "op": "eq", "value": "Smith"},
    ]


def test_count_unknown_relationship_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("family", "count(bogus) > 1")


def test_count_relationship_not_registered_on_this_type_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("person", "count(children) > 1")


def test_count_wrong_arity_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("family", "count() > 1")
    with pytest.raises(QueryLangError):
        parse_expr("family", "count(children, a == 1, b == 2) > 1")


def test_count_first_argument_must_be_bare_name():
    with pytest.raises(QueryLangError):
        parse_expr("family", "count('children') > 1")


def test_count_bare_call_rejected():
    # count(children) alone, with no comparison, isn't a leaf -- same as a
    # bare path (gender, with no "== ...") being rejected.
    with pytest.raises(QueryLangError):
        parse_expr("family", "count(children)")


# --- len(...) (array-length comparisons) ---------------------------------------


def test_len_produces_length_of_column():
    result = parse_expr("person", "len(primary_name.surname_list) > 1")
    assert result == [
        {
            "column": {"length_of": {"json_path": ["primary_name", "surname_list"]}},
            "op": "gt",
            "value": 1,
        }
    ]


def test_len_plain_field_that_matches_a_flat_column():
    # `_translate_column`'s own plain-string shortcut applies inside
    # len(...) too, same as everywhere else a path is translated.
    result = parse_expr("person", "len(gender) > 0")
    assert result == [{"column": {"length_of": "gender"}, "op": "gt", "value": 0}]


def test_len_condition_can_chain_relationships():
    result = parse_expr("family", "len(father.attribute_list) > 0")
    assert result == [
        {
            "column": {"length_of": {"json_path": ["father", "attribute_list"]}},
            "op": "gt",
            "value": 0,
        }
    ]


def test_len_supports_in_operator():
    result = parse_expr("person", "len(attribute_list) in [0, 1]")
    assert result == [
        {"column": {"length_of": {"json_path": ["attribute_list"]}}, "op": "in", "value": [0, 1]}
    ]


def test_len_composes_with_and():
    result = parse_expr(
        "person", "len(attribute_list) > 0 and given_name == 'Steve'"
    )
    assert result == [
        {"column": {"length_of": {"json_path": ["attribute_list"]}}, "op": "gt", "value": 0},
        {"column": "given_name", "op": "eq", "value": "Steve"},
    ]


def test_len_wrong_arity_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("person", "len() > 1")
    with pytest.raises(QueryLangError):
        parse_expr("person", "len(attribute_list, tag_list) > 1")


def test_len_argument_must_be_a_path():
    with pytest.raises(QueryLangError):
        parse_expr("person", "len('attribute_list') > 1")


def test_len_bare_call_rejected():
    # len(attribute_list) alone, with no comparison, isn't a leaf -- same as
    # a bare path (gender, with no "== ...") being rejected.
    with pytest.raises(QueryLangError):
        parse_expr("person", "len(attribute_list)")


def test_len_on_non_array_field_rejected_at_compile_time():
    # "gender" is a real field, so it parses fine -- but it isn't a JSON
    # array, so resolving it as a len(...) path fails once translation
    # reaches query.py, same two-stage story as test_len_call_not_wrapping_
    # listcomp_is_the_array_length_form above.
    with pytest.raises(QueryError):
        compile_expr("person", "len(gender) > 0")


def test_compile_expr_len_array_length_shape():
    _, where = compile_expr("person", "len(primary_name.surname_list) > 1")
    assert isinstance(where, Gt)
    assert where.column == Length(JsonPath(("primary_name", "surname_list")))
    assert where.value == 1


# --- comprehension sugar for exists(...)/count(...) --------------------------


def test_any_comprehension_matches_exists_with_condition():
    sugar = parse_expr("family", "any(c.given_name == 'Steve' for c in children)")
    plain = parse_expr("family", "exists(children, given_name == 'Steve')")
    assert sugar == plain


def test_any_comprehension_bare_target_matches_exists_without_condition():
    sugar = parse_expr("family", "any(c for c in children)")
    plain = parse_expr("family", "exists(children)")
    assert sugar == plain


def test_any_comprehension_if_clause_alone_is_the_condition():
    # elt is just the bound name (no predicate of its own) -- the condition
    # comes entirely from the generator's own "if" clause.
    sugar = parse_expr("family", "any(c for c in children if c.given_name == 'Steve')")
    plain = parse_expr("family", "exists(children, given_name == 'Steve')")
    assert sugar == plain


def test_any_comprehension_elt_and_if_clause_are_anded_together():
    sugar = parse_expr(
        "family", "any(c.gender == 1 for c in children if c.given_name == 'Steve')"
    )
    plain = parse_expr(
        "family", "exists(children, gender == 1 and given_name == 'Steve')"
    )
    assert sugar == plain


def test_any_comprehension_condition_can_chain_relationships():
    sugar = parse_expr("family", "any(c.birth.place.title == 'Chicago' for c in children)")
    plain = parse_expr("family", "exists(children, birth.place.title == 'Chicago')")
    assert sugar == plain


def test_not_any_comprehension_matches_not_exists():
    sugar = parse_expr("family", "not any(c.given_name == 'Steve' for c in children)")
    plain = parse_expr("family", "not exists(children, given_name == 'Steve')")
    assert sugar == plain


def test_any_comprehension_composes_with_and():
    sugar = parse_expr(
        "family",
        "any(c.given_name == 'Steve' for c in children) and father.surname == 'Smith'",
    )
    plain = parse_expr(
        "family",
        "exists(children, given_name == 'Steve') and father.surname == 'Smith'",
    )
    assert sugar == plain


def test_len_listcomp_matches_count_with_condition():
    sugar = parse_expr(
        "family", "len([c for c in children if c.given_name == 'Robert']) == 1"
    )
    plain = parse_expr("family", "count(children, given_name == 'Robert') == 1")
    assert sugar == plain


def test_len_listcomp_constant_elt_matches_count():
    sugar = parse_expr("family", "len([1 for c in children]) > 2")
    plain = parse_expr("family", "count(children) > 2")
    assert sugar == plain


def test_len_listcomp_supports_in_operator():
    sugar = parse_expr("family", "len([c for c in children]) in [1, 2, 3]")
    plain = parse_expr("family", "count(children) in [1, 2, 3]")
    assert sugar == plain


def test_nested_any_comprehension_matches_nested_exists():
    # Family -> children (Person) -> events (Event), two collection hops.
    sugar = parse_expr(
        "family",
        "any(any(e.type.value == 12 for e in c.events) for c in children)",
    )
    plain = parse_expr(
        "family", "exists(children, exists(events, type.value == 12))"
    )
    assert sugar == plain


def test_nested_any_comprehension_shadowed_loop_variable_still_resolves():
    # Reusing "c" at both nesting levels still resolves correctly -- the
    # inner comprehension's own "c" is fully consumed before the outer
    # pass ever runs (see _BoundNameStripper's docstring).
    sugar = parse_expr(
        "family", "any(any(c.a == 1 for c in c.events) for c in children)"
    )
    plain = parse_expr(
        "family", "exists(children, exists(events, a == 1))"
    )
    assert sugar == plain


def test_any_comprehension_bare_loop_variable_over_entries_rejected():
    # A loop over entries stored inside the record (not records) has no
    # handle for "n" alone to mean.
    with pytest.raises(QueryError, match=r"^n is a Name stored inside its record, not a record with a handle -- use one of its fields, as n\.<field>"):
        compile_expr_for_spec(PERSON, "any(n == 'x' for n in alternate_names)")


def test_any_comprehension_tuple_target_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("family", "any(c.a == 1 for c, d in children)")


def test_any_comprehension_multiple_for_clauses_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("family", "any(c.a == 1 for c in children for d in c.notes)")


def test_any_comprehension_not_wrapping_generator_is_the_unified_form():
    # any(children) -- children is a bare name, not a generator expression,
    # so this is no longer the exists()-sugar shape (see ROADMAP.md's naming
    # note above _ComprehensionDesugarer) -- it's the unified any()/exists()
    # dispatch instead (see the any()/len() unification section below):
    # "children" resolves as a registered Collection on Family, so this is
    # byte-identical to exists(children).
    assert parse_expr("family", "any(children)") == parse_expr("family", "exists(children)")


def test_len_call_not_wrapping_listcomp_is_the_unified_form():
    # len(children) -- children is a bare name, not a list comprehension, so
    # this is no longer the count()-sugar shape (see ROADMAP.md's naming note
    # above _ComprehensionDesugarer) -- it's the unified any()/len()
    # dispatch instead (see the any()/len() unification section below):
    # "children" resolves as a registered Collection on Family, so this is
    # byte-identical to count(children).
    assert parse_expr("family", "len(children) > 2") == parse_expr("family", "count(children) > 2")


def test_len_listcomp_computed_elt_rejected():
    # elt must be the loop variable, a literal, or a field of the loop
    # variable (`len([c.gramps_id for c in children])` counts the children
    # that have one) -- anything computed is rejected rather than ignored.
    with pytest.raises(QueryLangError):
        parse_expr("family", "len([c.a + 1 for c in children]) > 0")
    with pytest.raises(QueryLangError):
        parse_expr("family", "len([x.a for c in children]) > 0")


def test_bare_comprehension_not_wrapped_in_any_or_len_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("family", "[c.a for c in children] == 1")


def test_compile_expr_any_comprehension_matches_exists():
    # Exists doesn't define __eq__ (see test_compile_expr_not_becomes_not's
    # comment above) -- compare repr() instead, same as comparing fields.
    _, sugar_where = compile_expr(
        "family", "any(c.given_name == 'Steve' for c in children)"
    )
    _, plain_where = compile_expr("family", "exists(children, given_name == 'Steve')")
    assert isinstance(sugar_where, Exists)
    assert repr(sugar_where) == repr(plain_where)


def test_compile_expr_len_listcomp_matches_count():
    _, sugar_where = compile_expr("family", "len([c for c in children]) > 2")
    _, plain_where = compile_expr("family", "count(children) > 2")
    assert sugar_where == plain_where


# --- any()/len() unified with exists()/count() --------------------------------


def test_any_of_collection_matches_exists():
    assert parse_expr("family", "any(children)") == parse_expr("family", "exists(children)")
    assert parse_expr("family", "any(children, gender == 1)") == parse_expr(
        "family", "exists(children, gender == 1)"
    )


def test_len_of_collection_matches_count():
    assert parse_expr("family", "len(children) > 2") == parse_expr("family", "count(children) > 2")
    assert parse_expr("family", "len(children, gender == 1) > 1") == parse_expr(
        "family", "count(children, gender == 1) > 1"
    )


def test_any_of_path_produces_any_wire_shape():
    result = parse_expr("person", "any(alternate_names, first_name == 'Doyle')")
    assert result == [
        {
            "any": {
                "path": ["alternate_names"],
                "where": [{"column": {"json_path": ["first_name"]}, "op": "eq", "value": "Doyle"}],
            }
        }
    ]


def test_any_comprehension_of_path_matches_direct_call():
    # Comprehension sugar's desugar target is any()/len() itself, not the
    # narrower exists()/count() -- it has to reach the plain-array-path form
    # of any() too (alternate_names isn't a registered collection), not
    # just registered collections. Regression test for a bug where the
    # desugarer always emitted exists(...)/count(...), which only ever
    # understood collections, so this comprehension raised "unknown
    # collection 'alternate_names'" instead of compiling.
    assert parse_expr("person", "any(x for x in alternate_names if x.first_name == 'Doyle')") == parse_expr(
        "person", "any(alternate_names, first_name == 'Doyle')"
    )


def test_len_comprehension_of_path_matches_direct_call():
    assert parse_expr(
        "person", "len([x for x in alternate_names if x.first_name == 'Doyle']) > 1"
    ) == parse_expr("person", "len(alternate_names, first_name == 'Doyle') > 1")


def test_any_comprehension_of_relationship_chained_path_matches_direct_call():
    # A relationship hop before the array (father.attribute_list) is one
    # attribute off a bare name -- same shape _comprehension_generator
    # already allows for a nested comprehension's own loop variable.
    assert parse_expr(
        "family", "any(a for a in father.attribute_list if a.value == 'Blacksmith')"
    ) == parse_expr("family", "any(father.attribute_list, value == 'Blacksmith')")


def test_bare_comprehension_of_path_matches_bare_direct_call():
    # No `if` clause and a bare loop-variable `elt` -- "has any element at
    # all" -- has to reach the plain-array-path form too, the same as a
    # condition does (test_any_comprehension_of_path_matches_direct_call
    # above), not just registered collections.
    assert parse_expr("person", "any(x for x in alternate_names)") == parse_expr(
        "person", "any(alternate_names)"
    )
    assert parse_expr("person", "len([x for x in alternate_names]) > 0") == parse_expr(
        "person", "len(alternate_names) > 0"
    )


def test_bare_comprehension_of_list_of_scalars_path_matches_direct_call():
    # note_list is a list of plain handles, not structs -- only the
    # no-condition "has any at all" shape is legal for it either way, but
    # that shape still has to work through the comprehension spelling too.
    assert parse_expr("person", "any(x for x in note_list)") == parse_expr(
        "person", "any(note_list)"
    )
    assert parse_expr("person", "len([x for x in note_list]) > 0") == parse_expr(
        "person", "len(note_list) > 0"
    )


def test_nested_comprehension_over_inner_path_matches_direct_call():
    # The existing nested-comprehension test (any(any(e.type.value == X for
    # e in c.events) for c in children)) nests over a registered collection
    # (events) at the inner level. This nests over a plain array path
    # instead (c.attribute_list, not a collection) -- the exact shape that
    # was broken before this fix, just one level deeper.
    assert parse_expr(
        "family",
        "any(any(a.value == 'Blacksmith' for a in c.attribute_list) for c in children)",
    ) == parse_expr("family", "any(children, any(attribute_list, value == 'Blacksmith'))")


def test_child_refs_comprehension_elt_as_condition_matches_direct_call():
    # The doc/README example uses an `if` clause
    # (any(ref for ref in child_refs if ref.frel...)); this is the other
    # legal comprehension shape -- elt itself as the condition, no `if` --
    # for the same self-linked collection.
    assert parse_expr("person", "any(ref.frel.value == 2 for ref in child_refs)") == parse_expr(
        "person", "any(child_refs, frel.value == 2)"
    )


def test_any_of_path_no_condition_matches_len_greater_than_zero():
    # any(path) alone -- "has any element at all" -- reuses len(path) > 0's
    # own wire shape rather than a fresh EXISTS-over-json_each (cheaper, see
    # ROADMAP.md's own performance note on this).
    assert parse_expr("person", "any(attribute_list)") == parse_expr("person", "len(attribute_list) > 0")


def test_len_of_path_with_condition_produces_length_of_matching_shape():
    result = parse_expr("person", "len(alternate_names, first_name == 'Doyle') > 1")
    assert result == [
        {
            "column": {
                "length_of_matching": {
                    "path": ["alternate_names"],
                    "where": [{"column": {"json_path": ["first_name"]}, "op": "eq", "value": "Doyle"}],
                }
            },
            "op": "gt",
            "value": 1,
        }
    ]


def test_len_of_path_without_condition_unchanged():
    # len(path) -- one argument -- is still exactly the already-shipped
    # array-length form, not routed through resolve_any_path at all (a
    # list-of-scalars field like note_list must keep working here).
    assert parse_expr("person", "len(note_list) > 0") == [
        {"column": {"length_of": {"json_path": ["note_list"]}}, "op": "gt", "value": 0}
    ]


def test_any_len_of_path_with_condition_rejects_list_of_scalars():
    with pytest.raises(QueryLangError, match="note_list holds plain values"):
        parse_expr("person", "any(note_list, value == 'X')")
    with pytest.raises(QueryLangError, match="note_list holds plain values"):
        parse_expr("person", "len(note_list, value == 'X') > 0")


def test_any_len_rejects_collection_reached_via_relationship_hop():
    # `notes` is a real collection on Person, just not reachable through
    # `father.` -- exists()/count() reject any non-bare-name first argument
    # outright ("must be a bare relationship name"); any()/len() have a
    # second, legitimate meaning for a non-bare argument (a relationship-
    # hop path, e.g. father.attribute_list), so they can't reject that
    # blindly -- but they still have to reject *this* specific shape
    # clearly, not silently fall through to a confusing "unknown field"
    # error from treating it as a plain (nonexistent) path instead.
    with pytest.raises(QueryLangError, match="relationship hop"):
        parse_expr("family", "any(father.notes)")
    with pytest.raises(QueryLangError, match="relationship hop"):
        parse_expr("family", "any(father.notes, gramps_id == 'N001')")
    with pytest.raises(QueryLangError, match="relationship hop"):
        parse_expr("family", "len(father.notes) > 0")
    with pytest.raises(QueryLangError, match="relationship hop"):
        parse_expr("family", "len(father.notes, gramps_id == 'N001') > 0")
    # A multi-hop chain is caught the same way.
    with pytest.raises(QueryLangError, match="relationship hop"):
        parse_expr("family", "any(father.death.notes)")


def test_any_len_relationship_hop_path_forms_still_work():
    # The check above must not catch a *real* relationship-hop path (not a
    # collection) -- father.attribute_list is a plain array on Person,
    # reached through father, and has to keep compiling exactly as before.
    assert parse_expr("family", "len(father.attribute_list) > 0") == [
        {"column": {"length_of": {"json_path": ["father", "attribute_list"]}}, "op": "gt", "value": 0}
    ]
    parse_expr("family", "any(father.attribute_list, value == 'Blacksmith')")


def test_any_len_wrong_arity_rejected():
    with pytest.raises(QueryLangError):
        parse_expr("person", "any() ")
    with pytest.raises(QueryLangError):
        parse_expr("person", "any(attribute_list, value == 'X', 1)")
    with pytest.raises(QueryLangError):
        parse_expr("person", "len(attribute_list, value == 'X', 1) > 0")


def test_any_first_argument_must_be_a_path():
    with pytest.raises(QueryLangError):
        parse_expr("person", "any('attribute_list', value == 'X')")


def test_any_condition_can_chain_relationships():
    result = parse_expr("family", "any(father.attribute_list, value == 'X')")
    assert result == [
        {
            "any": {
                "path": ["father", "attribute_list"],
                "where": [{"column": {"json_path": ["value"]}, "op": "eq", "value": "X"}],
            }
        }
    ]


def test_compile_expr_any_of_path_produces_json_array_exists():
    spec, where = compile_expr("person", "any(alternate_names, first_name == 'Doyle')")
    assert isinstance(where, JsonArrayExists)
    assert where.element_spec.cls.__name__ == "Name"


def test_compile_expr_len_of_path_produces_json_array_count():
    spec, where = compile_expr("person", "len(alternate_names, first_name == 'Doyle') > 0")
    assert isinstance(where, Gt)
    assert isinstance(where.column, JsonArrayCount)


def test_compile_expr_any_of_backlinks_matches_exists():
    _, sugar_where = compile_expr("note", "any(backlinks, _class == 'Person')")
    _, plain_where = compile_expr("note", "exists(backlinks, _class == 'Person')")
    assert repr(sugar_where) == repr(plain_where)


def test_any_unknown_path_with_condition_rejected_eagerly():
    # "bogus_field" isn't a registered collection *or* a real schema field
    # on Person. Unlike a bare len(path) (deferred to compile time -- the
    # value isn't resolved until json_column_to_ref runs), any(path,
    # condition)/len(path, condition) validate *eagerly*, at parse time --
    # resolve_any_path has to run immediately to know the element spec the
    # condition itself parses against, exactly the same reason exists(...)/
    # count(...) already resolve their own collection name eagerly.
    with pytest.raises(QueryLangError, match="unknown field"):
        parse_expr("person", "any(bogus_field, value == 'X')")
    with pytest.raises(QueryLangError, match="unknown field"):
        parse_expr("person", "len(bogus_field, value == 'X') > 0")


# --- Self-linked collections (Person.child_refs, the "adopted" gap) -----------


def test_exists_child_refs_condition_resolves_against_child_ref_not_family():
    # frel/mrel are ChildRef's own fields, not Family's -- confirms the
    # condition parses against the self-linked element spec, not
    # collection.target (Family).
    result = parse_expr("person", "exists(child_refs, frel.value == ChildRefType.ADOPTED)")
    assert result == [
        {"exists": {"relationship": "child_refs", "where": [{"column": {"json_path": ["frel", "value"]}, "op": "eq", "value": 2}]}}
    ]


def test_exists_child_refs_rejects_a_family_only_field():
    # gramps_id is real on Family, but not on ChildRef. Parses fine
    # (condition fields are never schema-checked at parse time, only the
    # array-path/collection-name argument is -- same deferred-validation
    # story as any other unresolved plain path, see
    # test_where_expr_rejects_unknown_field); fails once the condition is
    # actually resolved against ChildRef's schema, not Family's.
    with pytest.raises(QueryError, match="unknown field 'gramps_id' on Child"):
        compile_expr("person", "exists(child_refs, gramps_id == 'F001')")


def test_any_of_child_refs_matches_exists():
    assert parse_expr("person", "any(child_refs, frel.value == ChildRefType.ADOPTED)") == parse_expr(
        "person", "exists(child_refs, frel.value == ChildRefType.ADOPTED)"
    )


def test_len_of_child_refs_matches_count():
    assert parse_expr("person", "len(child_refs, frel.value == ChildRefType.ADOPTED) > 0") == parse_expr(
        "person", "count(child_refs, frel.value == ChildRefType.ADOPTED) > 0"
    )


def test_compile_expr_child_refs_produces_exists_with_link_value_base_column():
    spec, where = compile_expr(
        "person", "any(child_refs, frel.value == ChildRefType.ADOPTED or mrel.value == ChildRefType.ADOPTED)"
    )
    assert isinstance(where, Exists)
    assert where.collection.self_link_field == "child_ref_list"
    # Both operands of the Or resolved against the link entry (je.value
    # would be wrong here -- that's any()'s own marker, a different unnest).
    assert where.condition.exprs[0].column.base_column == "link.value"
    assert where.condition.exprs[1].column.base_column == "link.value"


# --- compile_expr / compile_expr_for_spec (expr string -> query.py AST) ------


def test_compile_expr_plain_column():
    spec, where = compile_expr("person", "gender == Person.MALE")
    assert spec is PERSON
    assert where == Eq("gender", 1)


def test_compile_expr_for_spec_matches_compile_expr():
    spec, where = compile_expr("person", "gender == 1")
    assert compile_expr_for_spec(PERSON, "gender == 1") == where


def test_compile_expr_regex_call():
    _, where = compile_expr("person", "regex(surname, '^Sm.*h$')")
    assert where == Regex("surname", "^Sm.*h$")


def test_compile_expr_json_path_not_a_relationship():
    _, where = compile_expr("person", "primary_name.surname_list[0].surname == 'Smith'")
    assert where == Eq(
        JsonPath(("primary_name", "surname_list", 0, "surname")), "Smith"
    )


def test_compile_expr_relationship_path_becomes_related_object():
    _, where = compile_expr("person", "birth.date.sortval >= 2439857")
    assert isinstance(where, Gte)
    assert isinstance(where.column, RelatedObject)
    assert where.column.name == "birth"


def test_compile_expr_field_vs_field_relationship_paths():
    _, where = compile_expr(
        "family", "mother.death.date.sortval < father.death.date.sortval"
    )
    assert isinstance(where, Lt)
    assert isinstance(where.column, RelatedObject) and where.column.name == "mother"
    assert isinstance(where.value, RelatedObject) and where.value.name == "father"


def test_compile_expr_multiple_conditions_become_and():
    _, where = compile_expr("person", "gender == Person.MALE and surname == 'Smith'")
    assert isinstance(where, And)
    assert where.exprs == (Eq("gender", 1), Eq("surname", "Smith"))


def test_compile_expr_or_becomes_or():
    _, where = compile_expr("person", "given_name == 'John' or given_name == 'Jane'")
    assert isinstance(where, Or)
    assert where.exprs == (Eq("given_name", "John"), Eq("given_name", "Jane"))


def test_compile_expr_mixed_and_or_nests_correctly():
    # "(a or b) and c" -- Or nested inside And, matching Python's own
    # grouping, not flattened or reordered.
    _, where = compile_expr(
        "person", "(gender == 1 or gender == 2) and surname == 'Smith'"
    )
    assert isinstance(where, And)
    assert where.exprs[1] == Eq("surname", "Smith")
    assert isinstance(where.exprs[0], Or)
    assert where.exprs[0].exprs == (Eq("gender", 1), Eq("gender", 2))


def test_compile_expr_not_becomes_not():
    # Not (query.py) doesn't define __eq__, so compare its wrapped .expr
    # directly, the same way test_compile_expr_or_becomes_or compares
    # Or's .exprs rather than the combinator object itself.
    _, where = compile_expr("person", "not (surname == 'Smith')")
    assert isinstance(where, Not)
    assert where.expr == Eq("surname", "Smith")


def test_compile_expr_not_wraps_and():
    _, where = compile_expr("person", "not (gender == 1 and surname == 'Smith')")
    assert isinstance(where, Not)
    assert isinstance(where.expr, And)
    assert where.expr.exprs == (Eq("gender", 1), Eq("surname", "Smith"))


def test_compile_expr_exists_becomes_exists_node():
    _, where = compile_expr("family", "exists(children, given_name == 'Steve')")
    assert isinstance(where, Exists)
    assert where.collection.name == "children"
    assert where.condition == Eq("given_name", "Steve")


def test_compile_expr_exists_without_condition():
    _, where = compile_expr("family", "exists(children)")
    assert isinstance(where, Exists)
    assert where.condition is None


def test_compile_expr_not_exists():
    _, where = compile_expr("person", "not exists(notes)")
    assert isinstance(where, Not)
    assert isinstance(where.expr, Exists)
    assert where.expr.condition is None


def test_compile_expr_exists_condition_with_and_becomes_and_node():
    _, where = compile_expr(
        "family", "exists(children, given_name == 'Steve' and gender == 1)"
    )
    assert isinstance(where, Exists)
    assert isinstance(where.condition, And)
    assert where.condition.exprs == (Eq("given_name", "Steve"), Eq("gender", 1))


def test_compile_expr_exists_end_to_end_sqlite_execution():
    import json
    import sqlite3

    from gramps_object_query_language.query import Dialect, Query, compile_query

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

    spec, where = compile_expr("family", "exists(children, given_name == 'Steve')")
    sql, params = compile_query(spec, Query(select=["handle"], where=where), dialect=Dialect.SQLITE)
    rows = conn.execute(sql, params).fetchall()
    assert rows == [("fam-with-steve",)]


def test_compile_expr_count_becomes_collection_count():
    _, where = compile_expr("family", "count(children) > 2")
    assert isinstance(where, Gt)
    assert isinstance(where.column, CollectionCount)
    assert where.column.collection.name == "children"
    assert where.column.condition is None
    assert where.value == 2


def test_compile_expr_count_with_condition():
    _, where = compile_expr("family", "count(children, gender == 1) >= 1")
    assert isinstance(where.column, CollectionCount)
    assert where.column.condition == Eq("gender", 1)


def test_compile_expr_count_end_to_end_sqlite_execution():
    import json
    import sqlite3

    from gramps_object_query_language.query import Dialect, Query, compile_query

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE family (handle TEXT, json_data TEXT)")
    conn.execute("CREATE TABLE person (handle TEXT)")
    conn.execute("INSERT INTO person VALUES ('steve')")
    conn.execute("INSERT INTO person VALUES ('anna')")
    conn.execute("INSERT INTO person VALUES ('bob')")
    conn.execute(
        "INSERT INTO family VALUES ('fam-3kids', ?)",
        (json.dumps({"child_ref_list": [{"ref": "steve"}, {"ref": "anna"}, {"ref": "bob"}]}),),
    )
    conn.execute(
        "INSERT INTO family VALUES ('fam-1kid', ?)",
        (json.dumps({"child_ref_list": [{"ref": "anna"}]}),),
    )

    spec, where = compile_expr("family", "count(children) > 2")
    sql, params = compile_query(spec, Query(select=["handle"], where=where), dialect=Dialect.SQLITE)
    rows = conn.execute(sql, params).fetchall()
    assert rows == [("fam-3kids",)]


def test_compile_expr_end_to_end_sqlite_execution():
    import sqlite3

    from gramps_object_query_language.query import Dialect, Query, compile_query

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE person (handle TEXT, gender INTEGER, surname TEXT)")
    conn.execute("INSERT INTO person VALUES ('p1', 1, 'Smith')")
    conn.execute("INSERT INTO person VALUES ('p2', 2, 'Smith')")

    spec, where = compile_expr("person", "gender == Person.MALE")
    sql, params = compile_query(spec, Query(select=["handle"], where=where), dialect=Dialect.SQLITE)
    rows = conn.execute(sql, params).fetchall()
    assert rows == [("p1",)]


# --- Expanded Collection registry / Citation.source, parser-level smoke tests --
#
# The full inventory of registered collections is tested exhaustively in
# test_query.py (against resolve_collection directly) -- these confirm the
# parser needs no per-collection knowledge of its own to pick up new
# registry entries, the same way it already needed none for children/notes.


def test_exists_with_newly_registered_collection():
    result = parse_expr("person", "exists(citations, confidence >= Citation.CONF_HIGH)")
    assert result == [
        {
            "exists": {
                "relationship": "citations",
                "where": [{"column": "confidence", "op": "gte", "value": 3}],
            }
        }
    ]


def test_count_with_newly_registered_collection():
    result = parse_expr("family", "count(events) > 0")
    assert result == [
        {"column": {"count_of": {"relationship": "events"}}, "op": "gt", "value": 0}
    ]


def test_self_referencing_collection_parses():
    result = parse_expr("person", "not exists(associations)")
    assert result == [{"not": {"exists": {"relationship": "associations"}}}]


def test_citation_source_relationship_reference():
    result = parse_expr("citation", "source.title == 'Census Records'")
    assert result == [
        {
            "column": {"json_path": ["source", "title"]},
            "op": "eq",
            "value": "Census Records",
        }
    ]


def test_compile_expr_citation_source_end_to_end_sqlite_execution():
    import sqlite3

    from gramps_object_query_language.query import Dialect, Query, compile_query

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE citation (handle TEXT, source_handle TEXT)")
    conn.execute("CREATE TABLE source (handle TEXT, title TEXT)")
    conn.execute("INSERT INTO source VALUES ('src1', 'Census Records')")
    conn.execute("INSERT INTO citation VALUES ('c1', 'src1')")

    spec, where = compile_expr("citation", "source.title == 'Census Records'")
    sql, params = compile_query(spec, Query(select=["handle"], where=where), dialect=Dialect.SQLITE)
    assert conn.execute(sql, params).fetchall() == [("c1",)]


def test_compile_expr_self_referencing_collection_end_to_end_sqlite_execution():
    import json
    import sqlite3

    from gramps_object_query_language.query import Dialect, Query, compile_query

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE person (handle TEXT, given_name TEXT, json_data TEXT)")
    conn.execute(
        "INSERT INTO person VALUES ('alice', 'Alice', ?)",
        (json.dumps({"person_ref_list": [{"ref": "bob"}]}),),
    )
    conn.execute(
        "INSERT INTO person VALUES ('bob', 'Bob', ?)", (json.dumps({"person_ref_list": []}),)
    )

    spec, where = compile_expr("person", "exists(associations, given_name == 'Bob')")
    sql, params = compile_query(spec, Query(select=["handle"], where=where), dialect=Dialect.SQLITE)
    assert conn.execute(sql, params).fetchall() == [("alice",)]


# --- backlinks (reverse references) ---------------------------------------------


def test_backlinks_no_condition():
    result = parse_expr("note", "not exists(backlinks)")
    assert result == [{"not": {"exists": {"relationship": "backlinks"}}}]


def test_backlinks_class_filter_eq():
    result = parse_expr("note", 'exists(backlinks, _class == "Person")')
    assert result == [
        {
            "exists": {
                "relationship": "backlinks",
                "where": [{"column": "_class", "op": "eq", "value": "Person"}],
            }
        }
    ]


def test_backlinks_class_filter_ne():
    result = parse_expr("note", 'exists(backlinks, _class != "Person")')
    assert result == [
        {
            "exists": {
                "relationship": "backlinks",
                "where": [{"column": "_class", "op": "ne", "value": "Person"}],
            }
        }
    ]


def test_backlinks_class_filter_in():
    result = parse_expr("note", 'exists(backlinks, _class in ["Person", "Family"])')
    assert result == [
        {
            "exists": {
                "relationship": "backlinks",
                "where": [{"column": "_class", "op": "in", "value": ["Person", "Family"]}],
            }
        }
    ]


def test_backlinks_class_filter_operand_order_flips():
    # The literal happened to be written on the left -- same flip-order
    # support every other comparison gets (see the operand-ordering tests
    # above), for consistency, even though nobody's likely to write it this
    # way in practice.
    result = parse_expr("note", 'exists(backlinks, "Person" == _class)')
    assert result == [
        {
            "exists": {
                "relationship": "backlinks",
                "where": [{"column": "_class", "op": "eq", "value": "Person"}],
            }
        }
    ]


def test_backlinks_class_filter_is_and_is_not_sugar():
    result = parse_expr("note", 'exists(backlinks, _class is "Person")')
    assert result == [
        {
            "exists": {
                "relationship": "backlinks",
                "where": [{"column": "_class", "op": "eq", "value": "Person"}],
            }
        }
    ]
    result = parse_expr("note", 'exists(backlinks, _class is not "Person")')
    assert result == [
        {
            "exists": {
                "relationship": "backlinks",
                "where": [{"column": "_class", "op": "ne", "value": "Person"}],
            }
        }
    ]


def test_backlinks_count():
    result = parse_expr("note", "count(backlinks) == 0")
    assert result == [
        {"column": {"count_of": {"relationship": "backlinks"}}, "op": "eq", "value": 0}
    ]


def test_backlinks_comprehension_sugar():
    # Needs no dedicated support in _ComprehensionDesugarer -- it already
    # rewrites any(elt for x in <bare-name> if ...) into exists(<name>,
    # <condition>) purely syntactically, before resolve_collection is ever
    # consulted, so this works the moment "backlinks" itself resolves.
    result = parse_expr("note", 'any(obj for obj in backlinks if obj._class == "Person")')
    assert result == [
        {
            "exists": {
                "relationship": "backlinks",
                "where": [{"column": "_class", "op": "eq", "value": "Person"}],
            }
        }
    ]


def test_backlinks_condition_must_be_single_comparison():
    with pytest.raises(QueryLangError):
        parse_expr("note", 'exists(backlinks, _class == "Person" or _class == "Family")')
    with pytest.raises(QueryLangError):
        parse_expr("note", "exists(backlinks, gender == 1)")


def test_backlinks_condition_field_must_be_class():
    with pytest.raises(QueryLangError):
        parse_expr("note", 'exists(backlinks, text.string == "hello")')


def test_backlinks_condition_only_supports_eq_ne_in():
    with pytest.raises(QueryLangError):
        parse_expr("note", 'exists(backlinks, _class < "Person")')


def test_backlinks_condition_value_must_be_string():
    with pytest.raises(QueryLangError):
        parse_expr("note", "exists(backlinks, _class == 1)")


def test_backlinks_in_requires_class_on_left():
    with pytest.raises(QueryLangError):
        parse_expr("note", 'exists(backlinks, "Person" in _class)')


def test_compile_expr_backlinks_end_to_end_sqlite_execution():
    import sqlite3

    from gramps_object_query_language.query import Dialect, Query, compile_query

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE note (handle TEXT, json_data TEXT)")
    conn.execute(
        "CREATE TABLE reference (obj_handle TEXT, obj_class TEXT, ref_handle TEXT, ref_class TEXT)"
    )
    conn.execute("INSERT INTO note VALUES ('note-referenced', '{}')")
    conn.execute("INSERT INTO note VALUES ('note-orphan', '{}')")
    conn.execute("INSERT INTO reference VALUES ('person-1', 'Person', 'note-referenced', 'Note')")

    spec, where = compile_expr("note", "not exists(backlinks)")
    sql, params = compile_query(spec, Query(select=["handle"], where=where), dialect=Dialect.SQLITE)
    assert conn.execute(sql, params).fetchall() == [("note-orphan",)]

    spec, where = compile_expr("note", 'exists(backlinks, _class == "Person")')
    sql, params = compile_query(spec, Query(select=["handle"], where=where), dialect=Dialect.SQLITE)
    assert conn.execute(sql, params).fetchall() == [("note-referenced",)]


# --- select entries -----------------------------------------------------------
#
# `parse_select` is the `select` counterpart to `parse_expr`'s `where_expr`:
# the same "almost Python" column grammar, one entry per string, with an
# optional `as <key>` alias. The invariant these tests defend is that a path
# spelled into `select` resolves to exactly what the same path spelled into
# `where_expr` resolves to.


def test_parse_select_flat_column():
    assert parse_select(PERSON, ["gramps_id"]) == [("gramps_id", "gramps_id")]


def test_parse_select_relationship_path():
    [(ref, key)] = parse_select(PERSON, ["birth.place.title"])
    assert ref == resolve_column_path(PERSON, ["birth", "place", "title"])
    assert key == "birth.place.title"


def test_parse_select_json_path_with_index():
    [(ref, key)] = parse_select(PERSON, ["primary_name.surname_list[0].surname"])
    assert ref == JsonPath(("primary_name", "surname_list", 0, "surname"))
    assert key == "primary_name.surname_list[0].surname"


def test_parse_select_resolves_same_ref_as_where_expr():
    """The whole point of sharing one grammar: `birth.date.sortval` in a
    `select` entry and in a `where_expr` comparison have to resolve to the
    identical `ColumnRef`.
    """
    [(select_ref, _key)] = parse_select(PERSON, ["birth.date.sortval"])
    where = compile_expr_for_spec(PERSON, "birth.date.sortval > 0")
    assert select_ref == where.column


def test_parse_select_alias():
    [(ref, key)] = parse_select(PERSON, ["birth.place.title as birthplace"])
    assert isinstance(ref, RelatedObject)
    assert key == "birthplace"


def test_parse_select_count_call_with_alias():
    [(ref, key)] = parse_select(PERSON, ["count(events) as n_events"])
    assert isinstance(ref, CollectionCount)
    assert key == "n_events"


def test_parse_select_len_call_with_alias():
    """len(...) is the canonical spelling for this same select-entry form."""
    [(ref, key)] = parse_select(PERSON, ["len(events) as n_events"])
    assert isinstance(ref, CollectionCount)
    assert key == "n_events"


def test_parse_select_count_call_with_condition():
    [(ref, _key)] = parse_select(
        FAMILY, ["count(children, gender == 1) as n_sons"]
    )
    assert isinstance(ref, CollectionCount)
    assert ref.condition == Eq("gender", 1)


def test_parse_select_count_call_without_alias_uses_its_own_text():
    """`count(...)` has no path to derive a key from, so it falls back to
    the entry's own text rather than erroring.
    """
    [(ref, key)] = parse_select(PERSON, ["count(events)"])
    assert isinstance(ref, CollectionCount)
    assert key == "count(events)"


def test_parse_select_count_fallback_keys_stay_distinct():
    """Two counts over the same collection differ only by condition -- a
    derived name (`events_count`) would collide; the source text doesn't.
    """
    keys = [key for _, key in parse_select(
        PERSON, ["count(events)", "count(events, private == True)"]
    )]
    assert keys == ["count(events)", "count(events, private == True)"]


def test_parse_select_rejects_unknown_field():
    """Checked against Gramps' own JSON Schema for Person -- no flat-column
    whitelist involved, and no special rule for single-segment names.
    """
    with pytest.raises(QueryLangError, match="unknown field 'gendr'"):
        parse_select(PERSON, ["gendr"])


def test_parse_select_allows_top_level_json_struct():
    """`primary_name` is a real Person field (an object), so selecting the
    whole struct is allowed -- it just isn't a *flat* column.
    """
    [(ref, key)] = parse_select(PERSON, ["primary_name"])
    assert ref == JsonPath(("primary_name",))
    assert key == "primary_name"


def test_parse_select_rejects_relationship_from_the_wrong_type():
    with pytest.raises(QueryLangError, match="unknown field 'father' on Person"):
        parse_select(PERSON, ["father.surname"])


def test_where_expr_rejects_unknown_field():
    """The same check applies to filtering: a typo'd `where_expr` path used
    to compile fine and match nothing. Surfaces as `QueryError` (raised
    during translation) rather than `QueryLangError` (raised during
    parsing) -- both are already caught at the same call sites.
    """
    with pytest.raises(QueryError, match="unknown field"):
        compile_expr_for_spec(PERSON, "primary_name.frist_name == 'x'")


def test_parse_select_bare_relationship_name_is_its_handle():
    [(ref, key)] = parse_select(PERSON, ["birth"])
    assert key == "birth"
    assert ref == parse_select(PERSON, ["birth.handle"])[0][0]


def test_parse_select_rejects_duplicate_keys():
    with pytest.raises(QueryLangError):
        parse_select(PERSON, ["gramps_id", "birth.place.title as gramps_id"])


def test_parse_select_rejects_duplicate_keys_from_identical_paths():
    with pytest.raises(QueryLangError):
        parse_select(PERSON, ["birth.place.title", "birth.place.title"])


@pytest.mark.parametrize(
    "entry",
    [
        "",
        "   ",
        "gender == 1",
        "gramps_id as",
        "as key",
        "gramps_id as 2bad",
        "gramps_id as a b",
        "surname_list[0",
        "upper(surname) as u",
    ],
)
def test_parse_select_rejects_malformed_entry(entry):
    with pytest.raises(QueryLangError):
        parse_select(PERSON, [entry])


def test_parse_select_entry_is_the_single_entry_form():
    assert parse_select_entry(PERSON, "gramps_id") == ("gramps_id", "gramps_id")


def test_parse_select_output_feeds_compile_query():
    """`parse_select`'s refs go straight into `Query.select`, and its keys
    line up positionally with the compiled row.
    """
    parsed = parse_select(PERSON, ["handle", "birth.place.title as birthplace"])
    sql, params = compile_query(
        PERSON, Query(select=[ref for ref, _ in parsed]), dialect=Dialect.SQLITE
    )
    assert [key for _, key in parsed] == ["handle", "birthplace"]
    assert sql.startswith("SELECT handle, (SELECT (SELECT title FROM place")


# --- parse_order_by -----------------------------------------------------------


@pytest.mark.parametrize(
    "entry,direction",
    [("surname", "asc"), ("-surname", "desc"), ("  - surname ", "desc")],
)
def test_parse_order_by_direction(entry, direction):
    assert parse_order_by_entry(PERSON, entry) == OrderBy("surname", direction)


def test_parse_order_by_resolves_same_ref_as_select():
    """A sort column means what the same text means in `select`."""
    for text in ["birth.date.sortval", "primary_name.surname_list[0].surname", "count(events)", "len(event_ref_list)"]:
        ref, _ = parse_select_entry(PERSON, f"{text} as k")
        assert parse_order_by_entry(PERSON, f"-{text}") == OrderBy(ref, "desc")
    assert isinstance(parse_order_by_entry(FAMILY, "father.surname").column, RelatedObject)


def test_parse_order_by_column_named_desc():
    """Media has a real `desc` column; a sort keyword would have made it
    ambiguous, `-` doesn't."""
    from gramps_object_query_language.query import MEDIA

    assert parse_order_by(MEDIA, ["desc", "-desc"]) == [OrderBy("desc", "asc"), OrderBy("desc", "desc")]


def test_parse_order_by_keeps_list_order():
    assert parse_order_by(PERSON, ["surname", "-given_name"]) == [
        OrderBy("surname", "asc"), OrderBy("given_name", "desc"),
    ]


@pytest.mark.parametrize(
    "entry",
    ["", "   ", "-", "--surname", "nope", "-nope", "surname as s", "surname desc", "+surname",
     "birth.date.sortval > 0"],
)
def test_parse_order_by_rejects_malformed_entry(entry):
    with pytest.raises(QueryLangError):
        parse_order_by(PERSON, [entry])


def test_parse_order_by_end_to_end_sqlite_execution():
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE family (handle TEXT, json_data TEXT)")
    for handle, kids in [("two", 2), ("none", 0), ("three", 3)]:
        conn.execute(
            "INSERT INTO family VALUES (?, ?)",
            (handle, json.dumps({"child_ref_list": [{"ref": f"c{i}"} for i in range(kids)]})),
        )
    order_by = parse_order_by(FAMILY, ["-len(child_ref_list)"])
    sql, params = compile_query(FAMILY, Query(select=["handle"], order_by=order_by), dialect=Dialect.SQLITE)
    assert [row[0] for row in conn.execute(sql, params)] == ["three", "two", "none"]
    order_by = parse_order_by(FAMILY, ["len(child_ref_list)"])
    sql, params = compile_query(FAMILY, Query(select=["handle"], order_by=order_by), dialect=Dialect.SQLITE)
    assert [row[0] for row in conn.execute(sql, params)] == ["none", "two", "three"]


# --- dotted strings in a `where` leaf's column --------------------------------


def test_where_leaf_column_accepts_path_string():
    """`where`'s JSON form takes the same dotted string, via
    `json_column_to_ref` -- previously only `{"json_path": [...]}` worked.
    """
    where = where_list_to_ast(
        [{"column": "birth.place.title", "op": "eq", "value": "Chicago"}], PERSON
    )
    assert where == Eq(resolve_column_path(PERSON, ["birth", "place", "title"]), "Chicago")


def test_where_leaf_column_still_rejects_unknown_flat_column():
    with pytest.raises(QueryError):
        where_list_to_ast(
            [{"column": "gendr", "op": "eq", "value": 1}], PERSON
        )


# --- Env: caller-supplied values --------------------------------------------


def test_env_scalar_becomes_a_literal():
    assert parse_expr("person", "handle == Env.HOME_PERSON", env={"HOME_PERSON": "H1"}) == [
        {"column": "handle", "op": "eq", "value": "H1"}
    ]


def test_env_on_the_left_flips_like_a_literal():
    assert parse_expr("person", "Env.ID < gramps_id", env={"ID": "I1"}) == [
        {"column": "gramps_id", "op": "gt", "value": "I1"}
    ]


def test_env_list_in():
    assert parse_expr("event", "handle in Env.BOOKMARKS", env={"BOOKMARKS": ["a", "b"]}) == [
        {"column": "handle", "op": "in", "value": ["a", "b"]}
    ]


def test_env_tuple_is_a_list_too():
    assert parse_expr("event", "handle in Env.B", env={"B": ("a",)})[0]["value"] == ["a"]


def test_empty_env_list_is_allowed_but_literal_empty_list_is_not():
    assert parse_expr("event", "handle in Env.BOOKMARKS", env={"BOOKMARKS": []}) == [
        {"column": "handle", "op": "in", "value": []}
    ]
    with pytest.raises(QueryLangError, match="non-empty"):
        parse_expr("event", "handle in []")


def test_env_substring_and_regex():
    assert parse_expr("note", "Env.T in text.string", env={"T": "war"}) == [
        {"column": {"json_path": ["text", "string"]}, "op": "contains", "value": "war"}
    ]
    assert parse_expr("person", "regex(gramps_id, Env.P)", env={"P": "^I0"})[0]["value"] == "^I0"


def test_env_through_a_relationship_and_inside_any():
    env = {"HOME": "H1"}
    assert parse_expr("family", "father.handle == Env.HOME or mother.handle == Env.HOME", env=env)
    result = parse_expr("person", "any(c.handle == Env.HOME for c in associations)", env=env)
    assert "H1" in repr(result)


def test_env_name_is_case_sensitive_and_must_be_known():
    with pytest.raises(QueryLangError, match=r"unknown Env value Env.home \(did you mean 'Env.HOME'\?\) \(passed in: Env.HOME\)"):
        parse_expr("person", "handle == Env.home", env={"HOME": "H1"})
    with pytest.raises(QueryLangError, match=r"unknown Env value Env.HOME: no Env values were passed in"):
        parse_expr("person", "handle == Env.HOME")


def test_bare_env_is_rejected():
    with pytest.raises(QueryLangError, match="needs a name"):
        parse_expr("person", "handle == Env", env={"HOME": "H1"})


def test_env_rejects_values_that_are_not_literals():
    with pytest.raises(QueryLangError, match="must be a string"):
        parse_expr("person", "handle == Env.X", env={"X": {"a": 1}})
    with pytest.raises(QueryLangError, match="must be a string"):
        parse_expr("person", "handle in Env.X", env={"X": [["nested"]]})


def test_env_value_is_never_parsed_as_an_expression():
    """An Env string is a value, so quotes or GOQL syntax inside it are
    just characters -- nothing to escape."""
    nasty = "x' or handle != '"
    assert parse_expr("person", "handle == Env.X", env={"X": nasty}) == [
        {"column": "handle", "op": "eq", "value": nasty}
    ]


def test_lowercase_env_is_still_an_ordinary_path():
    """Only the capitalized `Env` is special; `env.x` stays a field path,
    rejected downstream like any unknown field."""
    result = parse_expr("person", "handle == env.x", env={"x": "H1"})
    assert result == [{"column": "handle", "op": "eq", "value_column": {"json_path": ["env", "x"]}}]


def test_compile_expr_passes_env_through():
    spec, where = compile_expr("person", "handle == Env.H", env={"H": "H1"})
    assert "H1" in repr(where)
    assert "H1" in repr(compile_expr_for_spec(spec, "handle == Env.H", env={"H": "H1"}))


@pytest.mark.parametrize("expr", [
    "handle == Env.BOOKMARKS",
    "Env.BOOKMARKS == handle",
    "Env.BOOKMARKS in gramps_id",
    "like(gramps_id, Env.BOOKMARKS)",
    "regex(gramps_id, Env.BOOKMARKS)",
    "any(n.handle == Env.BOOKMARKS for n in notes)",
])
def test_env_list_used_as_a_single_value_says_so(expr):
    with pytest.raises(QueryLangError, match=r"^Env.BOOKMARKS is a list; use it with 'in', e.g. handle in Env.BOOKMARKS$"):
        parse_expr("person", expr, env={"BOOKMARKS": ["a", "b"]})


def test_env_single_value_used_with_in_says_so():
    with pytest.raises(QueryLangError, match=r"^Env.HOME is a single value; 'in' needs a list, e.g. handle == Env.HOME$"):
        parse_expr("person", "handle in Env.HOME", env={"HOME": "H1"})
    with pytest.raises(QueryLangError, match="single value"):
        parse_expr("person", "handle not in Env.HOME", env={"HOME": "H1"})


def test_env_in_select_and_order_by():
    env = {"D": "x"}
    ref, key = parse_select_entry(PERSON, "count(events, description == Env.D) as n", env)
    assert key == "n" and isinstance(ref, CollectionCount)
    assert ref.condition == Eq("description", "x")
    assert parse_select(PERSON, ["count(events, description == Env.D) as n"], env)[0] == (ref, key)
    order = parse_order_by_entry(PERSON, "-count(events, description == Env.D)", env)
    assert order == OrderBy(ref, "desc")
    assert parse_order_by(PERSON, ["-count(events, description == Env.D)"], env) == [order]
    with pytest.raises(QueryLangError, match=r"unknown Env value Env.D: no Env values were passed in"):
        parse_select_entry(PERSON, "count(events, description == Env.D)")


@pytest.mark.parametrize(
    "expr, env",
    [
        ("len(event_ref_list) > Env.N", {"N": "a"}),
        ("count(events) > '2'", {}),
        ("birth.date.sortval > 'x'", {}),
        ("gramps_id == 3", {}),
        ("surname == Env.S", {"S": 5}),
        ("gramps_id in ['I1', 3]", {}),
        ("count(events, description == 5) > 0", {}),
        ("private == 'yes'", {}),
    ],
)
def test_literal_of_the_wrong_type_is_rejected(expr, env):
    with pytest.raises(QueryError, match=r"^cannot compare \S+( count| value)? with .*: it holds (text|a number|True or False), so compare it with "):
        compile_expr_for_spec(PERSON, expr, env=env)


@pytest.mark.parametrize(
    "expr",
    [
        "len(event_ref_list) > 2",
        "gender == Person.MALE",
        "private == True",
        "private == 1",
        "birth.date.sortval > Date('1900')",
        "gramps_id == None",
        "surname is not None",
        "gramps_id in ['I1', 'I2']",
        "mother.death.date.sortval < father.death.date.sortval",
    ],
)
def test_literal_of_a_matching_type_is_accepted(expr):
    namespace = "family" if "father" in expr else "person"
    compile_expr(namespace, expr)


def test_invalid_regex_pattern_is_rejected_up_front():
    with pytest.raises(QueryError, match=r"^invalid regex pattern '\(': "):
        compile_expr_for_spec(PERSON, "regex(gramps_id, Env.P)", env={"P": "("})
    with pytest.raises(QueryError, match="invalid regex pattern"):
        Regex("gramps_id", "[")


def test_date_today_is_todays_sortval():
    """Gramps' date parser knows "today", so a saved expression using
    Date('today') stays relative to the day it's compiled (docs: Dates)."""
    import datetime

    from gramps.gen.datehandler import parser

    expected = parser.parse(datetime.date.today().isoformat()).sortval
    assert parse_expr("person", "birth.date.sortval > Date('today')") == [
        {"column": {"json_path": ["birth", "date", "sortval"]}, "op": "gt", "value": expected}
    ]
    with pytest.raises(QueryLangError, match=r"Date\('now'\): not a date Gramps can read -- try Date\('1900-01-31'\)"):
        parse_expr("person", "change > Date('now')")


# Issue #14: a path used on its own in and/or/not gets a message saying
# what to write instead, not a Python AST dump.
@pytest.mark.parametrize(
    "namespace, expr",
    [
        ("family", "mother"),
        ("family", "mother and mother.gender == Person.FEMALE"),
        ("family", "mother.gender == Person.FEMALE or mother"),
        ("family", "not mother"),
        ("person", "birth"),
    ],
)
def test_bare_relationship_as_condition_explains_itself(namespace, expr):
    with pytest.raises(QueryLangError) as excinfo:
        parse_expr(namespace, expr)
    message = str(excinfo.value)
    assert "is a link from" in message
    assert ".handle != None" in message
    assert "Name(" not in message


@pytest.mark.parametrize("expr", ["events", "not events", "events and gender == 1"])
def test_bare_collection_as_condition_explains_itself(expr):
    with pytest.raises(QueryLangError) as excinfo:
        parse_expr("person", expr)
    message = str(excinfo.value)
    assert "'events' is one of Person's collections, not a condition" in message
    assert "any(events)" in message
    assert "any(x for x in events if" in message


@pytest.mark.parametrize(
    "expr, text",
    [
        ("gramps_id", "gramps_id"),
        ("primary_name.first_name and gender == 1", "primary_name.first_name"),
        ("not primary_name.surname_list[0].surname", "primary_name.surname_list[0].surname"),
        ("birth.date or gender == 1", "birth.date"),
    ],
)
def test_bare_value_path_as_condition_explains_itself(expr, text):
    with pytest.raises(QueryLangError) as excinfo:
        parse_expr("person", expr)
    message = str(excinfo.value)
    assert f"{text!r} is a value, not a condition" in message
    assert f"{text} == ..." in message


def test_non_path_leaf_error_shows_source_not_ast_dump():
    with pytest.raises(QueryLangError) as excinfo:
        parse_expr("person", "1 and gender == 1")
    message = str(excinfo.value)
    assert message.endswith("got: 1")
    assert "Constant(" not in message


@pytest.mark.parametrize(
    "namespace, expr",
    [
        ("family", "mother.handle != None and mother.gender == Person.FEMALE"),
        ("person", "birth.handle != None"),
        ("person", "any(events)"),
        ("person", "any(x for x in events if x.gramps_id == 'E0001')"),
        ("person", "primary_name.first_name != None"),
    ],
)
def test_bare_path_error_suggestions_are_valid(namespace, expr):
    # Every spelling the messages above suggest must itself compile.
    compile_expr(namespace, expr)


# --- comprehensions in select/order_by ---------------------------------------


@pytest.mark.parametrize(
    "spec, comprehension, kind",
    [
        (
            FAMILY,
            "len([c for c in child_ref_list if c.frel.value == ChildRefType.BIRTH "
            "and c.mrel.value == ChildRefType.BIRTH])",
            JsonArrayCount,
        ),
        (
            PERSON,
            "len([e for e in events if e.type.value == EventType.CENSUS])",
            CollectionCount,
        ),
    ],
)
def test_select_and_order_by_take_the_comprehension_form(spec, comprehension, kind):
    """A column or sort can be written as a comprehension, as a filter can.
    (What it counts is checked against a real tree in test_evaluator.py.)"""
    [(ref, key)] = parse_select(spec, [comprehension + " as n"])
    assert key == "n" and isinstance(ref, kind)
    [order] = parse_order_by(spec, ["-" + comprehension])
    assert isinstance(order.column, kind) and order.direction == "desc"


# --- <collection>[n].<field> ---------------------------------------------------


def test_indexed_collection_hop_resolves_like_a_relationship():
    [(ref, key)] = parse_select(PERSON, ["parent_families[0].father.primary_name"])
    assert key == "parent_families[0].father.primary_name"
    assert isinstance(ref, RelatedObject)
    assert ref.handle_ref == JsonPath(("parent_family_list", 0))
    assert isinstance(ref.field, RelatedObject) and ref.field.name == "father"
    # A ref-object list reads the entry's `ref`.
    [(children, _)] = parse_select(FAMILY, ["children[2].gramps_id"])
    assert children.handle_ref == JsonPath(("child_ref_list", 2, "ref"))
    # The same text in a filter resolves to the same reference.
    where = compile_expr_for_spec(PERSON, "parent_families[0].father.primary_name.first_name == 'Ann'")
    assert where.column.handle_ref == ref.handle_ref


@pytest.mark.parametrize(
    "entry, message",
    [
        ("child_refs[0].frel", "child_refs is a collection, not a field, and its entries can't be picked by number"),
        ("backlinks[0].handle", "backlinks is a collection, not a field"),
        ("parent_families.father.surname", "parent_families is a collection of Family records, not a field -- read one of them as parent_families[0]"),
    ],
)
def test_indexed_collection_hop_rejects(entry, message):
    with pytest.raises(QueryLangError, match=message.replace("[", r"\[").replace("]", r"\]").replace(".", r"\.")):
        parse_select(PERSON, [entry])


# --- a link to one record, written on its own: its handle -----------------------

#: (namespace, bare, spelled out): each bare form means the same as `.handle`
#: after it, as a bare `place` on an Event is that place's handle.
_BARE_LINKS = [
    ("Family", "father", "father.handle"),
    ("Person", "birth", "birth.handle"),
    ("Person", "parent_families[0]", "parent_families[0].handle"),
    ("Person", "parent_families[0].father", "parent_families[0].father.handle"),
    ("Person", "siblings[1]", "siblings[1].handle"),
    ("Person", "[f for f in parent_families][0]", "[f for f in parent_families][0].handle"),
    ("Person", "[f for f in parent_families if f.father == 'h'][0].mother", "[f for f in parent_families if f.father.handle == 'h'][0].mother.handle"),
    ("Note", "backlinks['Person']", "backlinks['Person'].handle"),
]

#: Loop forms, where only `where` applies.
_BARE_LOOP_LINKS = [
    ("Family", "any(c == 'h' for c in children)", "any(c.handle == 'h' for c in children)"),
    ("Family", "any(c in ['h', 'i'] for c in children)", "any(c.handle in ['h', 'i'] for c in children)"),
    ("Family", "len([c for c in children if c != 'h']) > 1", "len([c for c in children if c.handle != 'h']) > 1"),
    ("Person", "any(f.father == 'h' for f in parent_families)", "any(f.father.handle == 'h' for f in parent_families)"),
    ("Note", "any(p == 'h' for p in backlinks['Person'])", "any(p.handle == 'h' for p in backlinks['Person'])"),
    ("Event", "any(r.referrer == 'h' for r in event_refs)", "any(r.referrer.handle == 'h' for r in event_refs)"),
    ("Person", "any(r.referrer == 'h' for r in child_refs)", "any(r.referrer.handle == 'h' for r in child_refs)"),
    ("Family", "count(children, handle != 'h') > 0", "count(children, handle != 'h') > 0"),
]


@pytest.mark.parametrize("namespace, bare, spelled", _BARE_LINKS)
@pytest.mark.parametrize(
    "condition",
    ["{} == 'h'", "{} != 'h'", "{} == None", "{} != None", "{} in ['h', 'i']", "{} not in ['h']", "'h' == {}", "{} == Env.H"],
)
def test_bare_link_means_its_handle_in_where(namespace, bare, spelled, condition):
    # repr: `Not`/`Exists` compare by identity.
    env = {"H": "h"}
    assert repr(compile_expr(namespace, condition.format(bare), env)) == repr(
        compile_expr(namespace, condition.format(spelled), env)
    )


@pytest.mark.parametrize("namespace, bare, spelled", _BARE_LINKS)
def test_bare_link_means_its_handle_in_select_and_order_by(namespace, bare, spelled):
    spec = resolve_namespace(namespace)
    assert parse_select(spec, [f"{bare} as v"]) == parse_select(spec, [f"{spelled} as v"])
    [(ref, key)] = parse_select(spec, [bare])
    assert ref == parse_select(spec, [spelled])[0][0]
    assert key == bare
    assert parse_order_by(spec, [f"-{bare}"]) == parse_order_by(spec, [f"-{spelled}"])


@pytest.mark.parametrize("namespace, bare, spelled", _BARE_LOOP_LINKS)
def test_bare_loop_variable_means_its_handle(namespace, bare, spelled):
    assert repr(compile_expr(namespace, bare)) == repr(compile_expr(namespace, spelled))


def test_bare_link_select_key_is_the_link_name():
    assert [key for _, key in parse_select(FAMILY, ["father", "mother"])] == ["father", "mother"]


# --- [x.f for x in rel if cond][n] ---------------------------------------------


def test_picked_entry_parses_in_select_where_and_order_by():
    entry = "[a.value for a in attribute_list if a.type.value == AttributeType.OCCUPATION][0]"
    [(ref, key)] = parse_select(PERSON, [entry])
    assert key == entry  # no path spelling: the entry's own text
    where = compile_expr_for_spec(PERSON, entry + " == 'Farmer'")
    assert where.column == ref
    [order] = parse_order_by(PERSON, ["-" + entry])
    assert order.column == ref and order.direction == "desc"
    [(hop, _)] = parse_select(PERSON, ["[f for f in parent_families if f.father.surname == 'Smith'][0].mother.primary_name as m"])
    assert isinstance(hop, RelatedObject) and hop.field.name == "mother"


@pytest.mark.parametrize(
    "entry, message",
    [
        ("[b for b in backlinks][0].handle", "can't take one entry of 'backlinks'"),
        ("[a.value for a in attribute_list][-1]", "an index is a number from 0"),
        ("[len(a) for a in attribute_list][0]", "collect the loop variable or a field of it"),
        ("[surname for a in attribute_list][0]", "collect the loop variable or a field of it"),
        ("[a for a in gramps_id][0]", "gramps_id isn't a list"),
    ],
)
def test_picked_entry_rejects(entry, message):
    with pytest.raises(QueryLangError, match=re.escape(message)):
        parse_select(PERSON, [entry + " as v"], env={"N": 0})


# --- arithmetic ------------------------------------------------------------------


def test_arithmetic_parses_in_select_where_and_order_by():
    from gramps_object_query_language.query import Arithmetic

    entry = "(death.date.sortval - birth.date.sortval) // 365"
    [(ref, key)] = parse_select(PERSON, [entry])
    assert isinstance(ref, Arithmetic) and ref.op == "//" and ref.integral
    assert key == entry
    assert parse_order_by(PERSON, ["-" + entry])[0].column == ref
    assert compile_expr_for_spec(PERSON, entry + " > 80").column == ref
    [(ratio, _)] = parse_select(PERSON, ["len(event_ref_list) / 2 as r"])
    assert not ratio.integral


@pytest.mark.parametrize(
    "entry, message",
    [
        ("birth.date - death.date", "for a date, use birth.date.sortval"),
        ("gramps_id + 1", "+ can't join text and a number: gramps_id is text but 1 is a number"),
        ("1 + 2", "at least one field"),
        ("birth.date.sortval % 7", "supported: + - * / //"),
        ("birth.date.sortval + 'x'", "+ can't join text and a number: 'x' is text but birth.date.sortval is a number"),
        ("birth.date.sortval - 'x'", "- doesn't work on text ('x') -- only + joins text"),
        ("birth.date.sortval + True", "needs numbers, not True"),
    ],
)
def test_arithmetic_rejects(entry, message):
    with pytest.raises(QueryLangError, match=re.escape(message)):
        parse_select(PERSON, [entry + " as v"])


# --- joining text with + -------------------------------------------------------


_FIRST = JsonPath(("primary_name", "first_name"))
_CALL = JsonPath(("primary_name", "call"))


@pytest.mark.parametrize(
    "entry, parts",
    [
        ("primary_name.first_name + ' ' + primary_name.call", (_FIRST, " ", _CALL)),
        ("primary_name.first_name + primary_name.call", (_FIRST, _CALL)),
        ("'Mr. ' + primary_name.first_name", ("Mr. ", _FIRST)),
        ("primary_name.first_name + '!'", (_FIRST, "!")),
        # Grouped either way, it's one flat join.
        ("primary_name.first_name + (' ' + primary_name.call)", (_FIRST, " ", _CALL)),
        ("(primary_name.first_name + ' ') + primary_name.call", (_FIRST, " ", _CALL)),
        # A flat column is marked as a field, never read as text.
        ("gramps_id + ': ' + primary_name.first_name", (FlatColumnRef("gramps_id"), ": ", _FIRST)),
    ],
)
def test_joined_text_parses_in_select_where_and_order_by(entry, parts):
    from gramps_object_query_language.query import Concat

    [(ref, key)] = parse_select(PERSON, [entry])
    assert ref == Concat(parts)
    assert key == entry
    assert parse_order_by(PERSON, ["-" + entry])[0].column == ref
    assert compile_expr_for_spec(PERSON, entry + " == 'x'").column == ref
    # Written on the right of a comparison too.
    assert compile_expr_for_spec(PERSON, "'x' < " + entry).column == ref


def test_joined_text_reads_through_a_link_and_a_picked_entry():
    from gramps_object_query_language.query import Concat

    [(ref, _)] = parse_select(PERSON, ["birth.gramps_id + ' ' + primary_name.surname_list[0].surname"])
    assert isinstance(ref, Concat) and isinstance(ref.parts[0], RelatedObject)
    [(ref, _)] = parse_select(
        PERSON, ["[a.value for a in attribute_list if a.type.value == AttributeType.OCCUPATION][0] + '!'"]
    )
    assert isinstance(ref, Concat) and ref.parts[1] == "!"


@pytest.mark.parametrize(
    "entry, message",
    [
        ("primary_name.first_name + 1", "+ can't join text and a number: primary_name.first_name is text but 1 is a number"),
        ("1 + primary_name.first_name", "+ can't join text and a number: primary_name.first_name is text but 1 is a number"),
        ("primary_name.first_name + len(event_ref_list)", "primary_name.first_name is text but this count is a number"),
        ("'x' + birth.date.sortval - 1", "'x' is text but birth.date.sortval is a number"),
        ("primary_name.first_name - primary_name.call", "primary_name.first_name isn't a number, so it can't be used in arithmetic -- only + works on text"),
        ("primary_name.first_name * 2", "primary_name.first_name isn't a number"),
        ("'a' + 'b'", "arithmetic needs at least one field, not only text"),
        ("primary_name.first_name + birth.date", "birth.date isn't a number"),
    ],
)
def test_joined_text_rejects(entry, message):
    with pytest.raises(QueryLangError, match=re.escape(message)):
        parse_select(PERSON, [entry + " as v"])


@pytest.mark.parametrize(
    "expr, message",
    [
        ("primary_name.first_name + primary_name.call == 3", "it holds text, so compare it with text in quotes"),
        ("primary_name.first_name + primary_name.call == birth_ref_index", "can't compare joined text with a number field"),
        ("primary_name.first_name + primary_name.call == len(event_ref_list)", "can't compare joined text with a number field"),
        ("len(event_ref_list) == primary_name.first_name + primary_name.call", "can't compare a number with a text field"),
    ],
)
def test_joined_text_compares_only_with_text(expr, message):
    with pytest.raises((QueryLangError, QueryError), match=re.escape(message)):
        compile_expr_for_spec(PERSON, expr)


# --- a value picked with or ----------------------------------------------------


_NICK = JsonPath(("primary_name", "nick"))


@pytest.mark.parametrize(
    "entry, parts, kind",
    [
        ("primary_name.call or primary_name.first_name", (_CALL, _FIRST), "text"),
        ("primary_name.call or primary_name.nick or primary_name.first_name", (_CALL, _NICK, _FIRST), "text"),
        # Grouped either way, it's one choice.
        ("primary_name.call or (primary_name.nick or primary_name.first_name)", (_CALL, _NICK, _FIRST), "text"),
        ("(primary_name.call or primary_name.nick) or primary_name.first_name", (_CALL, _NICK, _FIRST), "text"),
        ("primary_name.call or '?'", (_CALL, "?"), "text"),
        ("'?' or primary_name.call", ("?", _CALL), "text"),
        ("gramps_id or primary_name.call", (FlatColumnRef("gramps_id"), _CALL), "text"),
        ("birth_ref_index or -1", (FlatColumnRef("birth_ref_index"), -1), "number"),
        ("len(event_ref_list) or 1", (Length(JsonPath(("event_ref_list",))), 1), "number"),
    ],
)
def test_value_or_parses_in_select_where_and_order_by(entry, parts, kind):
    from gramps_object_query_language.query import Coalesce

    [(ref, key)] = parse_select(PERSON, [entry])
    assert isinstance(ref, Coalesce) and ref.parts == parts and ref.kind == kind
    assert key == entry
    assert parse_order_by(PERSON, ["-(" + entry + ")"])[0].column == ref
    value = "'x'" if kind == "text" else "3"
    assert compile_expr_for_spec(PERSON, f"({entry}) == {value}").column == ref
    assert compile_expr_for_spec(PERSON, f"{value} < ({entry})").column == ref


def test_value_or_mixes_with_arithmetic_and_joining():
    from gramps_object_query_language.query import Arithmetic, Coalesce, Concat

    [(joined, _)] = parse_select(PERSON, ["(primary_name.call or primary_name.first_name) + ' ' + primary_name.nick"])
    assert isinstance(joined, Concat) and isinstance(joined.parts[0], Coalesce)
    [(picked, _)] = parse_select(PERSON, ["primary_name.call or primary_name.first_name + ' ' + primary_name.nick"])
    assert isinstance(picked, Coalesce) and isinstance(picked.parts[1], Concat)
    [(sum_, _)] = parse_select(PERSON, ["(birth_ref_index or 0) + 1"])
    assert isinstance(sum_, Arithmetic) and sum_.integral
    [(choice, _)] = parse_select(PERSON, ["birth.date.dateval[2] or 0.5"])
    assert not choice.integral


@pytest.mark.parametrize(
    "entry, message",
    [
        ("primary_name.call or 1", "'or' picks between text or between numbers, not both: primary_name.call is text but 1 is a number"),
        ("birth.date.sortval or primary_name.call", "primary_name.call is text but birth.date.sortval is a number"),
        ("'a' or 'b'", "'or' needs at least one field, not only values written out"),
        ("birth.date or primary_name.call", "birth.date is neither text nor a number, so 'or' can't pick it -- for a date, use birth.date.sortval"),
        ("private or primary_name.call", "private is True or False, so 'or' can't pick it"),
        ("primary_name.call or True", "expected a field here"),
    ],
)
def test_value_or_rejects(entry, message):
    with pytest.raises(QueryLangError, match=re.escape(message)):
        parse_select(PERSON, [entry + " as v"])


@pytest.mark.parametrize(
    "expr, message",
    [
        # `or` between values, where a condition belongs.
        (
            "primary_name.call or primary_name.first_name",
            "'primary_name.call or primary_name.first_name' is a value (the first of them that isn't empty), "
            "not a condition -- compare it to something, e.g. (primary_name.call or primary_name.first_name) == ...",
        ),
        # Python reads this as `call or (first_name == 'Will')`.
        (
            "primary_name.call or primary_name.first_name == 'Will'",
            "'primary_name.call' is a value, not a condition -- compare it to something, e.g. "
            "primary_name.call == ... or primary_name.call != None; or, to compare the first of them "
            "that isn't empty, put them in parentheses: (primary_name.call or primary_name.first_name) == 'Will'",
        ),
        (
            "gramps_id or primary_name.call or primary_name.first_name != 'Will'",
            "(gramps_id or primary_name.call or primary_name.first_name) != 'Will'",
        ),
        ("(primary_name.call or primary_name.first_name) == 3", "it holds text, so compare it with text in quotes"),
        ("(primary_name.call or primary_name.first_name) == len(event_ref_list)", "can't compare text with a number field"),
        ("(birth_ref_index or 0) == primary_name.call", "can't compare a number with a text field"),
    ],
)
def test_value_or_where_errors(expr, message):
    with pytest.raises((QueryLangError, QueryError), match=re.escape(message)):
        compile_expr_for_spec(PERSON, expr)


def test_or_between_conditions_is_unchanged():
    compiled = compile_expr_for_spec(PERSON, "gramps_id == 'I1' or primary_name.call == 'Will'")
    assert repr(compiled) == repr(Or(Eq("gramps_id", "I1"), Eq(_CALL, "Will")))


# --- counts, list entries and calculations on either side of a comparison -------


@pytest.mark.parametrize(
    "namespace, expr",
    [
        ("Family", "len([c for c in child_ref_list if c.frel.value == ChildRefType.BIRTH]) == len(children)"),
        ("Family", "2 < len(children)"),
        ("Person", "len(attribute_list) == len(tag_list)"),
        ("Person", "len(events) > len([c for c in citations if c.confidence >= Citation.CONF_HIGH]) + 1"),
        ("Person", "'Farmer' == [a.value for a in attribute_list if a.type.value == AttributeType.OCCUPATION][0]"),
        ("Person", "birth.date.dateval[2] < [n.date.dateval[2] for n in alternate_names][0]"),
    ],
)
def test_computed_values_compare_on_either_side(namespace, expr):
    parse_expr(namespace, expr)


@pytest.mark.parametrize(
    "expr, message",
    [
        ("len(children) > mother.surname", "can't compare a number with a text field"),
        ("mother.surname == len(children)", "can't compare a number with a text field"),
        ("len(children) == private", "can't compare a number with a True/False field"),
        ("1 < 2", "on at least one side"),
    ],
)
def test_number_vs_text_field_still_rejected(expr, message):
    with pytest.raises(QueryLangError, match=re.escape(message)):
        compile_expr("Family", expr)


# --- attribute_list['X'] ------------------------------------------------------


def test_attribute_lookup_is_the_long_form():
    """`attribute_list['X']` compiles to exactly what the comprehension it
    stands for does, so every later step treats it the same."""
    from gramps_object_query_language.query import PERSON
    from gramps_object_query_language.query_lang import parse_expr_for_spec, parse_select_entry

    short, _ = parse_select_entry(PERSON, "attribute_list['Hair color'].value")
    long, _ = parse_select_entry(PERSON, "[a for a in attribute_list if a.type.string == 'Hair color'][0].value")
    assert short == long
    # A built-in name also matches its number (Gramps stores built-ins
    # with an empty name).
    short = parse_expr_for_spec(PERSON, "attribute_list['Nickname'].value == 'Kalle'")
    long = parse_expr_for_spec(
        PERSON,
        "[a for a in attribute_list if a.type.string == 'Nickname'"
        " or a.type.value == AttributeType.NICKNAME][0].value == 'Kalle'",
    )
    assert short == long


def test_attribute_lookup_custom_is_not_a_builtin():
    """`Custom` is every custom value's stored number, so the name 'Custom'
    must not match by number (it would match every custom attribute)."""
    from gramps_object_query_language.query import PERSON
    from gramps_object_query_language.query_lang import parse_expr_for_spec

    short = parse_expr_for_spec(PERSON, "attribute_list['Custom'] != None")
    long = parse_expr_for_spec(PERSON, "[a for a in attribute_list if a.type.string == 'Custom'][0] != None")
    assert short == long


@pytest.mark.parametrize(
    "entry, message",
    [
        ("primary_name['x']", "which works on attribute_list, event_refs, urls -- not on"),
        ("alternate_names['Birth Name'].surname", "which works on attribute_list, event_refs, urls -- not on"),
        ("len(event_ref_list['Primary'])", "which works on attribute_list, event_refs, urls -- not on"),
        ("any(e for e in alternate_names['x'])", "which works on attribute_list, event_refs, urls -- not on"),
    ],
)
def test_attribute_lookup_rejects(entry, message):
    from gramps_object_query_language.query import PERSON
    from gramps_object_query_language.query_lang import QueryLangError, parse_select_entry

    with pytest.raises(QueryLangError, match=message):
        parse_select_entry(PERSON, entry)


_OCCUPATION = "a.type.string == 'Occupation' or a.type.value == AttributeType.OCCUPATION"


@pytest.mark.parametrize(
    "short, long",
    [
        # Looped over: the entries of that type.
        (
            "any(a.value == 'Farmer' for a in attribute_list['Occupation'])",
            f"any(a.value == 'Farmer' for a in attribute_list if {_OCCUPATION})",
        ),
        (
            "any(a for a in attribute_list['Occupation'] if a.value == 'Farmer')",
            f"any(a for a in attribute_list if ({_OCCUPATION}) and a.value == 'Farmer')",
        ),
        (
            "len([a for a in attribute_list['Occupation'] if a.private == True]) > 1",
            f"len([a for a in attribute_list if ({_OCCUPATION}) and a.private == True]) > 1",
        ),
        (
            "len([a.value for a in attribute_list['Occupation']]) > 1",
            f"len([a.value for a in attribute_list if {_OCCUPATION}]) > 1",
        ),
        (
            "len(distinct([a.value for a in attribute_list['Occupation']])) > 1",
            f"len(distinct([a.value for a in attribute_list if {_OCCUPATION}])) > 1",
        ),
        (
            "[a.value for a in attribute_list['Occupation']][1] == 'Miller'",
            f"[a.value for a in attribute_list if {_OCCUPATION}][1] == 'Miller'",
        ),
        (
            "any(any(a.value == 'x' for a in e.attribute_list['Occupation']) for e in events)",
            f"any(any(a.value == 'x' for a in e.attribute_list if {_OCCUPATION}) for e in events)",
        ),
        # Counted or tested whole, one argument and two.
        (
            "len(attribute_list['Occupation']) > 1",
            f"len([a for a in attribute_list if {_OCCUPATION}]) > 1",
        ),
        (
            "any(attribute_list['Occupation'])",
            f"any(a for a in attribute_list if {_OCCUPATION})",
        ),
        (
            "len(attribute_list['Occupation'], value == 'Farmer') > 0",
            f"len([a for a in attribute_list if ({_OCCUPATION}) and a.value == 'Farmer']) > 0",
        ),
        (
            "any(attribute_list['Occupation'], value == 'Farmer')",
            f"any(a for a in attribute_list if ({_OCCUPATION}) and a.value == 'Farmer')",
        ),
        # urls: by type too.
        (
            "urls['Web Home'].path == 'x'",
            "[u for u in urls if u.type.string == 'Web Home' or u.type.value == UrlType.WEB_HOME][0].path == 'x'",
        ),
        (
            "len(urls['Blog']) > 0",
            "len([u for u in urls if u.type.string == 'Blog']) > 0",
        ),
        (
            'any(u.path == "x" for u in urls["E-mail"])',
            "any(u.path == 'x' for u in urls if u.type.string == 'E-mail' or u.type.value == UrlType.EMAIL)",
        ),
    ],
)
def test_entries_of_a_type_are_the_long_form(short, long):
    """`list['Kind']` looped over, counted or tested is the entries of that
    kind: each spelling compiles to its long form."""
    from gramps_object_query_language.query import PERSON
    from gramps_object_query_language.query_lang import parse_expr_for_spec

    assert parse_expr_for_spec(PERSON, short) == parse_expr_for_spec(PERSON, long)


def test_entries_of_a_type_on_other_records():
    """`urls` on Place and Repository, `attribute_list` on Source."""
    from gramps_object_query_language.query import PLACE, REPOSITORY, SOURCE
    from gramps_object_query_language.query_lang import parse_expr_for_spec

    for spec in (PLACE, REPOSITORY):
        assert parse_expr_for_spec(spec, "len(urls['Web Home']) > 0") == parse_expr_for_spec(
            spec, "len([u for u in urls if u.type.string == 'Web Home' or u.type.value == UrlType.WEB_HOME]) > 0"
        )
    assert parse_expr_for_spec(SOURCE, "any(attribute_list['Film'])") == parse_expr_for_spec(
        SOURCE, "any(a for a in attribute_list if a.type.string == 'Film')"
    )


@pytest.mark.parametrize(
    "short, long",
    [
        (
            "parent_families[0].father.attribute_list['X'].value",
            "[a for a in parent_families[0].father.attribute_list if a.type.string == 'X'][0].value",
        ),
        (
            "any(f.father.attribute_list['X'].value == 'y' for f in parent_families)",
            "any([a for a in f.father.attribute_list if a.type.string == 'X'][0].value == 'y'"
            " for f in parent_families)",
        ),
    ],
)
def test_attribute_lookup_reaches_as_far_as_the_long_form(short, long):
    """The sugar is the long form, so it reaches exactly as far: a list
    several links away (`parent_families[0].father.attribute_list`), or off
    a loop variable and across a link (`f.father.attribute_list`)."""
    from gramps_object_query_language.query import PERSON
    from gramps_object_query_language.query_lang import parse_expr_for_spec

    def parsed(expr):
        return parse_expr_for_spec(PERSON, expr if expr.startswith("any(") else expr + " == 'y'")

    assert parsed(short) == parsed(long)


def test_type_name_compiles_to_value():
    from gramps.gen.lib import EventType

    from gramps_object_query_language.query import EVENT, Eq, JsonPath
    from gramps_object_query_language.query_lang import compile_expr_for_spec

    assert compile_expr_for_spec(EVENT, "type == 'Census'") == Eq(
        JsonPath(("type", "value")), EventType.CENSUS
    )
    # the same as writing the constant
    assert compile_expr_for_spec(EVENT, "type == 'Census'") == compile_expr_for_spec(
        EVENT, "type.value == EventType.CENSUS"
    )


def test_type_name_custom_uses_each_class_custom_number():
    from gramps.gen.lib import ChildRefType, FamilyRelType

    from gramps_object_query_language.query import FAMILY, And, Eq, JsonArrayExists, JsonPath
    from gramps_object_query_language.query_lang import compile_expr_for_spec

    assert FamilyRelType.CUSTOM == 4 and ChildRefType.CUSTOM == 7
    where = compile_expr_for_spec(FAMILY, "type == 'Handfasting'")
    assert isinstance(where, And) and list(where.exprs) == [
        Eq(JsonPath(("type", "value")), FamilyRelType.CUSTOM),
        Eq(JsonPath(("type", "string")), "Handfasting"),
    ]
    where = compile_expr_for_spec(FAMILY, "any(c.frel == 'Foster care' for c in child_ref_list)")
    assert isinstance(where, JsonArrayExists)
    assert where.condition.exprs[0].value == ChildRefType.CUSTOM


def test_type_name_from_where_json():
    """A raw `where` body (what gramps-web-api passes to
    `where_list_to_ast`) gets the same rewrite, plain-string column too."""
    from gramps.gen.lib import EventType

    from gramps_object_query_language.query import EVENT, Eq, In, JsonPath
    from gramps_object_query_language.query_lang import where_list_to_ast

    assert where_list_to_ast(
        [{"column": {"json_path": ["type"]}, "op": "eq", "value": "Census"}], EVENT
    ) == Eq(JsonPath(("type", "value")), EventType.CENSUS)
    assert where_list_to_ast(
        [{"column": "type", "op": "in", "value": ["Birth", "Death"]}], EVENT
    ) == In(JsonPath(("type", "value")), [EventType.BIRTH, EventType.DEATH])


def test_type_name_errors():
    from gramps_object_query_language.query import EVENT, QueryError
    from gramps_object_query_language.query_lang import compile_expr_for_spec

    with pytest.raises(QueryError, match="cannot compare a EventType with 1.5"):
        compile_expr_for_spec(EVENT, "type == 1.5")
    with pytest.raises(QueryError, match="cannot compare a EventType with True"):
        compile_expr_for_spec(EVENT, "type in ['Birth', True]")


def test_type_name_leaves_other_shapes_alone():
    from gramps_object_query_language.query import EVENT, Eq, JsonPath
    from gramps_object_query_language.query_lang import compile_expr_for_spec

    # `is None` still tests the whole object; the fields themselves unchanged
    assert compile_expr_for_spec(EVENT, "type is None") == Eq(JsonPath(("type",)), None)
    assert compile_expr_for_spec(EVENT, "type.string == 'Tax list'") == Eq(
        JsonPath(("type", "string")), "Tax list"
    )


# --- event_refs and referrer ---------------------------------------------------

_PRIMARY = "r.role.string == 'Primary' or r.role.value == EventRoleType.PRIMARY"


@pytest.mark.parametrize(
    "short, long",
    [
        ("any(event_refs['Primary'])", f"any(r for r in event_refs if {_PRIMARY})"),
        ("any(event_refs['Primary'])", "exists(event_refs, role.string == 'Primary' or role.value == EventRoleType.PRIMARY)"),
        ("len(event_refs['Primary']) > 1", f"len([r for r in event_refs if {_PRIMARY}]) > 1"),
        ("len(event_refs['Primary']) > 1", "count(event_refs, role.string == 'Primary' or role.value == EventRoleType.PRIMARY) > 1"),
        (
            "any(event_refs['Primary'], referrer.gramps_id == 'I1')",
            f"any(r for r in event_refs if ({_PRIMARY}) and r.referrer.gramps_id == 'I1')",
        ),
        (
            "len(event_refs['Primary'], referrer.gramps_id == 'I1') > 0",
            f"len([r for r in event_refs if ({_PRIMARY}) and r.referrer.gramps_id == 'I1']) > 0",
        ),
        (
            "any(r.referrer.gramps_id == 'I1' for r in event_refs['Primary'])",
            f"any(r.referrer.gramps_id == 'I1' for r in event_refs if {_PRIMARY})",
        ),
        (
            "event_refs['Primary'].referrer.gramps_id == 'I1'",
            f"[r for r in event_refs if {_PRIMARY}][0].referrer.gramps_id == 'I1'",
        ),
        (
            "event_refs['Primary'].referrer.gramps_id == 'I1'",
            f"[r.referrer.gramps_id for r in event_refs if {_PRIMARY}][0] == 'I1'",
        ),
        (
            "len(distinct([r.referrer.gramps_id for r in event_refs['Primary']])) > 1",
            f"len(distinct([r.referrer.gramps_id for r in event_refs if {_PRIMARY}])) > 1",
        ),
    ],
)
def test_event_refs_spellings(short, long):
    """Every spelling of "the Primary links" compiles to its long form."""
    from gramps_object_query_language.query import EVENT
    from gramps_object_query_language.query_lang import parse_expr_for_spec

    assert parse_expr_for_spec(EVENT, short) == parse_expr_for_spec(EVENT, long)


def test_referrer_resolves_per_type():
    """A path is resolved on Person and Family each; where a type doesn't
    have it, that type gives no value rather than an error."""
    from gramps_object_query_language.query import EVENT, FAMILY, PERSON, Referrer
    from gramps_object_query_language.query_lang import parse_select_entry

    ref, _ = parse_select_entry(EVENT, "event_refs['Primary'].referrer.primary_name.first_name")
    assert isinstance(ref.field, Referrer)
    assert ref.field.field_for(PERSON.table) is not None
    assert ref.field.field_for(FAMILY.table) is None
    ref, _ = parse_select_entry(EVENT, "event_refs['Family'].referrer.father.gramps_id")
    assert ref.field.field_for(PERSON.table) is None
    assert ref.field.field_for(FAMILY.table) is not None


@pytest.mark.parametrize(
    "namespace, expr, message",
    [
        ("Event", "any(r.referrer.nosuch == 'x' for r in event_refs)", "isn't a field of a Person or Family"),
        # child_refs' referrer is always a Family.
        ("Person", "any(r.referrer.primary_name.first_name == 'x' for r in child_refs)", "unknown field 'primary_name' on Family"),
        # Only inside a link's condition.
        ("Person", "referrer.gramps_id == 'x'", "unknown field 'referrer'"),
        ("Person", "[r for r in child_refs][0].frel.value == 1", "can't take one entry of 'child_refs'"),
        ("Family", "any(event_refs)", "unknown"),
    ],
)
def test_referrer_rejects(namespace, expr, message):
    from gramps_object_query_language.query_lang import compile_expr

    with pytest.raises((QueryLangError, QueryError), match=message):
        compile_expr(namespace, expr)


# --- backlinks['Person'] -------------------------------------------------------


@pytest.mark.parametrize(
    "short, long",
    [
        ("any(backlinks['Person'])", "any(p for p in backlinks['Person'])"),
        ("any(backlinks['Person'])", "exists(backlinks['Person'])"),
        ('any(backlinks["Person"])', "any(backlinks['Person'])"),
        ("len(backlinks['Person']) > 1", "len([p for p in backlinks['Person']]) > 1"),
        ("len(backlinks['Person']) > 1", "count(backlinks['Person']) > 1"),
        ("any(backlinks['Person'], gender == 1)", "any(p.gender == 1 for p in backlinks['Person'])"),
        ("any(backlinks['Person'], gender == 1)", "any(p for p in backlinks['Person'] if p.gender == 1)"),
        ("len(backlinks['Person'], gender == 1) > 0", "len([p for p in backlinks['Person'] if p.gender == 1]) > 0"),
        ("backlinks['Person'].gramps_id == 'I1'", "[p for p in backlinks['Person']][0].gramps_id == 'I1'"),
        ("backlinks['Person'].gramps_id == 'I1'", "[p.gramps_id for p in backlinks['Person']][0] == 'I1'"),
        ("backlinks['Person'][2].gramps_id == 'I1'", "[p for p in backlinks['Person']][2].gramps_id == 'I1'"),
        (
            "len(distinct([p.gender for p in backlinks['Person']])) > 1",
            "len(distinct([q.gender for q in backlinks['Person']])) > 1",
        ),
    ],
)
def test_typed_backlinks_spellings(short, long):
    from gramps_object_query_language.query import NOTE
    from gramps_object_query_language.query_lang import parse_expr_for_spec

    assert parse_expr_for_spec(NOTE, short) == parse_expr_for_spec(NOTE, long)


@pytest.mark.parametrize(
    "expr, message",
    [
        ("any(backlinks['Persn'])", r"'Persn' isn't a kind of record \(known: Citation, Event"),
        ("backlinks['Persn'].gramps_id == 'x'", "'Persn' isn't a kind of record"),
        ("any(p.nosuch == 1 for p in backlinks['Person'])", "unknown field 'nosuch' on Person"),
    ],
)
def test_typed_backlinks_rejects(expr, message):
    from gramps_object_query_language.query_lang import compile_expr

    with pytest.raises((QueryLangError, QueryError), match=message):
        compile_expr("Note", expr)


def test_untyped_backlinks_unchanged():
    """Plain `backlinks` still only knows `_class`: same wire form as before."""
    from gramps_object_query_language.query import NOTE
    from gramps_object_query_language.query_lang import parse_expr_for_spec

    assert parse_expr_for_spec(NOTE, "any(b._class == 'Person' for b in backlinks)") == [
        {"exists": {"relationship": "backlinks", "where": [{"column": "_class", "op": "eq", "value": "Person"}]}}
    ]


@pytest.mark.parametrize(
    "expr",
    [
        # Without the check, f.gramps_id became the *child's* gramps_id.
        "any(any(f.gramps_id == 'F0001' for c in f.children) for f in parent_families)",
        "any(any(c.gender == 1 for c in f.children if f.private == True) for f in parent_families)",
        "any(len([c for c in f.children if f.private == True]) > 1 for f in parent_families)",
        "any(len([c.handle for c in f.children if f.private == True]) > 1 for f in parent_families)",
        "any(len(distinct([c.surname for c in f.children if f.private == True])) > 1 for f in parent_families)",
        "any([c for c in f.children if f.private == True][0].gender == 1 for f in parent_families)",
        "any(exists(children, f.private == True) for f in parent_families)",
        "len([f for f in parent_families if any(f.private == True for c in f.children)]) > 0",
    ],
)
def test_outer_loop_variable_in_inner_condition_rejected(expr):
    with pytest.raises(QueryLangError, match="inner loop's condition"):
        parse_expr("person", expr)


def test_outer_loop_variable_in_own_condition_still_allowed():
    sugar = parse_expr(
        "person",
        "any(f.private == True and any(c.gender == 1 for c in f.children) for f in parent_families)",
    )
    plain = parse_expr(
        "person", "exists(parent_families, private == True and exists(children, gender == 1))"
    )
    assert sugar == plain


@pytest.mark.parametrize(
    "multi, nested",
    [
        (
            "any(c.gender == 1 for f in parent_families for c in f.children)",
            "any(any(c.gender == 1 for c in f.children) for f in parent_families)",
        ),
        (
            "any(c for f in parent_families for c in f.children if c.gender == 1)",
            "any(any(c for c in f.children if c.gender == 1) for f in parent_families)",
        ),
        (
            "any(c.gender == 1 for f in parent_families if f.private == True for c in f.children)",
            "any(any(c.gender == 1 for c in f.children) for f in parent_families if f.private == True)",
        ),
        (
            "any(c for f in parent_families if f.private == True for c in f.children if c.gender == 1)",
            "any(any(c.gender == 1 for c in f.children) and f.private == True for f in parent_families)",
        ),
        (
            "any(e.type.value == 12 for f in parent_families for c in f.children for e in c.events)",
            "any(any(any(e.type.value == 12 for e in c.events) for c in f.children) for f in parent_families)",
        ),
        (
            "any(a.value == 'x' for f in parent_families for a in f.attribute_list)",
            "any(any(a.value == 'x' for a in f.attribute_list) for f in parent_families)",
        ),
        (
            "any(c.gender == 1 for c in parent_families for c in c.children)",
            "any(any(c.gender == 1 for c in c.children) for c in parent_families)",
        ),
    ],
)
def test_any_multiple_for_matches_nested_any(multi, nested):
    assert parse_expr("person", multi) == parse_expr("person", nested)


@pytest.mark.parametrize(
    "expr, message",
    [
        ("any(c.gender == 1 for f in parent_families for c in children)", "loop variable just before it"),
        ("any(c.gender == 1 for f in parent_families for c in f.father.events)", "through a relationship hop"),
        ("any(c.gender == 1 for f in parent_families for c in f.children if f.private == True)", "inner loop's condition"),
    ],
)
def test_any_multiple_for_rejected(expr, message):
    with pytest.raises(QueryLangError, match=message):
        parse_expr("person", expr)


@pytest.mark.parametrize(
    "expr, message",
    [
        ("len([c for f in parent_families for c in children]) > 1", "loop variable just before it"),
        ("len([c for f in parent_families for c in f.children if f.private == True]) > 1",
         "later 'for''s condition"),
        ("len([f for f in parent_families for c in f.children]) > 1", "collects the loop variable"),
        ("len([c.handle for f in parent_families for c in f.children if c.gender == 1][0]) > 1",
         "more than one 'for'"),
        ("[c for f in parent_families for c in f.children][0].gender == 1", "more than one 'for'"),
        ("len([a for f in parent_families for a in f.attribute_list]) > 1",
         "each goes over a collection"),
        ("len([b for a in attribute_list for b in a.citations]) > 1", "each goes over a collection"),
        ("len([r for f in parent_families for r in f.backlinks]) > 1", "each goes over a collection"),
        ("len([r for f in families for r in f.child_refs]) > 1", "each goes over a collection"),
        ("len([c for f in father.families for c in f.children]) > 1", "collection of the record"),
        ("len(distinct([c for f in parent_families for c in f.children])) > 1", "needs a field"),
        ("distinct([c.handle for f in parent_families for c in f.children]) == 1",
         "can only be counted"),
    ],
)
def test_len_multiple_for_rejected(expr, message):
    with pytest.raises(QueryLangError, match=message):
        parse_expr("person", expr)


def test_siblings_used_as_a_field_rejected_without_stored_list_hint():
    from gramps_object_query_language.query_lang import compile_expr

    with pytest.raises(Exception, match="collection of Person records") as info:
        compile_expr("Person", "siblings.gender == 1")
    assert "parent_family_list" not in str(info.value)


def test_siblings_only_on_person():
    from gramps_object_query_language.query_lang import compile_expr

    with pytest.raises(Exception, match="siblings"):
        compile_expr("Family", "len(siblings) > 0")


@pytest.mark.parametrize(
    "namespace, nested, flat",
    [
        (
            "family",
            "any(x.gender == 1 for x in [y for y in children])",
            "any(y.gender == 1 for y in children)",
        ),
        (
            "family",
            "any(x.gender == 1 for x in [y for y in children if y.private == False])",
            "any(y.gender == 1 for y in children if y.private == False)",
        ),
        (
            "family",
            "any(x for x in [y for y in children if y.gender == 1] if x.private == False)",
            "any(y for y in children if y.gender == 1 if y.private == False)",
        ),
        (
            "family",
            "len([x for x in [y for y in children if y.gender == 1]]) > 1",
            "len([y for y in children if y.gender == 1]) > 1",
        ),
        (
            "family",
            "len([x.surname for x in [y for y in children if y.gender == 1]]) > 1",
            "len([y.surname for y in children if y.gender == 1]) > 1",
        ),
        (
            "family",
            "len(distinct([x.surname for x in [y for y in children if y.gender == 1]])) > 1",
            "len(distinct([y.surname for y in children if y.gender == 1])) > 1",
        ),
        (
            "family",
            "[x for x in [y for y in children if y.gender == 1]][0].surname == 'Smith'",
            "[y for y in children if y.gender == 1][0].surname == 'Smith'",
        ),
        (
            "family",
            "any(x.gender == 1 for x in [y for y in [z for z in children if z.private == False]])",
            "any(z.gender == 1 for z in children if z.private == False)",
        ),
        (
            "family",
            "any(x.gender == 1 for x in [x for x in children])",
            "any(x.gender == 1 for x in children)",
        ),
        (
            "person",
            "len([x for x in [c for f in parent_families for c in f.children]]) > 1",
            "len([c for f in parent_families for c in f.children]) > 1",
        ),
        (
            "person",
            "any(c.gender == 1 for f in parent_families for c in [k for k in f.children if k.private == False])",
            "any(c.gender == 1 for f in parent_families for c in f.children if c.private == False)",
        ),
        (
            "person",
            "any(any(x.gender == 1 for x in [y for y in f.children]) for f in parent_families)",
            "any(any(y.gender == 1 for y in f.children) for f in parent_families)",
        ),
        (
            "person",
            "any(c for f in parent_families for c in [f for f in f.children])",
            "any(c for f in parent_families for c in f.children)",
        ),
    ],
)
def test_loop_over_a_list_comprehension_matches_flat_form(namespace, nested, flat):
    assert parse_expr(namespace, nested) == parse_expr(namespace, flat)


@pytest.mark.parametrize(
    "expr, message",
    [
        ("any(x.surname == 'A' for x in [y.father for y in parent_families])", "collect its own loop variable"),
        ("any(x for x in [1 for y in parent_families])", "collect its own loop variable"),
        ("any(x for x in [f for f in parent_families for c in f.children])", "collect its own loop variable"),
        ("any(x for x in [y for y in children if y.handle == x.handle])", "different loop variable names"),
        (
            "any(c for f in parent_families for c in [k for f in parent_families for k in f.children])",
            "different loop variable names",
        ),
    ],
)
def test_loop_over_a_list_comprehension_rejected(expr, message):
    with pytest.raises(QueryLangError, match=message):
        parse_expr("person", expr)
