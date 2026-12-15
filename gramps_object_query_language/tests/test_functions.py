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

"""Caller-supplied functions (functions.py): declaring them, checking a
call's arguments, and what a call becomes. That their answers match on
SQLite, PostgreSQL and the evaluator is in test_evaluator.py."""

import pytest

from gramps_object_query_language.functions import REQUIRED, Param, QueryFunction, QueryFunctionError
from gramps_object_query_language.query import FAMILY, In
from gramps_object_query_language.query_lang import (
    QueryLangError,
    compile_expr,
    parse_expr,
    parse_order_by,
    parse_select,
)


class Recorder:
    """A function's `call` that records how it was called."""

    def __init__(self, answer=("h1", "h2")):
        self.answer = list(answer)
        self.calls = []

    def __call__(self, **arguments):
        self.calls.append(arguments)
        if arguments.get("gramps_id") == "TOO-MANY":
            raise QueryFunctionError("ancestors() reached more than 10,000 people; give fewer generations")
        return self.answer


def _ancestors(call=None):
    return QueryFunction(
        "ancestors",
        "Person",
        (Param("generations", int, 15, min=1, max=15), Param("blood_only", bool, False)),
        "Person",
        call or Recorder(),
        "People above, by generations",
    )


def _within(call=None):
    return QueryFunction("within", "Place", (), "Place", call or Recorder(["p1"]))


def _where(namespace, expr, functions, env=None):
    return compile_expr(namespace, expr, env, functions)[1]


# --- what a call becomes ---------------------------------------------------


def test_a_call_becomes_the_list_it_returns():
    assert repr(_where("Person", "handle in ancestors(gramps_id='I0001')", [_ancestors()])) == repr(
        In("handle", ["h1", "h2"])
    )


@pytest.mark.parametrize(
    "namespace, written, stored",
    [
        # the record's own handle, and loops: as written
        ("Person", "handle in {}", None),
        ("Person", "handle not in {}", None),
        ("Person", "not handle in {}", None),
        ("Family", "father_handle in {}", None),
        ("Family", "any(c in {} for c in children)", None),
        ("Family", "any(c.handle in {} for c in children)", None),
        ("Family", "any(r.ref in {} for r in child_ref_list)", None),
        ("Family", "len([c for c in children if c in {}]) > 0", None),
        # a link, with `in` and no `not`: its stored handle
        ("Family", "father in {}", "father_handle in {}"),
        ("Family", "father.handle in {}", "father_handle in {}"),
        ("Family", "mother in {}", "mother_handle in {}"),
        ("Family", "children[0] in {}", "child_ref_list[0].ref in {}"),
        ("Person", "parent_families[0] in {}", "parent_family_list[0] in {}"),
        ("Person", "parent_families[0].father in {}", "parent_families[0].father_handle in {}"),
        ("Person", "any(f.father in {} for f in parent_families)", "any(f.father_handle in {} for f in parent_families)"),
        ("Person", "not any(f.father in {} for f in parent_families)", "not any(f.father_handle in {} for f in parent_families)"),
        (
            "Family",
            "father in {} or gramps_id == 'F0001'",
            "father_handle in {} or gramps_id == 'F0001'",
        ),
        # under a `not`, a link to a missing record differs: as written
        ("Family", "father not in {}", None),
        ("Family", "not father in {}", None),
        ("Family", "not (father in {} and gramps_id == 'F0001')", None),
        ("Person", "any(not f.father in {} for f in parent_families)", None),
    ],
)
def test_the_same_as_writing_the_list(namespace, written, stored):
    """`x in f(...)` is `x in [...its answer...]`, except that a link (with
    `in`, no `not`) is compared as stored -- see `query.stored_handle_ref`."""
    families_of = QueryFunction("families_of", "Person", (), "Family", Recorder())
    call = "families_of" if "parent_families[0] in" in written else "ancestors"
    called = _where(namespace, written.format(f"{call}(gramps_id='I0001')"), [_ancestors(), families_of])
    listed = _where(namespace, (stored or written).format("['h1', 'h2']"), ())
    assert repr(called) == repr(listed)


def test_every_argument_reaches_the_call_with_defaults_filled_in():
    call = Recorder()
    functions = [_ancestors(call)]
    _where("Person", "handle in ancestors(gramps_id='I0001')", functions)
    _where("Person", "handle in ancestors(handle='abc', generations=4, blood_only=True)", functions)
    assert call.calls == [
        {"gramps_id": "I0001", "generations": 15, "blood_only": False},
        {"handle": "abc", "generations": 4, "blood_only": True},
    ]


def test_arguments_from_env():
    call = Recorder()
    _where(
        "Person",
        "handle in ancestors(handle=Env.HOME, generations=Env.DEPTH)",
        [_ancestors(call)],
        {"HOME": "home-handle", "DEPTH": 3},
    )
    assert call.calls == [{"handle": "home-handle", "generations": 3, "blood_only": False}]


def test_the_same_call_runs_once_per_parse():
    call = Recorder()
    functions = [_ancestors(call)]
    _where(
        "Family",
        "father in ancestors(gramps_id='I0001') or any(c in ancestors(gramps_id='I0001') for c in children)"
        " or mother in ancestors(gramps_id='I0001', generations=15)",
        functions,
    )
    assert len(call.calls) == 1
    _where("Family", "father in ancestors(gramps_id='I0001')", functions)
    assert len(call.calls) == 2


# --- several starting records: max_start ----------------------------------


def _several(call=None, max_start=3):
    return QueryFunction(
        "ancestors",
        "Person",
        (Param("generations", int, None, min=1),),
        "Person",
        call or Recorder(),
        "People above",
        max_start=max_start,
    )


def test_a_list_reaches_the_call_as_one_sorted_tuple_without_repeats():
    call = Recorder()
    _where("Person", "handle in ancestors(gramps_id=['I0002', 'I0001', 'I0002'])", [_several(call)])
    assert call.calls == [{"gramps_id": ("I0001", "I0002"), "generations": None}]


def test_one_value_reaches_such_a_function_as_a_tuple_of_one():
    call = Recorder()
    _where("Person", "handle in ancestors(gramps_id='I0001')", [_several(call)])
    assert call.calls == [{"gramps_id": ("I0001",), "generations": None}]


def test_the_same_people_in_another_order_are_one_call():
    call = Recorder()
    _where(
        "Person",
        "handle in ancestors(gramps_id=['I0001', 'I0002']) or handle in ancestors(gramps_id=['I0002', 'I0001'])",
        [_several(call)],
    )
    assert len(call.calls) == 1


def test_a_list_from_env():
    call = Recorder()
    _where("Person", "handle in ancestors(handle=Env.PEOPLE)", [_several(call)], {"PEOPLE": ["b", "a"]})
    assert call.calls == [{"handle": ("a", "b"), "generations": None}]


def test_an_empty_env_list_matches_nothing_without_calling():
    call = Recorder()
    where = _where("Person", "handle in ancestors(handle=Env.PEOPLE)", [_several(call)], {"PEOPLE": []})
    assert call.calls == []
    assert repr(where) == repr(In("handle", []))


def test_the_list_is_the_same_as_or_of_its_answers_written_out():
    called = _where("Person", "handle in ancestors(gramps_id=['I0001', 'I0002'])", [_several()])
    assert repr(called) == repr(_where("Person", "handle in ['h1', 'h2']", ()))


@pytest.mark.parametrize(
    "expr, message",
    [
        ("handle in ancestors(gramps_id=[])", r"gramps_id=\[\] names no person; e.g. gramps_id=\['I0001', 'I0002'\]"),
        ("handle in ancestors(gramps_id=['I0001', 4])", r"is text or a list of text, e.g. gramps_id=\['I0001', 'I0002'\]"),
        ("handle in ancestors(gramps_id=['I0001', gramps_id])", r"is text or a list of text"),
        (
            "handle in ancestors(gramps_id=['I0001', 'I0002', 'I0003', 'I0004'])",
            r"ancestors\(\) starts from at most 3 people at once; gramps_id names 4",
        ),
        ("handle in ancestors(gramps_id=4)", r"is text, e.g. gramps_id='I0001', or a list, e.g. gramps_id=\['I0001', 'I0002'\]"),
    ],
)
def test_list_errors_say_what_to_write(expr, message):
    with pytest.raises(QueryLangError, match=message):
        _where("Person", expr, [_several()])


def test_repeats_dont_count_toward_max_start():
    call = Recorder()
    _where("Person", "handle in ancestors(gramps_id=['I0001', 'I0002', 'I0003', 'I0001'])", [_several(call)])
    assert call.calls[0]["gramps_id"] == ("I0001", "I0002", "I0003")


@pytest.mark.parametrize(
    "expr, env",
    [
        ("handle in ancestors(gramps_id=['I0001', 'I0002'])", None),
        ("handle in ancestors(handle=Env.PEOPLE)", {"PEOPLE": ["a", "b"]}),
    ],
)
def test_a_function_of_one_start_still_refuses_a_list(expr, env):
    with pytest.raises(QueryLangError, match="is one value, not a list"):
        _where("Person", expr, [_ancestors()], env)


@pytest.mark.parametrize("max_start", [0, -1, True, 2.5, "3"])
def test_max_start_must_be_a_whole_number_at_least_one(max_start):
    with pytest.raises(ValueError, match="max_start must be a whole number, at least 1"):
        _several(max_start=max_start)


def test_an_empty_answer_matches_nothing():
    assert repr(_where("Person", "handle in ancestors(gramps_id='I0001')", [_ancestors(Recorder([]))])) == repr(
        In("handle", [])
    )


def test_without_functions_nothing_changes():
    with pytest.raises(QueryLangError, match="ancestors\\(\\) isn't a GOQL function"):
        parse_expr("Person", "handle in ancestors(gramps_id='I0001')")


def test_in_select_and_order_by():
    functions = [_ancestors()]
    entry = "len([c for c in children if c in ancestors(gramps_id='I0001')])"
    listed = "len([c for c in children if c in ['h1', 'h2']])"
    [(selected, key)] = parse_select(FAMILY, [entry], None, functions)
    assert key == entry
    assert repr(selected) == repr(parse_select(FAMILY, [listed])[0][0])
    [ordered] = parse_order_by(FAMILY, [entry], None, functions)
    assert repr(ordered) == repr(parse_order_by(FAMILY, [listed])[0])


def test_a_function_error_reaches_the_query_writer_unchanged():
    with pytest.raises(QueryLangError) as raised:
        _where("Person", "handle in ancestors(gramps_id='TOO-MANY')", [_ancestors()])
    assert str(raised.value) == "ancestors() reached more than 10,000 people; give fewer generations"


# --- what the left side must be --------------------------------------------


@pytest.mark.parametrize(
    "namespace, expr",
    [
        ("Person", "birth.place in within(gramps_id='P0001')"),
        ("Event", "place in within(gramps_id='P0001')"),
        ("Family", "any(o.place in within(gramps_id='P0001') for o in lds_ord_list)"),
        ("Family", "child_ref_list[0].ref in ancestors(gramps_id='I0001')"),
        ("Person", "parent_families[0].father in ancestors(gramps_id='I0001')"),
        ("Person", "any(f.father in ancestors(gramps_id='I0001') for f in parent_families)"),
        ("Event", "any(r.referrer in ancestors(gramps_id='I0001') for r in event_refs)"),
    ],
)
def test_links_of_the_kind_returned_are_accepted(namespace, expr):
    _where(namespace, expr, [_ancestors(), _within()])


@pytest.mark.parametrize(
    "namespace, expr, message",
    [
        (
            "Person",
            "gramps_id in ancestors(gramps_id='I0001')",
            "ancestors() gives people's handles, and gramps_id isn't a handle -- compare a handle, "
            "e.g. handle in ancestors(gramps_id='I0001')",
        ),
        (
            "Person",
            "handle in within(gramps_id='P0001')",
            "within() gives places, and handle is a person's handle -- compare a link to a place",
        ),
        (
            "Person",
            "citation_list[0] in ancestors(gramps_id='I0001')",
            "ancestors() gives people, and citation_list[0] is a citation's handle -- compare a link to a person",
        ),
        (
            "Family",
            "any(r.ref in within(gramps_id='P0001') for r in child_ref_list)",
            "within() gives places, and r.ref is a person's handle -- compare a link to a place",
        ),
        (
            "Event",
            "any(r.referrer in within(gramps_id='P0001') for r in event_refs)",
            "within() gives places, and r.referrer is a family or person's handle -- compare a link to a place",
        ),
    ],
)
def test_the_left_side_must_hold_a_handle_of_the_kind_returned(namespace, expr, message):
    with pytest.raises(QueryLangError) as raised:
        _where(namespace, expr, [_ancestors(), _within()])
    assert str(raised.value) == message


# --- errors in a call --------------------------------------------------------


@pytest.mark.parametrize(
    "expr, message",
    [
        (
            "ancestors(gramps_id='I0001')",
            "ancestors() gives a list of people; use it with 'in', e.g. handle in ancestors(gramps_id='I0001')",
        ),
        (
            "handle == ancestors(gramps_id='I0001')",
            "ancestors() gives a list of people; use it with 'in', e.g. handle in ancestors(gramps_id='I0001')",
        ),
        (
            "any(x for x in ancestors(gramps_id='I0001'))",
            "ancestors() gives a list of people; use it with 'in', e.g. handle in ancestors(gramps_id='I0001')",
        ),
        (
            "len(ancestors(gramps_id='I0001')) > 2",
            "len(ancestors(gramps_id='I0001')) is one number for the whole query, not one for each record "
            "-- use ancestors(gramps_id='I0001') with 'in', e.g. handle in ancestors(gramps_id='I0001')",
        ),
        (
            "handle in ancestors('I0001')",
            "ancestors() takes its arguments by name, e.g. ancestors(gramps_id='I0001')",
        ),
        (
            "handle in ancestors()",
            "ancestors() needs a person: ancestors(gramps_id='I0001'), or ancestors(handle=...)",
        ),
        (
            "handle in ancestors(generations=4)",
            "ancestors() needs a person: ancestors(gramps_id='I0001'), or ancestors(handle=...)",
        ),
        (
            "handle in ancestors(gramps_id='I0001', handle='abc')",
            "ancestors() takes gramps_id or handle, not both",
        ),
        ("handle in ancestors(gramps_id=1)", "ancestors()'s gramps_id is text, e.g. gramps_id='I0001'"),
        (
            "handle in ancestors(gramps_id='I0001', generations=20)",
            "ancestors()'s generations is 1 to 15, got 20",
        ),
        (
            "handle in ancestors(gramps_id='I0001', generations=-1)",
            "ancestors()'s generations is 1 to 15, got -1",
        ),
        (
            "handle in ancestors(gramps_id='I0001', generations='4')",
            "ancestors()'s generations is a whole number, got '4'",
        ),
        (
            "handle in ancestors(gramps_id='I0001', blood_only=1)",
            "ancestors()'s blood_only is True or False, got 1",
        ),
        (
            "handle in ancestors(gramps_id='I0001', gens=4)",
            "ancestors() has no argument gens; did you mean generations? "
            "(takes: gramps_id or handle, generations, blood_only)",
        ),
        (
            "handle in ancestors(gramp_id='I0001')",
            "ancestors() has no argument gramp_id; did you mean gramps_id? "
            "(takes: gramps_id or handle, generations, blood_only)",
        ),
        (
            "handle in ancestors(handle=handle)",
            "ancestors()'s handle must be written out, e.g. handle=Env.HOME_PERSON, "
            "not taken from each record -- the call runs once, before the query",
        ),
        (
            "any(c in ancestors(handle=c.handle) for c in children)",
            "ancestors()'s handle must be written out, e.g. handle=Env.HOME_PERSON, "
            "not taken from each record -- the call runs once, before the query",
        ),
        (
            "handle in ancestors(handle=Env.BOOKMARKS)",
            "ancestors()'s handle is one value, not a list: Env.BOOKMARKS",
        ),
        ("handle in ancestor(gramps_id='I0001')", "unknown function ancestor(); did you mean ancestors()?"),
        (
            "handle in ancestors(**{'gramps_id': 'I0001'})",
            "ancestors() takes its arguments by name, e.g. ancestors(gramps_id='I0001')",
        ),
    ],
)
def test_call_errors_say_what_to_write(expr, message):
    with pytest.raises(QueryLangError) as raised:
        _where("Person", expr, [_ancestors()], {"BOOKMARKS": ["a", "b"]})
    assert str(raised.value) == message


def test_a_positional_argument_after_a_named_one_gets_a_hint():
    with pytest.raises(QueryLangError, match="write every argument by name, e.g. generations=4"):
        _where("Person", "handle in ancestors(gramps_id='I0001', 4)", [_ancestors()])


def test_a_named_argument_is_not_taken_for_a_single_equals():
    with pytest.raises(QueryLangError) as raised:
        _where("Person", "handle in ancestors(gramps_id='I0001'", [_ancestors()])
    assert "single =" not in str(raised.value)


# --- declarations -------------------------------------------------------------


def _declare(name="ancestors", start="Person", params=(), returns="Person"):
    return QueryFunction(name, start, params, returns, Recorder())


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"name": "len"}, "already a GOQL function name"),
        ({"name": "upper"}, "already a GOQL function name"),
        ({"name": "children"}, "already a field, link or list name"),
        ({"name": "surname"}, "already a field, link or list name"),
        ({"name": "Env"}, "already a field, link or list name"),
        ({"name": "_private"}, "not a plain name"),
        ({"name": "not"}, "not a plain name"),
        ({"start": "person"}, "start 'person' isn't a kind of record"),
        ({"returns": "Thing"}, "returns 'Thing' isn't a kind of record"),
        ({"start": "Tag"}, "a Tag has no gramps_id to start from"),
        ({"params": (Param("depth", int), Param("depth", int))}, "a parameter is declared twice"),
    ],
)
def test_declarations_that_would_be_ambiguous_are_refused(kwargs, message):
    with pytest.raises(ValueError, match=message):
        _declare(**kwargs)


@pytest.mark.parametrize("name", ["enclosed_by", "father", "mother", "birth", "death", "place", "source"])
def test_a_function_can_share_a_links_name(name):
    _declare(name=name)


def _enclosed_by():
    return QueryFunction("enclosed_by", "Place", (), "Place", Recorder(["p1", "p2"]))


@pytest.mark.parametrize(
    "namespace, written, listed",
    [
        # the call is the function
        ("Place", "handle in enclosed_by(gramps_id='P0001')", "handle in ['p1', 'p2']"),
        ("Place", "handle not in enclosed_by(gramps_id='P0001')", "handle not in ['p1', 'p2']"),
        ("Event", "place in enclosed_by(gramps_id='P0001')", "place in ['p1', 'p2']"),
        ("Place", "enclosed_by in enclosed_by(gramps_id='P0001')", "enclosed_by in ['p1', 'p2']"),
        (
            "Person",
            "any(e.place in enclosed_by(gramps_id='P0001') for e in events)",
            "any(e.place in ['p1', 'p2'] for e in events)",
        ),
        # the name alone is still the link
        ("Place", "enclosed_by == 'p1'", None),
        ("Place", "enclosed_by.title == 'Cook County'", None),
        ("Place", "enclosed_by.enclosed_by.title == 'Illinois'", None),
        ("Place", "enclosed_by is None", None),
        ("Event", "place.enclosed_by.title == 'Cook County'", None),
    ],
)
def test_a_function_named_like_a_link_leaves_the_link_alone(namespace, written, listed):
    called = _where(namespace, written, [_enclosed_by()])
    assert repr(called) == repr(_where(namespace, listed or written, ()))


@pytest.mark.parametrize(
    "namespace, written",
    [
        ("Place", "handle in enclosed_by"),
        ("Place", "handle not in enclosed_by"),
        ("Place", "'abc' in enclosed_by"),
        ("Place", "gramps_id == 'P1' or handle in enclosed_by"),
        ("Person", "any(e.handle in enclosed_by for e in events)"),
    ],
)
def test_in_a_function_named_like_a_link_needs_its_parentheses(namespace, written):
    with pytest.raises(QueryLangError, match=r"after `in`, enclosed_by needs its parentheses: "
                       r"enclosed_by\(gramps_id='P0001'\) is the function"):
        _where(namespace, written, [_enclosed_by()])


def test_without_the_function_in_the_link_is_unchanged():
    """No `enclosed_by` function: `handle in enclosed_by` is what it always
    was, a test of the link's text."""
    assert repr(_where("Place", "handle in enclosed_by", ())) == "Contains('enclosed_by', FlatColumnRef(name='handle'))"


@pytest.mark.parametrize(
    "args, message",
    [
        (("depth", float), "type must be str, int or bool"),
        (("gramps_id", str), "gramps_id and handle name the starting record"),
        (("handle", str), "gramps_id and handle name the starting record"),
        (("two words", str), "not a plain name"),
    ],
)
def test_params_that_cant_be_written_are_refused(args, message):
    with pytest.raises(ValueError, match=message):
        Param(*args)


def test_two_functions_with_one_name_are_refused():
    with pytest.raises(ValueError, match="two QueryFunctions are named 'ancestors'"):
        _where("Person", "handle in ancestors(gramps_id='I0001')", [_ancestors(), _ancestors()])


def test_a_required_param_must_be_given():
    function = QueryFunction("near", "Place", (Param("miles", int, REQUIRED),), "Place", Recorder())
    with pytest.raises(QueryLangError, match=r"near\(\) needs miles=\.\.\. \(takes: gramps_id or handle, miles\)"):
        _where("Event", "place in near(gramps_id='P0001')", [function])
    _where("Event", "place in near(gramps_id='P0001', miles=10)", [function])


def test_a_call_must_return_handles():
    function = QueryFunction("broken", "Person", (), "Person", lambda **arguments: [1, 2])
    with pytest.raises(TypeError, match=r"broken\(\) returned 1, not a handle"):
        _where("Person", "handle in broken(gramps_id='I0001')", [function])
