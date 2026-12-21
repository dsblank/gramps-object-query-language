# Roadmap

This is a running list of where `where_expr` currently draws its lines, and
what's been scoped out as a possible next step. It's a design/planning
document, not user-facing reference -- see
[`README-query-language.md`](README-query-language.md) and
[`docs/where_expr.md`](docs/where_expr.md) for what the language actually
does today.

## Current limitations

**Boolean structure**
- `and`/`or`/`not` are all supported, and can be mixed and nested
  (`not (a and b) or c`), following Python's own precedence and grouping.
- Chained comparisons (`1 < gender < 3`) are supported too -- see
  [Chained comparisons](#chained-comparisons-1--gender--3) under Done.

**Relationships**
- Seven one-to-one relationship links are registered: `Person` -> `birth`/
  `death` (-> `Event`), `Family` -> `father`/`mother` (-> `Person`), `Event`
  -> `place` (-> `Place`), `Citation` -> `source` (-> `Source`), `Place` ->
  `enclosed_by` (-> `Place`, self-referencing -- see Done below). Checked
  directly against Gramps' own object model (every `get_*_handle()` across
  all ten primary types) rather than assumed -- this appears to be the
  complete set of genuine one-to-one FK-like fields; a person's other
  (non-birth/death) events, for instance, aren't a missing one-to-one
  candidate at all -- Gramps has no dedicated ref-index column for them the
  way `birth_ref_index`/`death_ref_index` exist, so they're inherently
  one-to-many (already reachable via the `events` collection), not a gap
  in this list.
- One-to-many **collections** are registered on every type Gramps' own
  object model gives one to, queryable via `exists(name, condition)`/
  `count(name, condition)` (see `docs/where_expr.md`'s "One-to-many
  relationships"/"Counting a collection" sections and its full collections
  table): `notes`/`citations`/`media`/`tags` wherever the type has them,
  plus `Person.families`/`parent_families`/`associations`/`events`,
  `Family.children`/`events`, `Place.enclosing_places`,
  `Source.repositories`. `Tag` alone has no collections at all. One entry of a
  collection can be used like a relationship, at any point in a path:
  `parent_families[0].father.surname`. `len(path)`
  over a plain intra-record JSON array (`primary_name.surname_list`, not a
  registered `Collection`) is now supported (see Done below); there's still
  no `any(...)` (a *condition* over one, not just a count) and no way for an
  `exists(...)`/`count(...)` condition to reference the *outer* row (e.g. "a
  child with the same surname as the father") -- both still flagged as
  follow-ups, not solved here.
- A collection past a hop can only be indexed:
  `parent_families[0].children[0].gender` works, but
  `len(parent_families[0].children)`, `any(...)` over it, or a
  comprehension's `for c in parent_families[0].children` are rejected
  (counting works through the stored list instead:
  `len(parent_families[0].child_ref_list)`). Allowing them needs the
  collection subquery to correlate to the hop's `<table>__hop<n>` alias,
  plus the Python evaluator, completion (which now offers these only as
  `children[`) and its ports. Asked for on the Gramps Discourse (a
  Siblings column).

**Values and functions**
- Three whitelisted function-call forms exist: `like(field, 'pattern')`,
  `regex(field, 'pattern')` (see Done below), and `Date('...')`. No
  string functions (`upper()`, `lower()`, `split()`) or general
  function calls. Asked for in issue #56 (a first-name column from
  `first_name`).
- `or` between values picks the first non-empty one
  (`primary_name.call or primary_name.first_name`, `Coalesce`), wherever
  a value is used. `and` between values (Python's "first empty one") is
  not supported; nobody has asked for it.
- `+` joins text (`first_name + ' ' + call`), in where, select and
  order_by, on the record, after a link and inside a loop (`Concat`). Not
  yet accepted by `like(...)`/`regex(...)`, whose first argument must be a
  plain field -- the same limit as a picked entry (`[...][0]`) there.
- `ClassName.CONST` constants: **this bullet was stale** -- found and
  corrected while adding `is`/`is not`/`not in` below. `_CONSTANT_CLASSES`
  (query_lang.py) already covers the full `GrampsType` constant space
  (`EventType`, `FamilyRelType`, `NameType`, `PlaceType`, `AttributeType`,
  `ChildRefType`, `EventRoleType`, `MarkerType`, `NameOriginType`,
  `NoteType`, `RepositoryType`, `SourceMediaType`, `SrcAttributeType`,
  `StyledTextTagType`, `UrlType` -- 15 classes total, plus `Person`/
  `Citation`/`Note`/`Date`), not just the three this bullet used to claim.
  Verified directly: `event.type.value == EventType.BIRTH` and
  `family.rel_type.value == FamilyRelType.MARRIED` both parse and compile
  today. What's still true: those `GrampsType` classes additionally
  support arbitrary user-defined custom values with no fixed constant to
  name, which no amount of registry-wiring fixes.
- `len(...)` answers "how many", for a collection (`len(children) > 2`) or a
  plain JSON array (`len(primary_name.surname_list)`), with a condition
  written as a comprehension
  (`len([c for c in children if c.gender == Person.MALE])`), in `where`,
  `select` and `order_by` alike. No other aggregates (`sum`, `min`, ...).
- A list comprehension taken by index picks one matching entry
  (`[a.value for a in attribute_list if a.type.value == AttributeType.OCCUPATION][0]`),
  from a JSON array or a collection (then read on like a relationship).
- Arithmetic (`+ - * / //`) on numbers, in where, select and order_by:
  `(death.date.sortval - birth.date.sortval) // 365`. No `%`, `**`, or
  functions such as `abs()`/`round()`.

- ~~A `JsonPath` is trusted rather than checked -- an unknown path
  compiles fine and returns NULL for every row~~ -- **Done**: every path is
  now checked against the Gramps class's own `get_schema()`
  (`walk_schema`), in `select`, `where`, and `where_expr` alike.
- ~~`select` takes flat column names only; a path (`birth.place.title`) has
  to be pre-resolved or spelled as `{"json_path": [...]}` JSON~~ --
  **Done**, see [Path expressions in `select`](#path-expressions-in-select-birthplacetitle-countevents-as-n)
  below. A `select` entry (and a `where` leaf's `column`) can now be a
  dotted/bracketed path string, resolved through the same
  `resolve_column_path` a `where_expr` path uses.

**Sorting / pagination**
- ~~`order_by` and keyset pagination (`after`) only work against flat SQL
  columns~~ -- **Done** (item K), see [Sortable JSON/relationship columns](#sortable-jsonrelationship-columns-order_bykeyset-on-jsonpathrelatedobject-item-k)
  below. `order_by` takes any `ColumnRef`, on both the SQL and evaluator
  paths. What remains true is the cost: no index backs a JSON extraction or
  a correlated subquery, so sorting on one is a scan.
- ~~The evaluator/proxied path (`proxied_query.py::run_query`) has no
  `order_by`/`limit`/`after` support at all~~ -- **Done**, see [Evaluator-path
  pagination/sort parity](#evaluator-path-paginationsort-parity-order_bylimitafterselect)
  below. `run_query` now accepts `order_by`/`limit`/`after`/`select`
  directly, capped at the same "flat columns only" scope this bullet's own
  SQL-path limitation already has.

**Cross-dialect behavior**
- `like(...)` and the substring form of `in` render `ILIKE` on PostgreSQL
  and plain `LIKE` on SQLite (`query.py::_like_op`), so both ignore case on
  both dialects. `like(...)` also renders `ESCAPE '\'` on both, and the
  evaluator honors the same `\` escapes, so `\%` means a literal `%`
  everywhere. SQLite and the evaluator are checked against each other on
  real data (`test_sql_and_evaluator_agree_on_like_and_contains`).
  PostgreSQL only has SQL-shape tests -- see the parity-test backlog item
  below. One known difference remains: SQLite only folds ASCII letters,
  while PostgreSQL's `ILIKE` and the evaluator fold non-ASCII letters too
  (`'é%'` matches `"Élise"` on those two but not on SQLite).
- `regex(...)` (see Done below) doesn't have this particular gap -- both
  dialects match case-sensitively -- but has a *syntax* gap instead: SQLite
  runs the pattern through Python's own `re` (via gramps core's registered
  UDF), PostgreSQL through its own POSIX-ARE-flavored `~` operator. A
  pattern using Python-only syntax (lookahead/lookbehind, `(?P<name>...)`
  named groups) compiles and runs fine against SQLite but errors or means
  something different against PostgreSQL. No test currently exercises this
  gap either -- would need a pattern in that syntax gap run against both a
  real SQLite and a real PostgreSQL backend to pin down exactly where the
  divergence starts.

**Integration**
- The `where_expr` language itself isn't wired to any HTTP endpoint yet --
  `object_query.py`'s `where` field takes the JSON shape directly;
  `parse_expr`/`compile_expr` exist as a standalone layer on top, not yet
  exposed to a client that only has a query string.

## Done

### `or`

Implemented. Turned out much smaller than this document originally
estimated ("likely the largest single item here") -- `query.py`'s `Or`
class and `evaluator.py`'s `Or` branch already existed, fully working and
tested, before this change; the only work was teaching `query_lang.py`'s
parser to walk `ast.BoolOp` recursively instead of rejecting anything but a
top-level `and`, and choosing a wire shape (`{"or": [...]}`, with nested
`{"and": [...]}` where needed) that's additive -- any expression that
doesn't use `or` still produces the exact same flat list it always did. No
SQL or evaluator changes were needed at all. See `query_lang.py`'s
`_translate_bool_or_leaf`/`_translate_top_level`/`_node_from_json`.

### `evaluate_where`'s `Not`/missing-value divergence

Fixed. `evaluate_where` computed a plain `bool` at every leaf, collapsing a
missing value (a masked field, or a relationship/path that doesn't resolve)
straight to `False` -- correct on its own, but wrong once `Not` wraps it:
SQL's `NOT UNKNOWN` is still `UNKNOWN` (excluded from a `WHERE` clause,
same as the un-negated form), not `True`, and the old code had no way to
tell "definitely false" and "unknown" apart by the time `Not` saw it.
Verified empirically (not just reasoned about) before fixing: `Not(Gt(...))`,
`Not(In(...))`, and `Not(Like(...))` against a missing value all matched
the un-negated SQL query's *complement* incorrectly.

Fix: the recursion was split into a new `_evaluate_tri` (returns `True`/
`False`/`None`-for-`UNKNOWN`, matching SQL's three-valued logic exactly,
including `AND`/`OR`'s dominance rules -- a definite `False` always wins an
`AND` over an `UNKNOWN` sibling, a definite `True` always wins an `OR`
the same way) and the public `evaluate_where` (unchanged signature/
contract), which now just collapses to a real `bool` once, at the very
end, the same way a SQL `WHERE` clause treats `UNKNOWN` as excluded.
`query.py`/`query_lang.py` needed no changes -- SQL already had this right.

Covered by `test_evaluator.py`'s three-valued-logic section, including a
dedicated test that runs the same `where` AST through the real SQLite
compiler and through `evaluate_where` against equivalent data and asserts
they agree -- the regression guard for this exact class of bug.

### `not`

Implemented, once the `Not`/missing-value divergence above was fixed --
`query.py`'s `Not` class and `evaluator.py`'s `Not` branch already existed,
fully working and tested; the only remaining work was `query_lang.py`'s
parser, mirroring `or`'s addition almost exactly: `_translate_bool_or_leaf`
gained a case for `ast.UnaryOp`/`ast.Not` producing a `{"not": node}` wire
node, and `_node_from_json` a matching `Not(...)` case. No SQL or dialect
changes. `not` binds tighter than `and`, which binds tighter than `or`,
matching Python's own precedence (`ast.parse` resolves this before the
translator ever sees the tree, same as it already did for `and`/`or`).

### `exists(...)` -- one-to-many relationships (v1: `Family.children`, `Person.notes`)

Implemented, scoped to exactly the two collections described in "Current
limitations" above -- the recommended v1 from this section's earlier
scoping pass (see git history), chosen to prove both `Collection` shapes a
future registration might need:

- **`children`** (`Family` -> `Person`, via `child_ref_list`) -- a list of
  *ref objects*, each needing its `.ref` sub-key extracted for the handle.
- **`notes`** (`Person` -> `Note`, via `note_list`) -- a list of *plain
  handle strings*, no sub-key extraction needed.

`exists(relationship[, condition])` is a new whitelisted call form in
`query_lang.py` (alongside `like(...)`), producing a
`{"exists": {"relationship": ..., "where": [...]}}` wire node -- `where`
omitted entirely when `condition` is, meaning "at least one related row at
all." `condition` is parsed as an ordinary `where_expr` against the
collection's *target* type (reusing `_translate_top_level` recursively), so
it can chain further relationships, use `and`/`or`/`not`, or even nest
another `exists(...)`.

`query.py` gained `Collection` (the registry entry: target type, JSON list
path, and the optional ref sub-key) and `Exists` (the AST node), kept in a
separate `_COLLECTIONS` registry from `_RELATIONSHIPS` on purpose -- a
collection name is never valid as a dotted-path segment (`children.surname`
would be ambiguous, which child?), only as `exists`'s first argument; a
name collision between the two registries on the same table raises at
import time. `Exists.compile()` renders a real `EXISTS (...)` subquery, not
a correlated *scalar* one like `RelatedObject` -- it iterates the JSON array
via `json_each` (SQLite) or `jsonb_array_elements`/`jsonb_array_elements_text`
(PostgreSQL, the `_text` variant for a flat-handle list, since `->>` has no
meaning against a bare jsonb scalar) joined against the target table by
handle.

`evaluator.py` mirrors this with a matching `Exists` branch in
`_evaluate_tri`, walking the real in-memory list and fetching each related
object through `db` (proxy-safe, same as every other relationship hop).
**Simpler than every other branch there**: SQL's `EXISTS`/`NOT EXISTS` never
produces `UNKNOWN` the way an ordinary comparison against a missing value
does -- a row that fails the inner condition (or a family with zero
children at all) just isn't counted, it doesn't propagate a `NULL` outward
-- so `Exists` always resolves to a definite `True`/`False`, and `not
exists(...)` needs no three-valued-logic special case at all, unlike `Not`
wrapping an ordinary comparison.

Verified via a SQL-vs-evaluator agreement test (same style as
`evaluate_where`'s `Not`/missing-value regression guard), run against the
fixture's real underlying Gramps SQLite backend rather than a hand-built
mock table, since that's the one case where the same `json_data`/`handle`
schema `query.py` targets already exists for free.

### `count(...)` -- Collection cardinality

Implemented, following this section's own earlier scoping pass almost
exactly (see git history) -- the cheapest of the `count`/`len`/`any`
follow-ups, since it reuses `exists(...)`'s own `Collection`/SQL machinery
rather than adding new machinery of its own.

`query.py`'s `Exists.compile()` was refactored to extract a shared
`_collection_subquery_body(collection, outer_table, condition, dialect,
treeid)` helper (the `<target_table>, <source> WHERE ...` fragment both
need); a new `CollectionCount` dataclass wraps it as
`(SELECT COUNT(*) FROM ...)` instead of `Exists`'s
`EXISTS (SELECT 1 FROM ...)`. Unlike `Exists` (its own top-level boolean AST
node, since a bare `exists(...)` *is* the condition), `CollectionCount` is
just another `ColumnRef` -- `count(children) > 2` compiles to an ordinary
`Gt(CollectionCount(children, None), 2)`, so it plugs into every existing
`Comparison`/`In` class (and `evaluator.py`'s matching `resolve_column_ref`
branch) with no new AST node, no `_evaluate_tri` case, and no new
three-valued-logic wrinkle to reason about at all.

`query_lang.py`'s `count(relationship[, condition])` is recognized only on a
comparison's *left-hand side* (`_translate_column_or_count`, dispatched from
`_translate_compare` in place of the ordinary `_translate_column` call) --
producing `{"count_of": {"relationship": ..., "where": [...]}}`, parallel to
`{"json_path": [...]}`. Enforced explicitly, matching the v1 scope
recommendation: a bare `count(children)` with no comparison is rejected (not
a boolean leaf), and `count(...)` compared against another field
(`count(children) == mother.surname`) is rejected too, with its own error
message rather than silently building a nonsensical `value_column` --
`count(...)` on the *right*-hand side needed no special-casing at all, since
a bare `Call` node there was already rejected as "not a valid literal" by
the existing value-translation code, pre-`count()`.

`count(...)`'s missing-collection case turned out simpler than `len()`'s
planned one: `COUNT(*)` over zero matching rows is just `0` in SQL, no
`NULL`/`COALESCE` handling needed at all, unlike `json_array_length`'s
NULL-on-missing-path behavior `len()` will have to work around.

### More relationships/collections (all ten primary types)

Implemented -- registered every remaining `_COLLECTIONS` candidate flagged
under "Other gaps" in an earlier pass, plus one new one-to-one
`_RELATIONSHIPS` entry (`Citation.source`), confirming this really was "one
registry entry each," no new `query.py`/`query_lang.py`/`evaluator.py`
machinery required. Every field name and shape (flat handle list vs.
ref-object list needing `.ref`) was verified directly against
`gramps/gen/lib/*.py`'s real class hierarchy, not assumed from naming --
e.g. confirming `Source` has no `citation_list` at all (a source doesn't
cite other citations) and `Repository` has neither `citation_list` nor
`media_list`, so those are correctly absent from the registry rather than
present-but-always-empty. `Tag` gets no collections registered at all --
nothing in Gramps' object model gives a tag its own notes/citations/media/
tags/etc.

Now registered, per type: `Person` -- `notes`, `citations`, `media`, `tags`,
`families`, `parent_families`, `associations`, `events`. `Family` -- (already
had `children`) `notes`, `citations`, `media`, `tags`, `events`. `Event`/
`Citation`/`Media` -- the applicable subset of `notes`/`citations`/`media`/
`tags`. `Place` -- that subset plus `enclosing_places`. `Source` -- that
subset (no `citations`) plus `repositories`. `Repository` -- just `notes`/
`tags`. `Note` -- just `tags`.

**Found a real bug in the process, not just registered names**: `Person`'s
new `associations` collection (`Person.person_ref_list` -> `Person`, an
association with another person) is the first *self-referencing* collection
-- its target table is the same bare name (`person`) as whatever outer row
`exists`/`count` is being compiled against. `_collection_subquery_body`'s
`FROM {target_table}, {source}` unconditionally reintroduced that bare name
inside the same `FROM` clause `source` already correlates back to the outer
row through (`json_each(<outer_table>.json_data, ...)`) -- SQL resolves the
newly-introduced local binding as nearer in scope, silently shadowing the
outer correlation. Confirmed empirically before diagnosing: `Person
"exists(associations, ...)"` matched zero rows for every person, even ones
with a real matching association. Fixed by aliasing the target row
unconditionally (`{target_table} AS {target_table}__target`), not just when
a collision is detected -- one code path stays correct regardless of which
future collection happens to target its own table, rather than needing a
same-table special case. Existing `children`/`notes` tests (no self-
reference) needed only a cosmetic SQL-shape-assertion update, not a
behavior fix -- their target and outer tables were never the same to begin
with.

### `Place.enclosed_by` -- one-to-one self-reference (item E)

Implemented -- but not the vague "several missing relationships" item E's
own name originally implied. Checked Gramps' actual object model first
(every `get_*_handle()` across all ten primary types, plus each
`ObjectTypeSpec`'s flat columns) rather than assuming: the six already
registered turned out to be *every* genuine one-to-one FK-like field except
one -- `Place.enclosed_by`, a real, indexed flat column already in Gramps'
own DBAPI schema (`enclosed_by VARCHAR(50)`, computed as the first
`placeref_list` entry's handle -- see `gen/db/generic.py`), already exposed
on `PLACE`'s spec via `extra_columns`, but never registered in
`_RELATIONSHIPS`. "A person's other events," this section's own original
example of a missing one-to-one relationship, turned out not to be one at
all -- Gramps has no dedicated ref-index column for any event type besides
birth/death, so anything else is inherently one-to-many (the `events`
collection already covers it), not a one-to-one gap.

**Found a second self-reference bug, not just registered a name** --
`enclosed_by` is self-referencing (`Place` -> `Place`), the same shape as
`Person.associations` above, and it exposed a bug in `RelatedObject`
rendering nobody had hit before, since no two existing relationships ever
targeted the same table as their own outer table. `_render_related_object`
rendered every hop's target as a bare, unaliased table name
(`FROM place WHERE place.handle = ...`) -- for a self-referencing hop, the
subquery's own `FROM place` shadows the outer scope's `place`, so a
correlated reference meant for the outer row (`place.enclosed_by`) resolves
to the subquery's *own* row instead, making `place.handle = place.enclosed_by`
true only for a place enclosing itself (never, in real data) -- the whole
relationship silently matched nothing, for every row, regardless of real
data. Confirmed empirically before diagnosing (`enclosed_by.title ==
'Cook County'` matched zero rows against a real 3-level place hierarchy
where it should have matched one).

Unlike the `Collection` fix (a single flat subquery, a *fixed* alias
suffix was enough), `RelatedObject` nests arbitrarily deep, so a fixed
suffix isn't sufficient here -- two nested self-referencing hops
(`enclosed_by.enclosed_by`) would still collide with *each other* under a
fixed suffix. Fixed with a `_depth` parameter threaded through
`_render_related_object`'s recursion, giving every level a distinct alias
(`{target_table}__hop{depth}`) unconditionally -- not just when a collision
is detected, matching the same "one code path stays correct regardless of
which future relationship happens to self-reference" philosophy as the
`Collection` fix. Every pre-existing `RelatedObject` test needed only a
cosmetic SQL-shape-assertion update (the alias appearing in the expected
SQL text), not a behavior fix -- no existing relationship chain was ever
actually self-referencing before this one.

Verified three ways: parser-level shape (`enclosed_by.title`,
`enclosed_by.enclosed_by.title`), real end-to-end SQLite execution against
a 3-level hierarchy (city -> county -> state) for both one and two hops,
and a SQL-vs-evaluator agreement test in the same style as the
`associations`/`Not`/missing-value regression guards.

### `is` / `is not` / `not in`

Implemented -- item C from the [difficulty survey](#rough-difficulty-survey-of-unsupported-where_expr-shapes)
below, done first since (once checked directly rather than assumed) it
turned out to already be ~90% built by composition of pieces that were
each Done independently: `not (x in y)`, `x == None`, and
`not (x == None)` all already parsed and compiled correctly *before* this
change, since `not`/`==`/`in` were all Done and their three-valued-logic
composition (`Not` over a comparison against a possibly-missing value) was
already fixed (see `evaluate_where`'s `Not`/missing-value divergence,
above). `gender is None` and `gender not in [...]` failed only at the very
first gate (`op_type not in _COMPARE_OPS`, `query_lang.py`), before any
real logic ran.

`is`/`is not` needed no new wire shape at all -- added directly to
`_COMPARE_OPS` as `ast.Is: "eq"`/`ast.IsNot: "ne"`, since this language has
no notion of object identity distinct from value equality (`gender is
Person.MALE` and `gender == Person.MALE` compile identically). Every
existing `"eq"`/`"ne"` code path -- field-vs-field, `count(...)`'s
left-hand-side rejection, both SQL dialects, the evaluator -- handles them
with zero new branches.

`not in` reuses `in`'s own translation (both shapes: list-membership and
the substring test) verbatim, then wraps the result in `{"not": ...}` --
`_translate_compare` (query_lang.py) now computes a `negate` flag from
`op_type is ast.NotIn` up front, looks up `_COMPARE_OPS[ast.In]` in that
case, and wraps the leaf it would have returned in `{"not": leaf}` at the
very end instead of returning early. No `query.py`/`evaluator.py` changes
needed -- `"not"` wrapping was already fully generic (`_node_from_json`'s
`"not"` case predates this).

Confirmed the compiled output is byte-identical to what a user could
already write by hand: `parse_expr("person", "gender not in [1, 2]") ==
parse_expr("person", "not (gender in [1, 2])")`, and the same for the
substring form and for `is`/`==`. See `test_query_lang.py`'s "is / is not /
not in" section.

### Operand ordering (`value OP field`)

Implemented -- item B from the difficulty survey, "piece 2" of the
[Chained comparisons / operand ordering](#chained-comparisons--operand-ordering)
possibility below (piece 1, the actual chain rewrite, is still open --
see that section, now trimmed down to just piece 1).

`_translate_compare` (query_lang.py) no longer assumes `node.left` is
always the column -- it classifies both sides via `_is_path_node`/a new
`_is_count_call` helper before deciding how to translate them. Four
combinations now exist, only one of which is new code:
- column vs value, column vs column (field-vs-field) -- unchanged, exactly
  as before.
- **value vs column** (`Date('Jan 1, 1968') < mother.birth.sortval`) -- the
  new case. The literal is translated via the ordinary `_translate_value`,
  the field via `_translate_column`, and the operator flips through a new
  `_FLIP_OP` table (`lt`<->`gt`, `lte`<->`gte`, `eq`/`ne` unchanged) so the
  wire shape still renders with the column first
  (`{"column": ..., "op": ..., "value": ...}`) -- the one shape
  `query.py`/`evaluator.py` already know how to read. No changes needed in
  either.
- **value vs value** (`5 < 3`) -- rejected outright with a clear error
  ("a comparison must have a field path on at least one side"), since
  it references no field to filter on at all.

`count(...)`'s existing left-hand-side-only v1 scope was deliberately left
alone, not widened by this change: `_is_count_call` is checked only when
classifying the *left* operand, so `2 < count(children)` still doesn't
compile (rejected with the same "must have a field path" error, since a
bare Call on the right isn't recognized as a path either) -- symmetric with
`count(...)` never having been recognized on the right before this change.
`count(...)` vs another field (`count(children) > mother.surname`) is
still rejected too, regardless of which side each ends up on.

Verified two ways: parser-level equivalence (`parse_expr("5 < gender") ==
parse_expr("gender > 5")`, and the same for `Date(...)`/reversed
constants), and real end-to-end SQLite execution
(`test_where_expr_examples.py`'s `test_operand_order_value_on_left`/
`test_operand_order_reversed_constant`) confirming the flipped form
returns the identical result set as writing it the usual way, not just an
identical wire shape.

### Field-vs-field substring `in` (`other_field in field`)

Implemented -- item D. Turned out to need real `query.py`/`evaluator.py`
changes, not just a parser tweak (revised down from an initial "closer to
1" estimate, made before actually checking whether `Contains` already
supported a field-vs-field `value` the way the base `Comparison` class
does -- it didn't): `Contains.compile()` overrides `compile()` entirely
and unconditionally treated `self.value` as a Python string to escape at
*compile* time (`self.value.replace(...)`), with no `is_field_comparison`
branch at all. Same gap in `evaluator.py`'s `Contains` branch, and
`query_lang.py`'s `_condition_from_json` (the `"contains"` case returned
before the `value_column` check even ran).

`query_lang.py`'s `_translate_compare` now checks `_is_path_node(node.left)`
inside the `in`-branch before falling back to `_translate_value` --
producing `{"column": ..., "op": "contains", "value_column": ...}`,
parallel to every other operator's field-vs-field shape. `Contains.compile()`
gained an `is_field_comparison` branch: since the needle is only known at
query *execution* time now, not compile time, the wildcard-escaping
Python's `.replace(...)` does upfront for a literal has to happen in SQL
instead, via nested `REPLACE(...)` in the same backslash-first order,
wrapped in `'%' || ... || '%'` -- both dialects support `REPLACE`/`||`
identically, no per-dialect branch needed. `evaluator.py`'s `Contains`
branch mirrors it: resolves `expr.value` via `resolve_column_ref` when it's
a field, treating a missing *needle* as `None`/unknown the same way a
missing haystack already was.

**Found a real, pre-existing, silent correctness bug in the process, not
just missing Contains support**: every field-vs-field test/doc example
before this change happened to cross a relationship or JSON path
(`father.surname == mother.surname`, `mother.death.date.sortval <
father.death.date.sortval`) -- both `RelatedObject`, unambiguous. Two plain
flat columns on the *same* table, compared directly (`given_name ==
surname`), was never actually exercised anywhere. `_translate_column`
resolves a flat column to a bare `str`, and `Comparison.compile()`'s
`is_field_comparison = isinstance(self.value, (JsonPath, RelatedObject))`
doesn't recognize a bare `str` as a field at all (by design -- see the
class's own docstring: "a bare string is exactly as likely to be a literal
value... as a column name"). Confirmed empirically:
`compile_expr("person", "given_name == surname")` silently compiled to
comparing `given_name` against the *literal text* `"surname"`, not the two
columns -- reachable directly from the documented language, not a
contrived edge case, and would have made the new Contains feature wrong
for the most natural case (two flat columns) if left unfixed.

Fixed with a new `FlatColumnRef(name: str)` wrapper (query.py) -- added to
`ColumnRef`, recognized in `_render_column` (unwraps to a plain column,
same as a bare `str` already was), and added to every
`isinstance(..., (JsonPath, RelatedObject))` field-comparison check across
`Comparison.compile()`, `Contains.compile()`, and `evaluator.py`'s two
matching branches plus `resolve_column_ref`. `query_lang.py`'s
`_condition_from_json` wraps a `value_column` that resolves to a bare
`str` in `FlatColumnRef` before constructing the comparison object --
the one place this ambiguity needs resolving, since it's the only code
path that turns a wire-format `value_column` into a real object.

Verified with a dedicated regression suite (`test_query.py`'s "FlatColumnRef"
section): SQL-shape assertions, real end-to-end SQLite execution proving
`given_name == surname` actually compares columns (not a string literal),
and a SQL-vs-evaluator agreement test in the same style as
`evaluate_where`'s `Not`/missing-value regression guard (see Done above) --
the same AST run through the real SQLite compiler and through
`evaluate_where` against equivalent fake data, asserting they agree.

### Chained comparisons (`1 < gender < 3`)

Implemented -- item A, the last of the two pieces originally hiding behind
the single "no chained comparisons" bullet in Current limitations (piece 2,
operand ordering, was item B -- see
[Operand ordering](#operand-ordering-value-op-field) above, shipped
earlier).

`_translate_compare` (query_lang.py) no longer rejects a multi-op
`ast.Compare` node (`len(node.ops) != 1`) -- it desugars it into pairwise
legs first: `operands = [node.left, *node.comparators]`, then
`ast.Compare(left=left, ops=[op], comparators=[right])` for each
consecutive triple, each leg translated by recursing into
`_translate_compare` itself and the results joined as `{"and": [...]}`.
No new comparison semantics at all -- every leg is an ordinary two-term
comparison, so it transparently supports whatever a plain comparison
already does: operand ordering, `is`/`is not`/`in`, field-vs-field, even
*mixed* operators in one chain (`1 < gender != 3`), none of which needed
special-casing since nothing here assumes same-operator legs.

Confirmed the originally-motivating combined example now works, requiring
both A and B together: `Date('Jan 1, 1968') < mother.birth.sortval <
Date('Jan 30, 1968')` -- B alone (shipped first) wasn't sufficient, since
chaining itself was still rejected; A alone wouldn't have been sufficient
either, since the first leg (`Date(...) < mother.birth.sortval`) needs
operand-order support to compile at all.

Verified two ways: parser-level equivalence (`parse_expr("1 < gender < 3")
== parse_expr("gender > 1 and gender < 3")`) and real end-to-end SQLite
execution (`test_where_expr_examples.py`'s
`test_chained_comparison_readme_example`) confirming the chained form
returns the identical result set to the `and`-joined form, not just an
identical wire shape.

### Comprehension sugar for `exists(...)`/`count(...)` (`any(... for x in rel)`, `len([... for x in rel])`)

Implemented -- `_desugar_comprehensions`/`_ComprehensionDesugarer`
(query_lang.py), a preprocessing pass over the raw `ast` tree that runs
once, before `_translate_top_level` -- rewrites `any(cond for x in rel [if
...])` into `exists(rel, cond)` and `len([... for x in rel if ...])` into
`count(rel, ...)`, so every `_translate_*` function still only ever sees
the two original call forms; nothing downstream knows the sugar spelling
was involved.

The one real piece of work is dropping the loop variable: `exists`/
`count`'s condition is parsed directly against the collection's target
type with no prefix of its own, so `x.field` inside the comprehension has
to become plain `field` -- `_BoundNameStripper` does that once per
comprehension level, and composes correctly across nested comprehensions
(`any(any(e.type.value == X for e in c.events) for c in children)` ->
`exists(children, exists(events, type.value == X))`) with no symbol table,
since each level's stripper fully consumes or errors on every reference to
its own bound name before the next level up ever runs -- including the
case where an inner comprehension reuses the same loop-variable name as an
outer one (verified: resolves correctly, matching real Python's own rule
that a comprehension's first `for` clause's `iter` is evaluated in the
*enclosing* scope, not its own).

Scope matches what `exists`/`count` already support by hand, on purpose,
so the sugar can't silently become more expressive than the call syntax
it's standing in for: exactly one `for` clause, a plain-name loop target
(no tuple unpacking), and `in ...` restricted to a bare collection name or
exactly one attribute off an *enclosing* comprehension's own loop variable
(mirroring `exists(children, exists(events, ...))`'s existing nesting,
never a longer chain). `all(...)`/`sum(...)` deliberately not covered --
`all(...)` would need double-negation (`not exists(rel, not cond)`) for
not much payoff without a concrete motivating case yet.

**Naming note:** both `any`/`len` are also spoken for by this sugar, but the
two meanings don't actually collide -- Python's own call syntax keeps them
apart. This sugar only ever fires when the *sole* argument is a real
`ast.GeneratorExp`/`ast.ListComp` node; a bare path (or path + condition)
argument is a different, unambiguous AST shape. `len()`'s array-length form
is built (see "Done" below, `### len() -- array-length comparisons`) --
`_ComprehensionDesugarer.visit_Call`'s `name == "len"` branch now only
rewrites when the argument really is an `ast.ListComp`, falling through
(returning the node unchanged) otherwise, exactly the "add an `else` branch"
this note originally anticipated. `any(...)`'s own array-membership form
(`any(path, condition)`) is the one item of the two still open -- see
"Possibilities" below.

**Follow-up fix, after `any(path, condition)` shipped:** the desugarer
above still rewrote into a literal `exists(rel, cond)`/`count(rel, ...)`
call, written when `exists`/`count` were the only things a collection
comprehension could mean. Once `any(path, condition)`/`len(path,
condition)` shipped as a second, non-collection meaning for the exact same
call names, that literal target became a real bug, not just a stale
comment: `any(x for x in alternate_names if x.first_name == 'Doyle')`
desugared to `exists(alternate_names, first_name == 'Doyle')`, and
`exists(...)` never understood a plain array path, only a registered
collection -- so it raised `unknown collection 'alternate_names'` instead
of compiling, even though the direct call (`any(alternate_names, ...)`)
worked fine. A relationship-hop path (`father.attribute_list`) hit a
second, differently-worded failure the same way. Fixed by retargeting both
branches of `_ComprehensionDesugarer.visit_Call` to emit `any`/`len`
instead of `exists`/`count` -- their own dispatch
(`_translate_any_call`/`_translate_len_call`) already handles both a
collection name and a plain path, so this sugar now does too, uniformly.
`_BoundNameStripper`/nested-comprehension behavior is unaffected (it's a
blind syntactic substitution, indifferent to which call name the inner
level produced). Caught by a user question during a docs review, not by
the test suite -- the existing tests only ever exercised the comprehension
form over registered collections (`children`, `citations`, `backlinks`,
...), never over a plain array path, so the gap had no failing test to
surface it. Regression tests added in both `test_query_lang.py` (parse-level
equality) and `test_where_expr_examples.py` (executed against real data).

**Second follow-up, same session -- error-message consistency for a
relationship hop before a collection name:** auditing every any()/len()
argument shape (prompted by the same "check every spelling x shape"
question that found the bug above) turned up a related rough edge, not a
wrong-answer bug this time: `exists(father.notes, ...)`/`count(father.notes)
> 0` were always rejected immediately at parse time with a clear "must be a
bare relationship name" error -- this has never been supported, collections
are only ever reachable directly on the type being queried, never through a
relationship hop. `any`/`len` couldn't reuse that same blind rejection,
though, since a non-bare first argument is *also* their legitimate
relationship-hop-path shape (`father.attribute_list`, already documented
and tested) -- so instead of rejecting, `any(father.notes)`/`len(father.
notes) > 0` silently fell through to treating `father.notes` as an ordinary
(nonexistent) JSON path. Never actually wrong -- `compile_expr`'s schema
validation (`walk_schema`) always catches it before any SQL runs -- but it
fails later than it should, with a confusing "unknown field 'notes' on
Person" message that never explains the real issue (that `notes` **is** a
real collection, just not reachable this way).

Fixed with `query.py`'s new `relationship_target(spec, name)`
(`_RELATIONSHIPS`'s own lookup, exposed standalone) and `query_lang.py`'s new
`_collection_reached_via_relationship_hop`, which walks a first argument's
full dotted chain one hop at a time and checks whether the *last* segment
would resolve as a registered collection on the type at the far end --
called from `_translate_any_call`/`_translate_len_call` right where
`_try_resolve_bare_collection` already fails, so a real relationship-hop
path (`father.attribute_list`) is completely unaffected and only a
hop-then-collection shape (`father.notes`, single- or multi-hop) gets the
new, clear rejection. Documented in `where_expr.md`'s "What's not
supported" (this limitation was never written down anywhere before, for
any of the four spellings). Tests in `test_query_lang.py` cover the
rejection (single hop, multi-hop, with and without a condition) and confirm
the legitimate path forms still compile unchanged.

### Path expressions in `select` (`birth.place.title`, `count(events) as n`)

Implemented -- a `select` entry can now be written in the same path grammar
`where_expr` already uses, not just as a flat column name or a
pre-resolved `JsonPath`/`RelatedObject`.

**What the gap actually was, and where it wasn't.** The AST and both
backends already supported this in full: `SelectRef = ColumnRef`, so
`compile_query` would happily render a `RelatedObject` chain in a `SELECT`
list, and `run_query` would project one via `resolve_column_ref`. The
entire gap was the *entry surface* -- there was no way to say
`birth.place.title` in a `select` without hand-building the ref, because a
bare string was always and only a flat column name. Worth remembering as a
pattern: "the feature is missing" and "the feature has no spelling" look
identical from the outside and have very different diffs.

**What landed:**
- `query.py`: `parse_path_string` (the string counterpart to
  `query_lang`'s `ast`-based `_translate_path` -- deliberately the same
  grammar, kept in `query.py` because `compile_query` needs it and
  `query_lang` imports this module, not the reverse), `resolve_ref_string`,
  and `default_ref_key` (the canonical response key for a ref, which
  round-trips with `resolve_ref_string`). `compile_query` resolves string
  `select` entries through it.
- `query_lang.py`: `parse_select`/`parse_select_entry`, returning
  `(ref, key)` pairs, with `as <key>` aliases. `json_column_to_ref` also
  resolves dotted strings now, which incidentally closes the same gap for
  a `where` leaf's `column` -- that surface had exactly the same
  string-means-flat-column-only restriction, and got fixed for free.
- `proxied_query.py`: `run_query` resolves string entries identically
  instead of whitelist-checking them, so both paths agree.

**The design took one wrong turn worth recording.** The first cut assumed
`json_data`'s contents were unwhitelistable ("a JSON blob is arbitrary"),
and worked around the resulting silent-null risk with a rule about
spelling: a *dotted* string resolved as a path, a *bare* one had to be a
flat column. That bought partial typo safety at the cost of real
backward incompatibility (`primary_name`, a legitimate whole-struct
selection, became unselectable) and an asymmetry between `select` and
`where_expr` for identical text.

The premise was simply wrong. Gramps publishes a complete, recursive
`get_schema()` for every object class -- fully inlined, no `$ref`s -- so a
`JsonPath` can be whitelisted exactly like a flat column, and the whole
special case disappears:

- `walk_schema`/`path_value_type`/`is_composite_type` (query.py) check any
  path against the type's own schema and report the value type it lands on.
- `resolve_column_path` validates every `JsonPath` it builds, so `select`,
  `where`, and `where_expr` all get the check from one place.
- `resolve_ref_string` has no special case left: `"gramps_id"`,
  `"primary_name"`, and `"birth.place.title"` take one code path.

This catches strictly more than the spelling rule did, including the case
that rule explicitly could not: `father.surname` written against a
`Person` (`father` is a relationship on `Family`) used to compile to a
`JsonPath` that returned NULL for every row, and is now an error naming
the fields that exist. Of the 534 tests passing beforehand, exactly one
had to change -- the one that asserted the old fall-through was harmless.

**`_SCHEMA_GAPS`: three fields Gramps serializes but doesn't publish.**
Round-tripping a real instance of all 45 schema-carrying classes in
`gramps.gen.lib` against its own schema found exactly three mismatches
(`Date.format`, `Family.complete`, `Media.thumb`, on Gramps 6.0.8). These
are genuine stored data, so they're patched back in rather than rejected.
`test_schema_gaps_are_still_gaps` re-derives the set from live Gramps and
fails if a gap closes upstream or a new one opens, so the table can't rot.
Worth reporting upstream.

**This also unblocks item K, and more.** K's scoping pass concluded that
sorting on a `JsonPath` needed a "static schema-walk type" to drive
`_render_json_path`'s `CAST` selection, and treated that as the expensive
part. That machinery now exists (`path_value_type`), built for a different
reason. The same call also answers "does this path land on an object or
array?" -- the question a client needs in order to know whether a SQLite
value arrives JSON-encoded, which `is_composite_type` now answers before
the query is even run.

### Evaluator-path pagination/sort parity (`order_by`/`limit`/`after`/`select`)

Implemented -- `run_query` (proxied_query.py) accepts `order_by`, `limit`,
`after`, and `select` directly now, applied entirely in Python over the
match list `run_query` already collects, so a
`Query` means the same thing on this path as it does through `query.py`'s
compiled SQL, matching this section's own motivation exactly.

Landed close to its own scoping pass above, with one deliberate scope
change: `select` was **not** left out. The scoping pass's argument for
leaving it out (`run_query` returns real objects, not projected rows) turned
out not to force a choice between the two -- `select` is optional and
additive: omitted, `run_query` still returns full objects, byte-for-byte the
same as every caller from before this change relied on; given, it returns a
list of value tuples (one per `select` entry, resolved via the existing
`resolve_column_ref`) instead, the evaluator-path equivalent of the SQL
path's own `SELECT` list. No caller that doesn't pass `select` can observe
any difference at all.

Sort/seek/limit landed exactly as the scoping pass laid out:

- **Sort** -- `effective_order_by` (renamed from `_effective_order_by`,
  now public so `proxied_query.py` can import it, alongside `query.py`'s
  existing `after_columns`/`check_columns`) supplies the same trailing
  `handle` tiebreaker the SQL path always compiles; `_sort_matches`
  resolves each row's sort key via `resolve_column_ref` and orders with
  `functools.cmp_to_key` (needed because a mixed asc/desc multi-column sort
  isn't expressible as a single `sorted(key=...)` tuple once NULL placement
  is direction-dependent).
- **NULL placement (verified, not assumed)** -- confirmed directly against
  real SQLite (`ORDER BY v ASC`/`DESC` over a mixed NULL/int column) before
  writing `_null_safe_cmp`: NULL sorts as the smallest value in *both*
  directions, so `DESC` is the exact reverse of `ASC`, NULLs included --
  matches this section's own "pin down against SQLite's real, verified
  default" requirement.
- **Collation** -- ASCII/codepoint only (plain Python `<`/`>`) as originally
  shipped here, exactly the documented gap this section anticipated; no
  attempt at locale-aware `COLLATE` parity. Later given an ASCII-`NOCASE`
  case fold (`_null_safe_cmp`/`_nocase_key`) to match the SQL path's own
  `NOCASE` default -- see "Default `NOCASE` collation on the SQL path"
  below for why. Locale-aware `COLLATE` parity is still not attempted.
- **`order_by` stays flat-columns-only** -- `OrderBy.column` is already
  structurally a plain string (no `JsonPath`/`RelatedObject` shape exists
  for it), so this path was never at risk of leapfrogging past item K's own
  SQL-path cap; no extra guard was needed beyond the existing
  `check_columns` whitelist check `compile_query` already applies.

**Found a real, pre-existing bug in `query.py`'s own `_compile_keyset` in the
process, not just a Python-side mirroring gap** -- surfaced while writing
`_matches_keyset` and explaining the design out loud, not found by staring at
the code cold. The original compiled seek predicate (`(c1 > ?) OR (c1 = ? AND
c2 > ?) OR ...`) used plain, non-NULL-safe SQL comparisons throughout. Since a
comparison against a real SQL `NULL` is always `UNKNOWN` (never `TRUE`), this
silently broke keyset pagination in two different, independently-confirmed
ways (checked against real SQLite before fixing, in both directions):

- **Seeking past a cursor row whose own sort value was `NULL`** returned
  *zero* further rows, even when real rows exist after it in the established
  order -- every leg touching that bound `NULL` parameter was `UNKNOWN`, so
  the whole `OR` was too.
- **A `desc`-sorted column silently dropped its own `NULL` rows from every
  later page**, regardless of what the cursor was -- `NULL` sorts *last* in
  `desc` (the same "NULL is smallest" total order plain `ORDER BY` already
  uses, just at the other end), but a plain `col < ?` against a `NULL` row is
  `UNKNOWN`, not `TRUE`, so those rows never satisfied the predicate on any
  page after the first.

Fixed with `_keyset_tie_sql`/`_keyset_leg_sql` (query.py): each leg is now
built NULL-safely, using the concrete cursor value already known at *compile*
time (not a runtime unknown) to choose `col IS NULL`/`col IS NOT NULL` instead
of a bound comparison whenever the cursor value at that position is `None`,
and unconditionally admitting `NULL` rows on a `desc` leg
(`(col IS NULL OR col < ?)`) regardless of the cursor. A leg that can never
hold at all (`desc`, cursor already `None` -- nothing ranks after the
minimum) returns `None` from `_keyset_leg_sql` and is dropped from the `OR`
entirely; if *every* leg drops this way, `_compile_keyset` emits a literal
`0 = 1` ("no further rows") rather than an empty, malformed `OR`.

This fix applies to **both paths at once**, and had to -- `_matches_keyset`
(the Python mirror) was simplified to directly reuse `_null_safe_cmp` (the
exact same NULL-is-smallest total order plain sorting already uses) rather
than hand-rolling its own three-valued-`UNKNOWN` logic, so seeking and
sorting now share one NULL rule, not two, on both the SQL and evaluator
paths. Fixing only the Python side (to keep the parity goal this whole
section exists for) would have meant deliberately reproducing a bug on the
SQL path that's now known to be wrong -- not an option once found.

Verified with the same SQL-vs-evaluator agreement style as every other
regression guard in this document (`test_evaluator.py`'s Not/Exists/Count
tests) -- `test_proxied_query.py`'s "order_by/limit/after/select parity"
section runs the identical `Query` shape through `query.py`'s real compiled
SQL (against the fixture's own underlying Gramps SQLite backend) and through
`run_query`, and asserts the rows match, across ASC, DESC, `limit`, a keyset
second page, `select` projection, and a genuinely-nullable flat column
(`Family.father_handle` -- `Person.given_name` doesn't work for this, since
Gramps always stores it as `""`, never a real SQL NULL) -- plus two dedicated
regression tests for the NULL-keyset bug itself, one seeking past a `NULL`
cursor and one confirming a `desc` page doesn't drop a `NULL` row after an
ordinary cursor. `test_query.py` additionally covers the fixed SQL shape and
a real end-to-end SQLite execution directly, independent of the Gramps
fixture.

### Default `NOCASE` collation on the SQL path

Implemented -- `compile_query`'s `_column_expr` (query.py) now falls back to
`COLLATE "NOCASE"` on text `ORDER BY`/keyset columns when the caller passes
no explicit `collation`, but only on SQLite (`dialect` is `Dialect.SQLITE`
or omitted, since SQLite is the default target). PostgreSQL has no built-in
`NOCASE` collation, so it spells out the same fold, `translate(x, 'A..Z',
'a..z') COLLATE "C"` (`_fold_postgresql`), on sort and keyset columns and
on `<`/`>` against text -- except the `handle` tiebreak, whose order folding
can't change. An explicit `collation` replaces it on both backends. Since
then, text reached through a relationship (`father.surname`) counts as text
too (`_is_text_ref`); it used to sort, and compare with `<`, case and all.

**Motivation:** without any `COLLATE` clause, SQLite compares text by raw
codepoint, so every lowercase letter sorts after every uppercase one. A
surname stored with an uncapitalized prefix ("de Vos", "von Hebel", "zum
Walde" -- common in Dutch/German naming) sorted after every "Z..." surname
instead of interleaving with the rest of the alphabet the way Gramps
Desktop's own sort does. Desktop never special-cases prefixes for this --
its sort key always goes through `GrampsLocale.sort_key()`/`strcoll()`
(ICU collator or `locale.strxfrm`), which fold case as Desktop's own SQLite
connection's registered collation does too (`sqlite.py`'s `check_collation`,
via `connection.create_collation(name, locale.strcoll)`). This project has
no live connection to register a real locale collation against -- it's a
pure SQL compiler (see this module's own docstring) -- so full locale parity
stays the caller's job (`resources/object_query.py`'s `_resolve_collation`
in `gramps-web-api`, which already does this). `NOCASE` is a much smaller
claim: it's built into SQLite, needs no connection setup, and is ASCII-only
case folding (it won't fold accented letters), but that's exactly what's
needed to fix the reported symptom with zero caller-side changes.

The **evaluator/proxied path** (`proxied_query.py:run_query`, used when `db`
is a proxy -- the path a Gramplet or any privacy-filtered caller goes
through) got a matching fix in the same change, for a concrete reason: it
broke `gramps-web-api`'s own `TestObjectQuerySqlProxiedEquivalence` parity
test, which asserts the SQL and evaluator paths return byte-identical
results for the same query -- exactly the guard that exists to catch this
kind of divergence. `_null_safe_cmp` (this module) now ASCII-case-folds any
`str` operand via `_nocase_key` before comparing, deliberately mirroring
SQLite's `NOCASE` (only the 26 ASCII letters fold, not `str.lower()`'s full
Unicode fold) rather than reaching for real locale parity, so the two paths
stay in agreement. Full locale-aware collation remains an open gap on both
paths -- neither has a live connection/ICU collator to draw one from.

### `regex(...)` -- a third whitelisted function-call form

Implemented -- a new `regex(field, 'pattern')` operator, structurally a
close copy of `like(...)`'s addition (a new `Comparison` subclass, a new
`query_lang.py` whitelisted call, a new `"regex"` entry in `_OP_CLASSES`'s
sibling set/`VALID_LEAF_OPS`), but with a dialect-sensitive `compile()`
(like `JsonPath`/`RelatedObject` already have, unlike every other
`Comparison` subclass) since neither backend has a plain, portable `LIKE`-
style keyword for it: SQLite renders `column REGEXP ?`, PostgreSQL
`column ~ ?`.

**The pleasant surprise: SQLite needed no new plumbing at all.** SQLite has
no built-in `REGEXP` operator, but gramps core's `dbapi/sqlite.py`
`Connection.__init__` already registers one as a UDF on every connection it
opens (`self.__connection.create_function("regexp", 2, regexp)`, where
`regexp(expr, value)` is `re.search(expr, value, re.MULTILINE) is not
None`) -- confirmed live, not assumed. So `column REGEXP ?` already works
against a real Gramps SQLite backend with zero core changes; this module
only had to emit the right SQL text. PostgreSQL's native `~` operator has
the same unanchored, case-sensitive substring-search semantics, so no
extension is needed there either.

**Found a real bug in gramps core's UDF in the process, not just wired up
an operator**: that `regexp()` UDF is not NULL-safe. `re.search(None,
...)`/`re.search(..., None)` both raise `TypeError` in plain Python, which
`sqlite3` surfaces as a hard `OperationalError: user-defined function
raised exception` instead of SQL's usual "NULL propagates to NULL" --
confirmed live (`test_sql_and_evaluator_agree_on_regex` crashed the query
outright before this was fixed, the moment it exercised a missing value).
Every other operator in this module gets NULL-safety for free from a
native SQL operator; this one couldn't, since gramps core's UDF is the
thing doing the (Python-side) NULL-unsafe work. Fixed in `Regex.compile()`
with an explicit `CASE WHEN <column> IS NULL OR <pattern> IS NULL THEN
NULL ELSE <column> REGEXP <pattern> END` on the SQLite side only --
PostgreSQL's native `~` NULL-propagates correctly on its own, so it needed
no such guard. `evaluator.py`'s `_compare` mirrors the same short-circuit
(`if left is None or right is None: return None`, checked *before* calling
`re.search`, same as `LIKE`'s existing branch), so both paths agree on a
missing value the same way they already agree on everything else.

**A second, un-fixable gap, documented rather than papered over**: the two
backends don't speak quite the same regex dialect. SQLite's UDF is
literally Python's `re` (so it agrees exactly with `evaluator.py`); Post-
greSQL uses POSIX "advanced regular expressions" -- no lookahead/
lookbehind, no `(?P<name>...)` named groups. Nothing in the compiler can
paper over a genuine syntax difference between two regex engines, so this
is called out in `docs/where_expr.md`'s new `regex(...)` section and in the
"Cross-dialect behavior" bullet above, rather than silently left for a user
to discover.

Field-vs-field support (`regex(surname, given_name)`, both plain columns or
either crossing a relationship) came for free from `Comparison`'s existing
base-class shape, the same way `Like`'s already does -- no escaping needed
here, unlike `Contains`'s field-vs-field addition, since a regex pattern is
meant to be interpreted as a real regex either way, literal or field-
sourced. The wire-format surface (`query_lang.py`'s `regex(...)` call,
gramps-web-api's raw `where` JSON leaf) still restricts the *pattern* to a
literal string, matching `like(...)`'s own restriction -- a pattern only
known at row-execution time can't be validated as a compilable regex ahead
of time.

Verified four ways: SQL-shape assertions for both dialects (`test_query.py`),
real end-to-end SQLite execution manually registering the same UDF gramps
core does (`test_query.py`, `test_where_expr_examples.py`), an evaluator
unit-test section including the case-sensitivity divergence from `Like`/
`Contains` (`test_evaluator.py`), and a SQL-vs-evaluator agreement test run
against the fixture's real underlying Gramps SQLite backend -- the one that
gets the core `regexp` UDF for free rather than needing to mirror it by
hand, and the one that originally caught the NULL-safety bug above.

### Backlinks -- reverse references (`exists(backlinks)`, `count(backlinks)`)

Implemented -- basic reverse lookup ("does anything point to this
record", optionally narrowed by the referrer's own class), the first item
in this project reaching *inward* rather than outward. Every existing
`Collection` (`children`, `notes`, ...) is a list living in the *current*
row's own `json_data`, pointing at one fixed target type; a backlink is
neither -- it lives in Gramps core's own `reference(obj_handle, obj_class,
ref_handle, ref_class)` table (`gramps/plugins/db/dbapi/dbapi.py`), and
the referrer can be any of the ten primary types at once. So it's a
sibling type, `Backlinks`, registered as `"backlinks"` on every table
(`query.py`'s `_COLLECTIONS`, injected uniformly after the dict literal --
even `Tag`, which has no forward collections of its own at all), dispatched
on separately everywhere a `Collection` is (`Exists.compile`,
`_render_collection_count`, and both evaluator.py's `Exists`/
`CollectionCount` handling).

**SQL side turned out simpler than every ordinary `Collection`, not
harder.** `_backlinks_subquery_body` needs no per-dialect source function
and no `dialect` argument at all -- `reference` is a plain relational
table, identical on SQLite and PostgreSQL, unlike a JSON array that needs
`json_each`/`jsonb_array_elements` to unnest. `reference.treeid = ?` is
still appended when `treeid` is given, matching every other `Collection` --
confirmed against the `SharedPostgreSQL` addon's own `shareddbapi.py`,
whose `reference` table (unlike the single-tree `dbapi` backend's) is
itself tenant-scoped by a real `treeid` column, with `find_backlink_
handles` there filtering `... AND treeid = ?` internally already.

**Condition support is deliberately narrow: `_class` only, no richer field
access.** `Backlinks` has no single target type to resolve a path like
`primary_name.surname` against (see the "Reverse relationships" gap above,
still open) -- so its condition is a new, self-contained
`BacklinkClassFilter(op, value)` (`op` one of `"eq"`/`"ne"`/`"in"`),
translated by a dedicated `_translate_backlinks_condition` in
`query_lang.py` rather than routed through the general `_translate_top_
level`/`resolve_column_path` machinery every other collection's condition
uses. `_class` (not `obj_class`, the physical `reference` row's own column
name) matches the field name every object's own serialized JSON already
uses for its type, so `exists(backlinks, _class == "Person")` reads
consistently with ordinary `where_expr` field access -- the `obj_class`
naming is kept an implementation detail of `_backlinks_subquery_body`/
`evaluator.py`'s `_backlink_handles`, never surfaced to a `where_expr`
author. Comprehension sugar needed zero new code: `_ComprehensionDesugarer`
already rewrites `any(elt for x in <bare-name> if ...)` into `exists(name,
elt-and-ifs)` purely syntactically, before `resolve_collection` is ever
consulted, so `any(obj for obj in backlinks if obj._class == "Person")`
works the moment `"backlinks"` itself resolves.

**Privacy needed no new design, only a second code path covered.**
gramps-web-api separates by permission *before* either of this project's
two execution paths ever runs (a caller with `PERM_VIEW_PRIVATE` gets
`query.py`'s SQL compiler against the real db; everyone else gets
`evaluator.py`'s pure-Python path against a `PrivateProxyDb`-wrapped one) --
nothing in `query.py` filters privacy for any `Collection` either, by the
same reasoning. `evaluator.py`'s new `_backlink_handles` calls
`db.find_backlink_handles` directly, the same way every other relationship
on that path calls its own `db.get_*` getter -- and inherits privacy
filtering "for free" purely because `db` is already the proxy:
`PrivateProxyDb.find_backlink_handles` (`gramps/gen/proxy/private.py`)
already excludes a referrer that is itself private before this module ever
sees it. (One pre-existing gap inherited from core Gramps, not introduced
here: that override's own comment admits it doesn't check whether the
*reference itself* is private, e.g. a private `MediaRef` on a non-private
object -- only whether the referrer as a whole is.)

Verified three ways: SQL-shape assertions including the no-dialect-required
case and `treeid` scoping (`test_query.py`), real end-to-end SQLite
execution against an actual `reference` table (`test_query.py`,
`test_query_lang.py`), and an evaluator unit-test section against a real
temporary Gramps database, including a `PrivateProxyDb` test confirming a
privately-referenced Note shows no backlinks through the proxy while the
raw db still reports one (`test_evaluator.py`).

### `len()` -- array-length comparisons

Implemented -- `len(path) > 1` measures a plain JSON array already living
inside the current row's own `json_data` (an attribute list, a URL list, a
person's other recorded surnames), no second table involved -- the
intra-record counterpart to `count(...)`'s cross-table collection
cardinality. Motivated by "does a person have more than one surname
recorded?", previously only answerable indirectly by indexing a fixed
position (`primary_name.surname_list[1].surname != None`); see
README-query-language.md's cookbook, now updated to the `len(...)` form.

Copied `count()`'s own "column can be a computed value" plumbing directly
rather than inventing it: a new `ColumnRef` variant, `Length(inner:
ColumnRef)` (`query.py`), a new `{"length_of": {...}}` wire shape produced
by `_translate_len_call`/`_is_len_call` and resolved via
`resolve_length_path` (`query_lang.py`'s `_translate_column_or_computed`,
generalized from `_translate_column_or_count`), and a matching `Length`
branch in `evaluator.py`'s `resolve_column_ref` (`_length_of`).

**Relationship-crossing (`len(father.attribute_list)`) pushes `Length` onto
the innermost `field` of the resolved `RelatedObject` chain**, rather than
wrapping the whole chain -- `resolve_length_path`/`_wrap_length` recurse
through nested `RelatedObject`s the same way `resolve_column_path` built
them, so `_render_related_object`'s existing field dispatch just needed one
more `elif isinstance(related.field, Length)` branch, no new subquery shape.

**The two semantic risk points flagged in the original scoping pass both
needed real guards, not just documentation:**

- **Missing path / non-array value both render as `0`, not `NULL` or an
  error.** SQLite's `json_array_length` already returns `0` outright for a
  non-array value, so only the missing-path case needed
  `COALESCE(json_array_length(...), 0)`. PostgreSQL's `jsonb_array_length`
  instead *errors* on a non-array value (confirmed: "cannot get array
  length of a non-array") -- so there `CASE WHEN jsonb_typeof(...) =
  'array' THEN jsonb_array_length(...) ELSE 0 END` is required, not
  optional, and it covers the missing-path case for free too
  (`jsonb_typeof(NULL)` is `NULL`, not `'array'`). `evaluator.py`'s
  `_length_of` matches with a plain `len(value) if isinstance(value, list)
  else 0`.
- **Scope stayed left-hand-side-only, compared against a literal or `in`
  list** -- exactly `count(...)`'s own v1 restriction, enforced the same
  way (`_translate_compare` rejects `len(...)` on the right, or field-vs-
  field against another `len(...)`/`count(...)`). A plain path resolving to
  a flat column (not a JSON array) is also rejected, eagerly at
  `resolve_length_path`/`_wrap_length` rather than deferred to SQL
  rendering.

Verified via SQL-shape assertions for both dialects including the
relationship-chained case (`test_query.py`), real end-to-end SQLite
execution specifically exercising the missing-key/empty-list/non-array-value
trio against hand-crafted `json_data` rows (`test_query.py`), an evaluator
unit-test section including a `PrivateProxyDb` test (a private attribute is
dropped from the list entirely, not just masked, so `len()` through the
proxy comes back one lower than the raw db -- `test_evaluator.py`), and a
SQL-vs-evaluator agreement test.

**Update, now that `any()`/`len()` are unified with `exists()`/`count()`
(see right below):** this one-argument array-length form shipped unchanged
-- the unification is purely additive, a *second*, two-argument form
(`len(path, condition)`, "how many array elements match," sharing machinery
with `any(path, condition)`) plus `len(name)`/`len(name, condition)` as a
new synonym for `count(name)`/`count(name, condition)` when `name` is a
registered collection.

### `any(...)`/`len()` unified with `exists(...)`/`count(...)` -- one dispatch, two keyword generations

Implemented -- `any`/`len` are the real Python names for "does at least one
match" and "how many," so they're now the canonical spellings, including
for what `exists(...)`/`count(...)` already do. `exists`/`count` stay
exactly as they were, unchanged, frozen at their collection-only capability
-- verified directly, not just assumed: `any(name, cond)`/`exists(name,
cond)` and `len(name, cond)`/`count(name, cond)` compile to byte-identical
wire JSON whenever `name` is a real collection.

**The dispatch rule**, `_try_resolve_bare_collection` (query_lang.py):
given `any`/`len`'s first argument, try `resolve_collection` first (bare
name only) -- succeeds, behaves exactly like `exists`/`count`; fails,
resolves the argument as an ordinary (possibly relationship-crossing) path
instead via the new `resolve_any_path` (query.py), and if that lands on a
list-of-structs JSON array, compiles to a new no-target-table AST node
pair, `JsonArrayExists`/`JsonArrayCount` -- the intra-record counterpart to
`Exists`/`CollectionCount`, sharing one subquery-body builder
(`_json_array_subquery_body`) the same way those two share
`_collection_subquery_body`.

**What each keyword covers, by argument shape:**
- `any(...)`: `any(elt for x in rel if ...)` (comprehension sugar,
  unchanged); `any(name[, cond])` (identical to `exists`); `any(path)`
  (no condition -- "has any element at all," compiles directly to
  `len(path) > 0`'s own wire shape, reusing that cheaper rendering rather
  than a fresh `EXISTS`-over-`json_each`); `any(path, cond)` (new).
- `len(...)`: `len([x for x in rel if ...])` (sugar, unchanged);
  `len(name[, cond])` (identical to `count`); `len(path)` (array length,
  unchanged since it shipped, see above); `len(path, cond)` (new -- count
  of matching elements, sharing `JsonArrayCount` with `any`'s own
  `JsonArrayExists`).

**The one genuinely new rendering piece**: the condition's own `JsonPath`
fields need to resolve against the array *element* (the unnamed row
`json_each`/`jsonb_array_elements` produces), not the outer row's own
`json_data` -- solved by giving `resolve_column_path` an optional
`base_column` parameter (default unchanged, `"json_data"`), so a
condition's fields simply carry `base_column="je.value"` instead.
`_render_json_path`/`_render_column` needed *zero* new rendering code for
this -- a `JsonPath` with a different `base_column` already rendered
correctly. `evaluator.py`'s `get_json_path` needed one small marker check
(`base_column == "je.value"` means "walk this dict directly, it's already
one array element," skipping `object_to_dict`).

**Element-class resolution uses the schema's own `_class` enum, not
`title`** -- verified live that `title` is a human-readable label
(`Family.child_ref_list`'s is `"Child Reference"`) that only
*coincidentally* matches the real `gramps.gen.lib` class name for
`Attribute`/`Name`/`Address`; `_class` (`"ChildRef"`) is the one every
serialized object already carries for exactly this purpose (see
`Backlinks`'s own `_class` condition field).

**Relationship-crossing before the array** (`any(father.attribute_list,
...)`) needed a small recursive helper (`_resolve_array_location`) peeling
a `RelatedObject` chain into flat `FROM`/`WHERE` join fragments -- the same
shape `_collection_subquery_body` already used for one hop, generalized to
N, not a new pattern. PostgreSQL's array-unnest path needed the segment
chain inlined (`_postgresql_handle_ref_path_sql`'s own pattern), not bound
as parameters -- `jsonb_array_elements`'s `->` operator needs a real typed
int/text literal to pick the right overload, which a bound `?` can't
reliably guarantee; safe here since every segment is schema-validated (via
`walk_schema`), never raw user text.

**List-of-scalars fields** (`note_list`, `tag_list`) are rejected with a
clear error for the *condition* form (`any(note_list, ...)`/`len(note_list,
...)`) -- `any(path)`/`len(path) > 0` (no condition) already cover "has any
at all" for those.

Verified via SQL-shape assertions for both dialects including the
relationship-chained case and the list-of-scalars rejection (`test_query.py`),
real end-to-end SQLite execution against hand-crafted `json_data` rows
(`test_query.py`), the byte-identical parity assertions against
`exists`/`count` described above plus dedicated parsing tests
(`test_query_lang.py`), an evaluator unit-test section including a
`PrivateProxyDb` test (a private attribute is dropped from the list
entirely, so `any(...)` through the proxy finds nothing where the raw db
does) and a SQL-vs-evaluator agreement test (`test_evaluator.py`), and doc
examples (`docs/where_expr.md`, `README-query-language.md`,
`test_where_expr_examples.py`).

### Self-linked collection: `Person.child_refs` -- the correlated-`ChildRef` gap behind "adopted" (item M)

Implemented -- `Person.child_refs` is a registered `Collection` like any
other (`exists(child_refs, ...)`/`count(child_refs, ...)`/`any(...)`/
`len(...)` all reach it identically, via the same `resolve_collection`
lookup), but its condition is about a field on the *link* between two
records, not either record itself: for each of a person's own parent
families, the one entry in that family's own `child_ref_list` that names
this person, exposing that entry's own `frel`/`mrel` (adopted/birth/step/
...) -- verified against the real rule this was built for
(`gramps.gen.filters.rules.person.HaveAltFamilies`, gramps-connect's
"adopted" filter preset), not inferred from its own description.

**`Collection` grew two new optional fields**, `self_link_field`/
`self_link_ref_field` (`None` for every ordinary collection -- additive,
not a breaking change), and `_collection_subquery_body` grew a second,
correlated unnest stage when they're set: after the ordinary join to the
target row (`Family`, for `child_refs`), a second `json_each`/
`jsonb_array_elements` unnests *that row's own* `self_link_field`
(`child_ref_list`), correlated back to the *outer* row (`Person`) by
matching `self_link_ref_field` (`ref`) against its own handle -- reusing
the exact same unnest-and-correlate pattern already used once for the
first join, on a different alias (`link`, distinct from the first join's
own `je`).

**Needed no new AST node at all** -- `Exists`/`CollectionCount` render a
self-linked collection unchanged; the only new rendering is the second
unnest stage described above. The condition's own `JsonPath`s carry
`base_column="link.value"` (reusing `any()`'s own `base_column` trick, a
second value alongside its `"je.value"`) baked in from parse time, so
`Comparison.compile()` needs no special handling for them either.

**`ObjectTypeSpec` grew a matching `element_base_column` field** (`None`
for every real spec) to carry which alias a synthetic per-element spec's
condition should target -- `resolve_any_path` gained an optional
`base_column` parameter (defaulting to `"je.value"`, its own existing
behavior) so the same element-class-resolution machinery (`_class`, not
`title` -- see `any()`'s own write-up above) could be reused verbatim for
`child_refs`' own `ChildRef` element spec, just requesting `"link.value"`
instead. `evaluator.py`'s own marker check generalized from "is this
exactly `je.value`" to "is this anything other than `json_data`" for the
same reason -- the evaluator only ever has one `obj` in scope at a time,
so which exact marker string it is doesn't matter there the way it does in
SQL (where each alias has to be textually distinct to avoid colliding in
the same query).

**`exists`/`count` (and `any`/`len`'s own shared collection-payload
helper) needed one small, deliberate exception to "frozen, unchanged"**: a
new shared `_collection_condition_spec` helper resolves a collection's
condition against its own self-linked element spec instead of
`collection.target` when `self_link_field` is set -- necessary for
correctness (`frel`/`mrel` are `ChildRef`'s own fields, not `Family`'s),
not a capability expansion for any collection that already existed.

**Data-integrity edge case, handled exactly as scoped**: a person named in
a family's `parent_family_list` with no matching entry in that family's own
`child_ref_list` is inconsistent data -- the real `HaveAltFamilies` rule's
own `ref[0]` would raise `IndexError` on it; this construct instead treats
"no matching link" as "this family contributes nothing" (the `WHERE`
correlation already does this for free in SQL; `evaluator.py`'s
`_self_linked_entry` returns `None` explicitly for the same case).
Multiple matching entries (also inconsistent data) get `EXISTS`/`any-
matching-entry` semantics for free, arguably more correct than the rule's
own arbitrary `ref[0]`.

Verified against the real `HaveAltFamilies` rule and hand-built data
matching its own motivating shape (an adopted-into-second-family person, a
birth-only control, and the no-matching-`ChildRef` edge case, matched
exactly), via SQL-shape assertions for both dialects (`test_query.py`),
real end-to-end SQLite execution, `query_lang.py` parsing tests confirming
the condition resolves against `ChildRef`'s own schema (not `Family`'s) and
that `any`/`len` reach it identically to `exists`/`count`, an evaluator
unit-test section including the data-integrity case and a `PrivateProxyDb`
test (a private `ChildRef` entry is excluded, matching a private
attribute's own exclusion elsewhere in this project), and a
SQL-vs-evaluator agreement test.

## Possibilities

### Sortable JSON/relationship columns (`order_by`/keyset on `JsonPath`/`RelatedObject`) (item K)

**Implemented.** `OrderBy.column` is now any `ColumnRef` -- a flat column, a
path string resolved like a `select` entry, or a pre-resolved
`JsonPath`/`RelatedObject`/`CollectionCount` -- on the SQL path and the
evaluator path alike.

The scoping pass below called the static type resolver the expensive part.
It was, and it already existed by the time this was built: `path_value_type`
came out of the schema-checking work for `select`, and drives both things
sorting needed that filtering didn't --

- **the PostgreSQL cast.** `jsonb_extract_path_text` returns TEXT, so an
  unsorted-by-type numeric path puts 10 before 9. `_render_json_path` picks
  its cast from a comparison's right-hand *value*, which an `ORDER BY`
  doesn't have; `_cast_hint` supplies a stand-in of the schema's type
  instead (the value is never bound, only its type read).
- **collation.** `COLLATE` on a non-text value is an error on PostgreSQL,
  and `text_columns` can't classify a path. `_is_text_ref` asks the schema.

Two structural notes worth keeping:

- **Params, not just SQL.** A non-flat sort column carries bound params, and
  the seek predicate re-emits the whole expression once per OR-term. So the
  parameter list is assembled in placeholder order (`select`, `where`,
  keyset, `ORDER BY`, `LIMIT`), and each occurrence collects its own params
  alongside itself. **This is the part that actually broke**, and it's worth
  recording how: the `desc` seek branch is the one fragment that names its
  column *twice* (`col IS NULL OR col < ?`), so adding that column's params
  once -- the obvious thing, and what the first version did -- left the
  query one placeholder short. It shipped past a full green test run and was
  found only by the parity matrix. Two guards came out of it:
  - `_check_bindings` asserts `sql.count("?") == len(params)` for every
    rendered column reference, the assembled keyset predicate, and the
    finished query. This is what turned the bug from "wrong rows on page 2
    of a descending sort" into a named error at compile time.
  - Each keyset fragment now emits its own column's params, once per
    occurrence *it* decides to make (`_keyset_leg_sql`/`_keyset_tie_sql`),
    rather than the caller guessing the count. The knowledge of how many
    times the expression appears now lives in the one place that decides it.

  Neither guard can catch a *same-length* mis-ordering; that's what the
  SQL-vs-evaluator parity matrix in `test_proxied_query.py` is for --
  `run_query` reaches the same answers with no SQL and no bound params at
  all, so agreement across 11 query shapes, each also walked one page at a
  time, is independent evidence the two lists line up.
- **Cursor resolution moved.** `after_columns` now returns `ColumnRef`s, so
  wiring code can no longer interpolate names into a `SELECT` to read a
  cursor row. `compile_after_lookup` compiles that lookup properly. Flat
  columns still come back as plain strings, so existing callers that only
  sort on those are unaffected.

**Cost, measured rather than assumed.** `benchmarks/sort_cost.py` (new)
puts numbers on the three shapes: on 20,000 people, first page of 20, an
indexed flat column is ~0 ms (`SCAN ... USING INDEX`), a JSON path is 4 ms
(full scan + temp b-tree), and a relationship hop is 14 ms (full scan +
20,000 correlated subqueries). Paging multiplies it -- walking the whole
table is ~4 s by `surname` and ~25 s by `birth.date.sortval`, since no page
amortizes any other's scan. Nothing about this is fixable in the compiler:
`json_data` is one text blob with no index into its contents, so a path
sort is inherently a full scan. That's the argument for exposing it
deliberately (a narrowed result set, a report) rather than wiring it to a
browse view's default order. See `docs/where_expr.md`'s "What sorting
costs".

L's cap is closed as predicted: `run_query` needed no CAST machinery at all
(Python's `<`/`>` compare by type already) -- just its one `check_columns`
call widened into `resolve_order_by`.

---

*Original scoping pass, kept for the record:*

Motivated by: `order_by=birth.date.sortval` or
`order_by=primary_name.surname_list[0].surname` -- both already resolve fine
as a `where`/`select` field via `resolve_column_path`, but `OrderBy.column`
today is a plain `str` checked against `spec.columns`, so neither can be
sorted by (see the Current limitations bullet above).

**The blocking question this section resolves:** `_render_json_path`'s
`CAST` logic (`BOOLEAN`/`NUMERIC`/plain text, PostgreSQL only) is driven by
the runtime comparison `value` a `where` clause always has in hand --
`order_by` has no such value, so naively reusing that function for a sort
column would leave every JSON-path sort ordering PostgreSQL text
lexicographically (`"10" < "9"`), silently wrong for exactly the kind of
numeric field (`sortval`) this is motivated by. **Confirmed live that this
is solvable statically, not a hard blocker:** every `gramps.gen.lib` class
already exposes `.get_schema()`, a plain JSON-schema dict --
`Event.get_schema()["properties"]["date"]["properties"]["sortval"]` is
`{"type": "integer", ...}` -- so a path's terminal type is knowable at
compile time by walking the schema, the same walk
`../addons-source/GrampyScript/stub_generator.py`'s `_pytype`/`_walk`
already does (there, to render jedi type-stub annotations for
autocompletion; here, to pick a `CAST` instead of a type annotation). No
new dependency: `gramps.gen.lib` is already imported throughout query.py.

**Difficulty:** medium, now scoped by actual layer-by-layer analysis (like
`len()`/`any()` above), not an estimate by analogy.

**What it would take, layer by layer:**

1. **A schema-walk type resolver (new, small)** -- given a root class and a
   segment list (mirrors `resolve_column_path`'s own `(str | int)`
   segments), descend `schema["properties"][segment]` for a `str` segment,
   or `schema["items"]` for an `int` segment on an `array`-typed field,
   returning a terminal JSON-schema type string (`"string"`/`"integer"`/
   `"number"`/`"boolean"`, else a fallback -- see risk below). Only the
   traversal is needed, not `stub_generator.py`'s registry-building or
   stub-source-rendering machinery around it.
2. **`ObjectTypeSpec` needs a `cls` field** (query.py:59-64 currently
   carries only `table`/`columns`/`text_columns`) so a `JsonPath`'s or
   `RelatedObject`'s target class is resolvable back to a real
   `gramps.gen.lib` class to call `.get_schema()` on -- for a
   `RelatedObject` chain (`birth.place.title`), the walk needs to follow
   the same relationship hops `resolve_column_path` does, switching root
   classes at each hop.
3. **`query.py` core:**
   - Widen `OrderBy.column: str` to `OrderBy.column: ColumnRef` (query.py:1273-1276).
   - `_check_column` (query.py:1538-1539) skips its whitelist check for a
     non-`str` column -- a `JsonPath` already self-validates
     (`__post_init__`) and a `RelatedObject` is already only constructible
     via `resolve_column_path`.
   - `_column_expr` (query.py:1335-1353) dispatches to
     `_render_json_path`/`_render_related_object` instead of
     `_quote_column` for a non-`str` column; `COLLATE` applies only when
     the static schema type is `"string"` -- the `JsonPath`/`RelatedObject`
     equivalent of the existing `spec.text_columns` check for flat columns.
   - `_render_json_path`'s `CAST` branch (query.py:596-608) switches from
     being driven by the runtime `value` argument to being driven by the
     static schema type from step 1 -- a strict improvement for `where`
     too, not just `order_by`: today a field-vs-field comparison
     (`a.sortval < b.sortval`) has no literal `value` to inspect at all, so
     it silently skips the numeric `CAST` it should get.
   - `_compile_keyset`/`after_columns` (query.py:1297-1304, 1405-1461)
     mostly fall out for free once `_column_expr` handles the new column
     shapes, since both already funnel every column reference through it.
4. **`object_query.py` (wiring layer)** -- wherever a client-supplied
   `after=<handle>` cursor gets resolved into the tuple `after_columns()`
   names (per this module's own docstring, "resolving a client-supplied
   handle into that tuple... is the caller's job"), that resolution
   currently assumes each name is a real column it can select directly.
   Once `after_columns()` can return a `JsonPath`/`RelatedObject`, that
   lookup needs to render through the same path `select` already uses
   (`_render_column`), not a raw column-name `SELECT`.
5. **Evaluator-path parity (item L's cap, proxied_query.py)** -- simpler
   than the SQL half: `evaluator.py`'s `resolve_column_ref` already
   resolves a `JsonPath`/`RelatedObject` for `where`, and Python's own
   `<`/`>` don't need a `CAST` hint the way SQL does, so once `order_by`
   accepts non-flat columns structurally, the evaluator path likely needs
   no schema-walk of its own at all -- just widening the one
   `check_columns` whitelist call proxied_query.py's docstring already
   flags as the sole flat-columns-only assumption.
6. **Docs + tests** -- README-query-language.md's `order_by` examples,
   `test_query.py` (both dialects -- new SQL-shape assertions, per existing
   pattern), `test_proxied_query.py`, plus a new unit test file for the
   schema-walk resolver itself.

**Risk / open decisions:**

- **Ambiguous schema types.** A handful of fields have a JSON-schema `type`
  that's a *list*, not a single string (e.g. `Date.dateval`'s items are
  `["integer", "boolean"]`) -- `stub_generator.py`'s own `_pytype` already
  falls back to `"object"` for this shape. Sorting on one of these would
  fall back to plain-text rendering (no `CAST`, no `COLLATE`) -- a known,
  narrow limitation to document rather than a blocker for v1.
- **Multi-hop `RelatedObject` chains** need the schema walk to switch root
  classes at each relationship hop, using the same `_RELATIONSHIPS`
  registry `resolve_column_path` already threads through -- not a new
  registry, just a second consumer of the existing one.

**Recommended scope for a v1:** `OrderBy.column` accepts any `ColumnRef`
already resolvable by `resolve_column_path` (i.e. anything `where`/`select`
already support); static schema-walk types drive `CAST`/`COLLATE`
selection; the rare ambiguous-type fields sort as plain text, documented as
a known limitation rather than blocking the rest. Evaluator-path parity
(closing item L's remaining cap) is small enough to land in the same
change rather than a separate follow-up.

### `event(EventType.X)` -- generic one-to-many "first matching event" relationship

Motivated by a query that can't be answered in one shot today: "find
everyone born in Chicago, and show me where they're buried." `birth`/
`death` are the only two events registered as one-to-one `_RELATIONSHIPS`
entries, because Gramps itself maintains `birth_ref_index`/`death_ref_index`
on `Person` (see [`Place.enclosed_by`](#placeenclosed_by----one-to-one-self-reference-item-e)
above, Done, which already established those six -- now seven -- are the
*complete* genuine one-to-one set). Every other event type -- `Burial`,
`Cremation`, `Marriage` on `Family`, all 45 of Gramps' standard `EventType`
values -- is reachable today only as a boolean/count check via the existing
`events` collection (`exists(events, type.value == EventType.BURIAL)`,
`count(events, ...)`), never as a value that can be projected in `select`
or chained further (`....place.title`).

**Difficulty:** comparable to item K above, but not yet layer-by-layer
verified against the code the way K/`len()`/`any()` were -- treat the
sketch below as a first pass, not a scoped estimate.

**Why this isn't just "register `burial` like the other seven":** every
existing `_RELATIONSHIPS` entry resolves to exactly one related row,
unconditionally, either via a real FK column (`father_handle`) or Gramps'
own maintained ref-index (`birth_ref_index`). There is no `burial_ref_index`
(or any per-type ref-index) for Gramps to point at -- a person can have
zero, one, or several `Burial` events recorded (reburial, disputed
records), so reaching "the" burial event needs a filter-and-pick-one
operation, not a lookup. That's a materially different shape (a correlated
subquery with `WHERE`/`ORDER BY`/`LIMIT 1`, sibling to `Exists`/
`CollectionCount`'s existing `_collection_subquery_body` machinery) from
every current `RelatedObject` hop (an unconditional handle lookup).

**What it would take, sketched (not yet layer-by-layer verified):**
1. `query_lang.py` -- a new whitelisted call form, e.g.
   `event(EventType.BURIAL)`, usable as a path *root* -- unlike `exists`/
   `count`, which are terminal, this one needs a trailing `.path` to keep
   chaining (`event(EventType.BURIAL).place.title`). New grammar, not a
   `Call`-in-leaf-position case like the other three whitelisted calls.
2. `query.py` -- a new `ColumnRef` variant (parallel to `RelatedObject`,
   reusing `_collection_subquery_body`'s `WHERE`-filtered shape instead of
   an index lookup), rendering `... ORDER BY <tiebreak> LIMIT 1`. Needs a
   documented tie-break -- list position in `event_ref_list` (matching how
   `exists`/`count` already treat the array) is the simplest default;
   sorting by the event's own date is tempting but adds real complexity for
   no clearly-better semantics (a missing/estimated date, multiple
   same-date events).
3. Wiring into `select` (should follow the same path `birth`/`death`
   already take, since `SelectRef = ColumnRef`) and `evaluator.py` (a
   matching branch: filter the person's own `event_ref_list` in Python,
   take the first match).
4. Docs (README-query-language.md cookbook entry, docs/where_expr.md
   technical writeup) + tests, per the usual four-file pattern.

**Performance note (resolved, not a blocker):** an index on `Event.type`
(the field is nested JSON, `type.value`, not a flat SQL column today) would
*not* speed this up -- the correlated subquery it needs is already scoped
to one person's own small `event_ref_list` via `handle` (primary key)
lookups before `type` is ever checked, the same bounded-scan shape
`exists(events, ...)`/`count(events, ...)` already use (confirmed by
reading `_collection_subquery_body`'s
`json_each(<outer_table>.json_data, ...)` rendering). An `Event.type` index
would matter for a *different*, already-shippable case instead: a direct,
person-unscoped `Event "type.value == EventType.BURIAL"` filter across the
whole table, which has no index behind it today.

**Recommended scope for a v1:** `event(EventType.X)` as a `Person`/`Family`
relationship root (mirrors where `events` is already a registered
collection on both), tie-broken by list position, usable in both `where`
and `select`; reject at parse time if nothing follows the call with a
`.path` (mirrors `exists`'s own "relationship name needs something after
it" rule).

### Follow-ups from `event_refs` / `backlinks['Person']` (2026-11-26)

Left after #30-#34 (typed lists, `event_refs`/`referrer`, link-loop
completion, `backlinks['Person']`, error messages). The gramps-connect
side (Events list Main Participants / Age columns, Anniversaries "Only
living" on the server) is in gramps-connect's `TODO.md`.

- **`referrer._class`, and a Main Participants recipe.** Gramps' Main
  Participants is "a Primary person, else a family with the Family role".
  Today that's written by telling the two kinds apart through a field only
  one has (checked on two real trees, matching Gramps on every event):

  ```
  [r.referrer.handle for r in event_refs
     if (r.role.value == EventRoleType.PRIMARY and r.referrer.gender != None)
     or (r.role.value == EventRoleType.FAMILY and r.referrer.complete != None)][0]
  ```

  Let `r.referrer._class == 'Person'` say it directly. `_class` is stored on
  every record and is already the name plain `backlinks` conditions use,
  so it adds no new word: resolve `_class` per referrer type in
  `_resolve_referrer` (SQL: the branch's constant class name; evaluator:
  `referrer_spec`), with parity tests. Then add the rule to
  README-query-language.md as a recipe. gramps-connect's Main Participants
  column would use it, so it comes first.
- **Built-in source attribute names.** `attribute_list['...']` looks a
  built-in name up in `AttributeType` on every record; Sources and
  Citations store `SrcAttributeType`, so a built-in source attribute name
  doesn't match by number. Custom names (what citation templates use, e.g.
  "Film") work. The fix (`_LOOKUP_LISTS` choosing the type class by the
  record) makes such queries find entries where they found none -- a bug
  fix, but a change in what they match, so call it out.
- **Random parity coverage.** `tests/random_queries.py` doesn't generate
  `event_refs` (with `referrer`, role brackets, picks) or
  `backlinks['Person']` yet; `random_tree.py` would need referrers in
  several roles and records pointing at one another. The hand-written
  parity tests cover both; random queries find the combinations those miss.
- **`Date(...)` inside arithmetic.** `(Date('today') - birth.date.sortval)
  // 365 < 110` is rejected: an arithmetic side must be a field or a
  number, and `Date(...)` is neither, so a "born more than N years ago"
  rule has to pass its cutoff in (`birth.date.sortval > Env.BORN_AFTER`).
  Treat `Date(...)` as the number it already is (its sortval) on an
  arithmetic side. Its message is also unhelpful today -- "expected a field
  here, such as surname or birth.date.sortval -- got: Date('today')" --
  missed by #34's corpus.

### Other gaps (not yet scoped to this level of detail)

- **A custom type's name compares with exact case** (noted 2026-12-17,
  from gramps-connect's plain search). `type == 'census'` finds the
  built-in Census in any case, but `type == 'tax list'` misses a custom
  "Tax list": step 3 of "Type names" in `docs/where_expr.md` compares
  `string` exactly. Two comparisons that look alike behave differently.
  Fix: compare a custom name without case (NOCASE / `lower()` on the SQL
  path, `casefold()` in the evaluator), the same as built-in names, and
  update step 3 of the docs. gramps-connect works around it with
  `like(type.string, 'tax list')` (simpleSearch.ts, grampsTypeSearch());
  that could become `type == '...'` again once this is fixed.
- **`exists(...)`/`count(...)` condition referencing the *outer* row** (e.g.
  "a child with the same surname as the father") -- not supported; would
  need the condition's column resolution to see two rows (target *and*
  outer) at once, which nothing here does today.
- **PostgreSQL parity test for `like(...)`/substring `in`** -- the
  `ILIKE`/`ESCAPE` rendering is only covered by SQL-shape tests; nothing
  runs it against a real PostgreSQL. Needs a PostgreSQL in CI (service
  container, or a test skipped unless a DSN is set), then the same cases
  as `test_sql_and_evaluator_agree_on_like_and_contains`. (Field-vs-field
  substring `in` is covered on PostgreSQL by
  `test_sql_and_evaluator_agree_on_field_vs_field_substring`, added when
  its literal `%` crashed psycopg2.) Note for anyone
  indexing these columns: a plain btree can serve `LIKE 'Smi%'` (with
  `text_pattern_ops`) but not `ILIKE`; a trigram index can serve both.
- **Type in brackets on `events` (and `notes`)** -- `len(events['Census'])`
  is rejected ("a name in brackets ... works on attribute_list,
  event_refs, urls -- not on events['Census']"), so counting a person's
  census events needs `len([e for e in events if e.type == 'Census'])`.
  It looks exactly like `attribute_list['Occupation']`, so it should work
  the same (AGENTS.md: things that look the same work the same): on
  `events` the bracket matches the event's `type`; on `notes`, the note's
  `type`. Same meaning as the existing typed lists: a path read straight
  off it is the first one, and looped over / `len()` / `any()` it is all
  of them. Needs completion of the type names after `events['`.
- **Duplicate `RelatedObject` subqueries across `And` legs** -- a chained
  comparison against the same relationship path
  (`Date(...) < mother.birth.sortval < Date(...)`) renders the *entire*
  correlated subquery chain (`family.mother_handle` -> `person` ->
  `birth_ref_index` -> `event` -> `sortval`) twice, byte-for-byte identical
  except the bound value -- each leg of the chain is an independent
  `Comparison` object, and nothing deduplicates a repeated `RelatedObject`
  expression across sibling `And` legs. Not chaining-specific (writing the
  same thing by hand with an explicit `and` has always had this cost) and
  not a correctness issue, just an efficiency one -- deliberately left
  as-is for now. Would need `Comparison`/`RelatedObject` rendering to
  recognize a structurally-identical sibling and factor it out (e.g. a
  `WITH` CTE or binding the subquery's result once), a general
  optimization rather than anything specific to chaining or operand
  ordering.
- ~~**Reverse relationships, reaching past the referrer's own class**~~
  -- **Done**: `backlinks['Person']` (see `docs/where_expr.md`'s "One kind
  of referrer") and `Event.event_refs`. Original notes follow. (e.g.
  "a Note referenced by a Person whose surname is Smith") -- basic reverse
  lookup shipped (see "Backlinks" in Done below: `exists(backlinks)`,
  `exists(backlinks, _class == "Person")`), but a condition still can't
  reach *into* the referrer's own fields (`primary_name.surname`) the way
  an ordinary `Collection`'s condition reaches into its target type's
  fields. The physical `reference` table (`obj_handle, obj_class,
  ref_handle, ref_class`) has no such fields to offer directly -- doing
  this means a genuine two-hop join (confirm the class via `reference`,
  then join again into that class's own table), with a single fixed
  target type the way every ordinary `Collection` already has one.

  **Consumers (2026-11-25, gramps-connect):** list columns users asked
  for -- Events view "Main Participants" (Gramps' own column, from
  `get_participant_from_event`: Primary people, else the Family for family
  events) and "Age at death" on the Events view. Both need the *role* of
  the link, not just the referrer.

  **Design (settled in discussion; step 2 and step 1's typed lists built).** Goal: add as few new names
  as possible; reuse patterns GOQL already has. Two steps:

  1. **Generalize the type-in-brackets rule -- no new names.**
     *Typed lists done* (`attribute_list`, `urls`: looped over, `len()`,
     `any()`, one- and two-argument forms -- see `docs/where_expr.md`'s
     "Entries by type"). *`backlinks['Person']` done too*: a collection
     whose rows come from `reference` (`Collection.backlink_class`), so
     every collection form works on it; first = byte-wise handle order.
     Before:
     `attribute_list['Occupation']` means the *first* Occupation attribute
     (desugared to `[...][0]`). Restate it as: `list['Kind']` is *the
     entries of that kind*; a path read straight off it reads the first
     one. Existing uses are unchanged; new uses fall out:
     - `[a.value for a in attribute_list['Occupation']]` -- all of them.
     - `urls['Web Home'].path` -- brackets match the entry's `type`.
     - `backlinks['Person'].birth.date`, `len(backlinks['Person'])`,
       `any(p.primary_name.surname == 'Smith' for p in
       backlinks['Person'])` -- the bracket fixes the referrer's type, so
       its fields resolve against that type. This *replaces* the
       per-class `person_backlinks`/`family_backlinks` idea (ten names)
       and is the answer to this item's original example.

     Each list has one obvious bracket field (its `type`; for `backlinks`,
     `_class`). Desugaring: in iteration position, `X['K']` becomes a
     filtered comprehension; with a path after it, `[...][0]`. `[0]` over
     backlinks needs a stable order (`ORDER BY obj_handle`); document that
     it means "any one". Tab completion offers the kind names after `['`
     and the narrowed type's fields after the loop variable.

  2. **Roles: `event_refs` on Event, following `child_refs`.** *Done*,
     people and families both, with the shared field named `referrer`
     (see `docs/where_expr.md`'s "Who an event belongs to"). Completion
     offers the entry's fields and `referrer` after `for r in event_refs`
     (vocabulary `links`, format 5). "Primary person, else Family" needs no
     either/or: checked on two real trees, the rule is expressible today
     (a Primary entry whose `referrer.gender` exists, or a Family entry
     whose `referrer.complete` does).
     The original design: `child_refs`
     (on Person) is already a reverse collection whose entries are the
     *links* pointing here (`frel`/`mrel`), not records. `event_refs` is
     the same for Event: the `EventRef` entries in people's and families'
     `event_ref_list` whose `ref` is this event, each with its `role`.
     Brackets select by role (`event_refs['Primary']`, rule 1). Add **one
     shared field** on both `event_refs` and `child_refs` for the record
     holding the link (name open; `owner` for now) -- which also gives
     `child_refs` its missing "which family". Targets:

     ```
     Main Participants:  event_refs['Primary'].owner.primary_name
     Age at death:       (date.sortval - event_refs['Primary'].owner.birth.date.sortval) // 365.25
     ```

     Open points: `owner` can be a Person or a Family, so a path after it
     must be checked against both and yield no value where it doesn't
     exist (SQL: one branch per class, `COALESCE`d). Gramps' full Main
     Participants also needs "Primary person, else Family" -- an
     either/or GOQL can't express yet -- so the first version covers
     people's events only. SQL: `reference` (by `ref_handle`, class
     Person/Family) -> owner row -> `json_each` over its `event_ref_list`
     matching `ref` = outer handle (this is the "condition referencing the
     outer row" gap above, but fixed inside the compiler rather than
     exposed as syntax). Evaluator: `find_backlink_handles(handle,
     include_classes=["Person", "Family"])`, then scan each owner's
     `event_ref_list`, privacy via the proxy as for `backlinks` today.

  Rejected: a polymorphic narrowing via `if p._class == 'Person'` inside
  the comprehension (harder to compile and complete than brackets); an
  Event-only `participants` with new `person`/`family` fields (three new
  names, one record type); splitting a family into father/mother
  participants (invents roles, makes `[0]` silently mean "father").

### Rough difficulty survey of unsupported `where_expr` shapes

A quick-reference table (informal 1-5 scale, 1 = easy, 5 = hard) gathering
gaps described elsewhere in this document into one place for planning
purposes. Only `len()`, `any()`, M (the correlated-`ChildRef` gap behind
"adopted"), and K (sortable JSON/relationship `order_by` columns) have
difficulty ratings arrived at through actual layer-by-layer scoping (see
their sections above); the rest are estimates by analogy to those two and to
`count()`'s actual implementation cost, not independently measured the same
way.

Each row is lettered so the dependency analysis right below it can refer
back to individual items. Letters are kept stable as items get implemented
(rather than renumbered) so old discussion of e.g. "B depends on..." stays
correct -- **A, B, C, D, and E have shipped** (see Done above) and are kept
here, struck through, so that history stays legible.

| # | Example | Gap | Difficulty |
|---|---|---|---|
| ~~A~~ | ~~`1 < gender < 3` (chained, literal on the right of each leg)~~ | **Done** -- see [Chained comparisons](#chained-comparisons-1--gender--3) above | ~~1~~ |
| ~~B~~ | ~~`Date(...) < mother.birth.sortval` (literal on the left)~~ | **Done** -- see [Operand ordering](#operand-ordering-value-op-field) above | ~~2~~ |
| ~~C~~ | ~~`gender is None`, `mother is not None`, `tag not in tags`~~ | **Done** -- see `is` / `is not` / `not in` above | ~~1~~ |
| ~~D~~ | ~~`other_field in field`~~ | **Done** -- see [Field-vs-field substring `in`](#field-vs-field-substring-in-other_field-in-field) above | ~~2~~ |
| ~~E~~ | ~~a person's non-birth/death event, one-to-one~~ | **Done** -- see [`Place.enclosed_by`](#placeenclosed_by----one-to-one-self-reference-item-e) above | ~~1~~ |
| F | `event.type == EventType.MARRIAGE` (or `FamilyRelType.*`, `NameType.*`, ...) | ~~only `Person`/`Citation`/`Note` constants wired~~ -- **stale, already Done**: `_CONSTANT_CLASSES` (query_lang.py) already covers `EventType`/`FamilyRelType`/`NameType`/`PlaceType`/and 10 more `GrampsType` classes, verified directly against a live parse (`event.type.value == EventType.BIRTH` compiles today). This row's original premise no longer holds; kept only as a note to fix the "Values and functions" bullet in Current limitations, not as an open item. | n/a |
| ~~G~~ | ~~`len(primary_name.surname_list) > 1`~~ | **Done** -- see [`len()`](#len----array-length-comparisons) above | ~~3~~ |
| H | `upper(surname) == 'SMITH'`, string concatenation, arithmetic | no general function calls -- only `like()`/`Date()` are whitelisted | 3-4 |
| ~~I~~ | ~~`any(primary_name.surname_list, surname == 'Doyle')`~~ | **Done** -- see [`any()`/`len()` unified with `exists()`/`count()`](#anylen-unified-with-existscount----one-dispatch-two-keyword-generations) above | ~~5~~ |
| J | `exists(children, surname == father.surname)` | `exists`/`count` conditions can't see the outer row | 4 |
| ~~M~~ | ~~`any(child_refs, frel.value == ChildRefType.ADOPTED)` (gramps-connect's "adopted" preset)~~ | **Done** -- see [Self-linked collection: `Person.child_refs`](#self-linked-collection-personchild_refs----the-correlated-childref-gap-behind-adopted-item-m) above | ~~5+~~ |
| ~~K~~ | ~~`order_by=birth.date.sortval`, `order_by=primary_name.surname_list[0].surname`~~ | **Done** -- see [Sortable JSON/relationship columns](#sortable-jsonrelationship-columns-order_bykeyset-on-jsonpathrelatedobject-item-k) above | ~~3~~ |
| ~~L~~ | ~~any `order_by`/`limit`/`after` under a proxy (e.g. `PrivateProxyDb`)~~ | **Done** -- see [Evaluator-path pagination/sort parity](#evaluator-path-paginationsort-parity-order_bylimitafterselect) above | ~~3-4~~ |

Difficulty here means "distance from today's code," not "priority" -- a low
number isn't necessarily higher-value, just cheaper to build.

**C shipped at difficulty 1**, one step down from the original difficulty-2
estimate -- confirmed before implementing (not just reasoned about) that
`not (gender in [1, 2])`, `not ('Jan' in given_name)`, and
`not (gender == None)` all already parsed and compiled correctly *before*
this change, since `not`/`==`/`in` were all Done and their
three-valued-logic composition was already fixed (see Done above).
`gender is None` and `gender not in [...]` failed only at the very first
gate (`op_type not in _COMPARE_OPS`) before any real logic ran -- so the
fix really was just wiring three more `ast` op types into that dispatch
table and reusing the existing `in`/`Not` branches verbatim, no new
machinery. See `is` / `is not` / `not in` under Done above for the actual
diff.

**B shipped at its original difficulty-2 estimate** -- see
[Operand ordering](#operand-ordering-value-op-field) under Done above for
the actual diff (a new `_is_count_call` helper, a `_FLIP_OP` table, and
`_translate_compare`'s classification generalized to both sides). Verified
both at the parser level and end-to-end against real SQLite execution, not
just wire-shape equivalence.

**D was re-estimated *up*, not down, once actually checked** -- the
opposite direction from B/C. Before implementing, D looked like it should
be cheaper than its original 2 (B's operand-classification pattern seemed
directly reusable); checking the actual `Contains`/evaluator code first
showed it overrides `compile()` entirely with no field-vs-field support at
all, unlike the base `Comparison` class B's pattern lives on. Landed at its
original difficulty-2 estimate, plus an unplanned, larger side-fix: a
pre-existing silent correctness bug in the field-vs-field mechanism itself
(flat-column-vs-flat-column silently comparing against a literal instead
of the other column), found only because D's own tests were the first ones
to try two bare flat columns directly. See
[Field-vs-field substring `in`](#field-vs-field-substring-in-other_field-in-field)
under Done above.

**A shipped at its original difficulty-1 estimate**, and needed no
asterisk this time -- unlike D, A's premise (that B, already shipped,
would make each leg of a chain "just work" regardless of operand order)
held exactly as predicted. Confirmed the originally-motivating combined
example (`Date(...) < mother.birth.sortval < Date(...)`, the reason B and A
were split apart in the first place) compiles correctly, needing both
pieces together. See
[Chained comparisons](#chained-comparisons-1--gender--3) under Done above.

**E shipped at its original difficulty-1 estimate on the surface, but its
own premise was wrong, the same way F's was** -- checked Gramps' actual
object model before assuming "several missing relationships" was accurate,
and found exactly one real candidate (`Place.enclosed_by`), not several --
"a person's other events," the item's own motivating example, turned out
not to be a one-to-one gap at all. The registry entry itself really was
difficulty 1, as predicted -- but registering it surfaced a second,
unplanned `RelatedObject` self-reference bug (see
[`Place.enclosed_by`](#placeenclosed_by----one-to-one-self-reference-item-e)
under Done above), the same class of issue as the `Collection`
self-reference bug found while shipping "More relationships/collections."
Two for two now: every self-referencing relationship/collection registered
in this project so far has exposed a latent same-table-shadowing bug the
first time it was tried, in a part of the rendering code that had never
needed to handle it before.

### Dependencies between the items above

Checked directly against `_translate_compare`'s actual branches rather than
assumed -- most items are independent, but a few share code paths or make
each other cheaper:

- **C and D had no real dependency on anything else here** (both now moot,
  since both shipped). C was already ~90% built by composition of
  already-Done pieces (see the note above). D's predicted dependency on
  B (the `_is_path_node` check B proved out) turned out correct as far as
  it went -- D's `in`-branch does call the same `_is_path_node(node.left)`
  check on the way to `{"column": ..., "op": "contains", "value_column":
  ...}` -- but that piece was the *easy* part of D. The larger, unpredicted
  piece (the `Contains`/evaluator compiler work, plus the pre-existing
  flat-column field-vs-field bug) had no relationship to B at all -- it was
  a gap in `Contains`'s own `compile()` override, not in
  `_translate_compare`'s operand classification.
- **B and F turned out to both already be moot, for different reasons.**
  B has shipped (see Done above). F's premise was already stale before
  this session touched it -- `_CONSTANT_CLASSES` covers the full
  `GrampsType` space, verified directly. The "shared code path" observation
  (both flow through `_is_path_node`/`_CONSTANT_CLASSES`'s constant-vs-path
  disambiguation) is now just a description of `_translate_compare`'s
  actual code, not a planning note.
- **G is the proven template H should copy, not a hard prerequisite.**
  `count()` (already Done) established the "a column can be a computed
  value" pattern; G copies it almost verbatim. H (arbitrary functions)
  should copy the same pattern a third time rather than invent a new one.
  H doesn't strictly need G to land first -- `count()` alone already
  proves the pattern -- but G gives H a second worked example to
  generalize from, lowering H's risk.
- **G/H would still need to extend B's classification, if their scope ever
  grows to allow either side.** B's classification
  (`_is_path_node(node) or _is_count_call(node)`) only recognizes plain
  paths and `count(...)` specifically -- it has no notion of a future
  `Length`/arbitrary-function-call computed column at all. If G/H ever
  want their own computed-column kind recognized on *either* side
  (`1 < len(x)`), that check needs a new case added, the same way
  `_is_count_call` was added alongside `_is_path_node` for B. `len()`'s
  recommended v1 scope (left-hand-side only, against a literal) sidesteps
  this on purpose, so it isn't a dependency today -- just a seam that
  reopens if that scope grows later.
- **I depends on `exists()`/`count()` (already Done), and now shares its
  build with G's own two-argument extension, not just a nice-to-have
  nesting relationship.** `any()`'s recursive condition-parsing trick (a
  synthetic empty-column `ObjectTypeSpec` forcing every field reference
  through `JsonPath`) is exactly what `exists()` already does. **Update, now
  shipped (see that section above):** predicted correctly -- G's *new*
  two-argument form (`len(path, condition)`) and I (`any(path, condition)`)
  do share one AST node pair (`JsonArrayExists`/`JsonArrayCount`) and one
  subquery-body builder, and shipped together in the same change, alongside
  `exists`/`count` themselves gaining no new capability at all (frozen, as
  planned).
- **E, J, K were/are independent islands.** E (shipped) was pure registry
  entries plus its own `RelatedObject`-rendering fix, sharing no code with
  A-D/F-I -- its dependency was on the *actual object model*, not on
  anything else in this list, which is exactly what made "just a registry
  entry" an incomplete prediction. J extends `exists`/`count`'s
  already-Done machinery to see two rows at once -- orthogonal to A-I. K
  lives mostly in `order_by`/keyset pagination, a different subsystem from
  `where_expr` compilation -- touches neither `_translate_compare` nor
  `evaluator.py`'s comparison logic. **Update, now that K is scoped:** its
  one piece of overlap with `where_expr` compilation is
  `_render_json_path`'s `CAST` selection, which K's static schema-walk type
  (rather than a runtime comparison value) would drive for *both* code
  paths once built -- a shared improvement, not new coupling, since a
  field-vs-field `where` comparison already has no `value` to drive that
  logic from today.
- **M depended on I (`any()`), not on J -- confirmed exactly as predicted,
  now shipped.** M's design (`self_link_field`/`self_link_ref_field` on
  `Collection`) reused I's synthetic-element-spec/`resolve_any_path`
  machinery directly for the correlated `child_ref_list` entry (just
  requesting a second `base_column`, `"link.value"`, alongside `any()`'s own
  `"je.value"`) -- it did *not* build on J's "reference the outer row"
  mechanism at all, because the correlation is baked into `child_refs`'s own
  SQL rendering rather than exposed as something a `where_expr` author's
  condition can reach for generally. J and M solve looks-similar-but-different
  problems: J is about a condition seeing *two real object rows* at once
  (`children`'s own `surname` vs. the outer `father`'s), M is about finding
  *which array element* in an already-joined row corresponds to the outer
  row at all, with no general "reach the outer row's other fields" need once
  that element is found -- J remains open, unbuilt.
- **L shipped downstream of K, capped rather than independent, exactly as
  predicted.** L's own recommended v1 scope (flat columns only) landed
  deliberately capped at whatever K still supports today, so the evaluator
  path didn't leapfrog the SQL path's own `order_by` capability -- L shares
  no rendering code with K at all (K is pure SQL generation in `query.py`,
  L is a pure Python sort/seek pass in `proxied_query.py`), but its scope
  boundary is a direct function of K's. **Update, now that K is scoped:**
  closing L's cap turns out to need none of K's schema-walk machinery --
  Python's `<`/`>` don't need a `CAST` hint the way SQL does, so L can
  likely widen its one `check_columns` call as soon as K's structural
  change (`OrderBy.column: ColumnRef`) lands, without waiting on K's
  schema-walk type resolver at all. If K ever ships (SQL path gains
  `JsonPath`/`RelatedObject` sort columns), L's cap is free to move with it
  -- nothing about L's implementation assumes flat-columns-only beyond the
  one `check_columns` whitelist call, so widening it later is additive, not
  a rewrite.

**Net effect on build order (as originally planned, before A/B/C/D
shipped):** B was the one item worth doing early even though its own
difficulty (2) wasn't special on its own -- it was the only item on this
list with downstream leverage (cheapens D, unblocks A, and is the seam G/H
would need if their scope grows). Actual order ended up C, B, D, A --
C shipped first since it turned out to be nearly free once checked
directly; A shipped last, deliberately, since it was blocked on B (a chain
with a value on the left of its first leg needs operand ordering solved
first) -- landed exactly at its predicted difficulty once its prerequisite
was actually in place. **D is the one lesson from this whole exercise worth
remembering going forward**: "looks cheap because a related item just
shipped" is a hypothesis to check against the actual code (does the target
class already have the pattern B/C proved, or does it override behavior
entirely, like `Contains` did?), not a difficulty estimate to trust on its
own -- D's own difficulty barely moved (2 either way), but the *reason*
moved entirely, from "reuse B's classifier" to "`Contains` never had
field-vs-field support at all, and neither did anything
flat-column-vs-flat-column."

**E adds a second, related lesson**: a difficulty-1 "just a registry
entry" item can still hide a real bug if it's the *first* instance of a
shape nothing before it exercised -- here, the first self-referencing
`RelatedObject`. This is now a pattern, not a one-off: both self-reference
cases tried so far (`Person.associations` as a `Collection`,
`Place.enclosed_by` as a `RelatedObject`) each broke on their first attempt,
in each mechanism's own previously-untested same-table-shadowing corner.
Worth checking proactively before registering any *future* self-referencing
relationship or collection, rather than waiting to find it by accident
again a third time.
