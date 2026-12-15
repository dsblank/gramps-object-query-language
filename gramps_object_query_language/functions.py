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

"""Functions a caller supplies to a query: `ancestors(gramps_id='I0001')`.

GOQL knows nothing about what such a function computes and never sees the
database. The caller declares each one -- the kind of record it starts
from, its other parameters, the kind of record whose handles it returns --
and passes the declarations as `functions=` beside `env=`. Before
translation, each call is checked against its declaration, run once, and
replaced by the list of handles it returned, exactly as `Env.NAME` is
replaced by its value. So a call works wherever a list after `in` works:

    handle in ancestors(gramps_id='I0001')
    father in descendants(handle=Env.HOME_PERSON, generations=4)
    any(e.place in enclosed_by(gramps_id='P0042') for e in events)

The starting record is always named, by `gramps_id=` or by `handle=`, and
so every other argument is named too (Python puts named arguments last).
An argument is a value written in the query or an `Env` value, never read
from each record: the call runs once, before the query does.

Privacy is the caller's job, since GOQL can't look inside the function.
A function must read through the same (proxy) database the query runs
against, stop at records the user can't see rather than walk through
them, answer an empty list for a starting record that is missing or
hidden alike, and return handles only -- of records that exist, which
GOQL relies on to compare a link as stored (`father_handle`) rather than
look it up: see `query.stored_handle_ref`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional, Tuple

from .query_lang import _REQUIRED, QueryLangError, check_function_declaration

__all__ = ["REQUIRED", "Param", "QueryFunction", "QueryFunctionError"]


#: A `Param` default meaning the argument must be given.
REQUIRED: Any = _REQUIRED


@dataclass(frozen=True)
class Param:
    """One named argument of a `QueryFunction`, besides `gramps_id`/`handle`."""

    name: str
    #: `str`, `int` or `bool`.
    type: type
    default: Any = REQUIRED
    #: Bounds for an `int`, inclusive.
    min: Optional[int] = None
    max: Optional[int] = None

    def __post_init__(self) -> None:
        if self.type not in (str, int, bool):
            raise ValueError(f"Param {self.name!r}: type must be str, int or bool, not {self.type!r}")
        if self.name in ("gramps_id", "handle"):
            raise ValueError(f"Param {self.name!r}: gramps_id and handle name the starting record")
        if not self.name.isidentifier() or self.name.startswith("_"):
            raise ValueError(f"Param {self.name!r}: not a plain name")


@dataclass(frozen=True)
class QueryFunction:
    """A function a query can call, as `name(gramps_id=..., ...)`.

    `call` gets exactly one of `gramps_id=` or `handle=` (a string, or a
    tuple of them when `max_start` is above 1), plus
    every `Param` by name with its default filled in, and returns the
    handles of the `returns` records it found. Looking the starting record
    up is its job, through the database the query runs against.
    """

    #: What the query writes: `ancestors`.
    name: str
    #: The kind of record `gramps_id=`/`handle=` name: `"Person"`.
    start: str
    #: Its other arguments.
    params: Tuple[Param, ...]
    #: The kind of record whose handles it returns: `"Person"`.
    returns: str
    call: Callable[..., Iterable[str]] = field(compare=False)
    #: One line, shown by completion.
    help: str = ""
    #: How many starting records one call may name. With 1 (the default)
    #: `gramps_id=`/`handle=` is one string, and `call` gets a string. Above
    #: 1 they may also be a list (`gramps_id=['I0001', 'I0002']`,
    #: `handle=Env.PEOPLE`), and `call` always gets a tuple of the distinct
    #: values, sorted -- one value is a tuple of one -- so the function can
    #: walk from all of them at once instead of once per call. A list
    #: longer than this is the query writer's error, which bounds what one
    #: call can ask of the database.
    max_start: int = 1

    def __post_init__(self) -> None:
        check_function_declaration(self)


class QueryFunctionError(QueryLangError):
    """Raised by a `QueryFunction`'s `call` for a problem the query writer
    can fix (it reached too many people). Its message reaches them as is."""
