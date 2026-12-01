# Query operators

`simdb simulation query` (local) and `simdb remote query` (remote) find
simulations by matching against their [metadata](manifest-format.md#metadata).
This page lists the available comparison operators. For worked examples, see
[Query simulations](../how-to/query-simulations.md).

## Constraint syntax

Each constraint has the form:

```
NAME=[modifier:]VALUE
```

- `NAME` is the metadata field to match. Nested fields use dotted names, for
  example `code.name`.
- `modifier` is one of the operators below. If omitted, equality (`eq`) is used.
- String comparisons with `eq`, `ne`, `in` and `ni` are case-insensitive:
  `machine=iter`, `machine=ITER` and `machine=in:Iter` all match `ITER`.
- Passing several constraints matches simulations that satisfy **all** of them
  (logical AND).

```bash
simdb simulation query code.name=SOLPS-ITER
simdb simulation query global_quantities.r0.value=gt:6 machine=ITER
simdb remote iter query machine=ITER
```

## Operators

These operators are available for both local and remote queries:

| Modifier | Meaning |
| --- | --- |
| `eq` | Equal to `VALUE`, ignoring case (the default when no modifier is given). |
| `ne` | Not equal to `VALUE`, ignoring case. |
| `in` | Text: contains `VALUE` (substring match), ignoring case. Number or range: `VALUE` lies within it (see below), never a substring match. |
| `ni` | The opposite of `in`. |
| `gt` | Greater than `VALUE`. |
| `ge` | Greater than or equal to `VALUE`. |
| `lt` | Less than `VALUE`. |
| `le` | Less than or equal to `VALUE`. |
| `exist` | The field exists, regardless of its value. Provide no value: `NAME=exist:`. |

### Range operators

These operators apply to a metadata value shaped as a range object with `min`
and `max` keys, for example `time: {min: 2.0, max: 8.5}`. The `a` prefix stands
for "any": the comparison succeeds if any value in the range satisfies it, which
is tested against the range's `max` (for `agt`/`age`) or `min` (for
`alt`/`ale`). They also work on a single number, such as
`global_quantities.r0.value`, where they give the same result as `gt`, `ge`,
`lt` and `le`. They work for both local and remote queries.

| Modifier | Meaning |
| --- | --- |
| `agt` | The range's `max` (or the single number) is greater than `VALUE`. |
| `age` | The range's `max` (or the single number) is greater than or equal to `VALUE`. |
| `alt` | The range's `min` (or the single number) is less than `VALUE`. |
| `ale` | The range's `min` (or the single number) is less than or equal to `VALUE`. |

The regular operators also work on a range, with a numeric `VALUE`. `eq`, `gt`,
`ge`, `lt` and `le` succeed only if **every** value in the range satisfies them,
so `eq:x` matches the same simulations as `ge:x le:x`: a range whose `min` and
`max` both equal `x`. `ne` is the opposite of `eq`: some value in the range
differs from `VALUE`. `in`/`ni` test whether `VALUE` lies inside or outside the
range (bounds included):

| Modifier | On a range |
| --- | --- |
| `eq` | `min >= VALUE` and `max <= VALUE` (every value equals `VALUE`) |
| `ne` | `min < VALUE` or `max > VALUE` (some value differs from `VALUE`) |
| `in` | `min <= VALUE <= max`; a single number must equal `VALUE` |
| `ni` | `VALUE < min` or `VALUE > max`; a single number must differ from `VALUE` |
| `gt` | The range's `min` is greater than `VALUE`. |
| `ge` | The range's `min` is greater than or equal to `VALUE`. |
| `lt` | The range's `max` is less than `VALUE`. |
| `le` | The range's `max` is less than or equal to `VALUE`. |

### Non-numeric values with `gt`, `ge`, `lt`, `le` and the `a` operators

If `VALUE` is not a number, for example `le:A`, these operators compare only
string metadata, alphabetically and ignoring case. Numbers and ranges never
match. This is useful for ISO dates, for example `run_date=ge:2026-01-01`.
Digits sort before letters, so `le:A` also matches a string such as
`2026-03-01`.

## Examples

```bash
# Exact match (eq is implied)
simdb simulation query responsible_name=j.smith

# Substring match, case-insensitive
simdb simulation query workflow.name=in:test

# Numeric comparison combined with an exact match
simdb simulation query global_quantities.r0.value=gt:6 machine=ITER

# Simulations that have a "sequence" metadata field at all
simdb simulation query sequence=exist:

# Range query: the time range's upper bound is above 5.0
simdb simulation query time=agt:5.0
```

Use `-m/--meta-data NAME` to add extra metadata columns to the output, and
`--uuid` to include the simulation UUID. See the [CLI reference](cli.md) for all
options.
