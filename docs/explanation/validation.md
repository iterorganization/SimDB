# Validation

Validation is how SimDB and a server decide whether a simulation is complete,
intact, and acceptable. There are three independent layers. For the commands,
see [Validate a simulation](../how-to/validate-a-simulation.md); for the server
settings, see [Configure validation](../how-to/operate-server/configure-validation.md).

## Integrity (checksums)

When a simulation is ingested, SimDB records a checksum for every input and
output: a SHA-1 hash for ordinary files, and a content hash derived from the
IMAS data for IMAS entries. During push and validation these checksums are
recomputed and compared. A mismatch means the data changed since it was
catalogued (or a file is missing), and the simulation will not validate.

This is the most common cause of validation failure: one of the data sources is
absent, or something changed after ingestion.

## Metadata schema

A server can require specific metadata through a `validation-schema.yaml` file,
expressed as [Cerberus](https://docs.python-cerberus.org/) rules. For example, a
server might require a string `description` field. Different servers can have
different rules, so a simulation that is valid for one server may not be valid
for another.

Inspect a server's schema with:

```bash
simdb remote SERVER schema
```

and check a local simulation against it before pushing with:

```bash
simdb simulation validate SERVER SIM_ID
```

Failing to provide a server's mandatory metadata is the second common cause of
validation failure.

## File-content validation

Optionally, a server can inspect the *contents* of data files with a file
validator. The validator currently available is the **IDS validator** (the
`imas-validator` package), which applies rulesets to IMAS data, for example
checking that mandatory IDS quantities are populated and values fall within
expected ranges.

File validation is configured server-side under `[file_validation]` (see
[Server configuration](../reference/server-configuration.md#file_validation))
and runs when the server is set to validate uploads automatically.

## When validation runs

- **On the client**, on demand, with `simdb simulation validate`. This runs
  integrity and metadata checks against the target server's rules before you
  push, so you can fix problems early.
- **On the server**, when `auto_validate` is enabled, uploaded simulations are
  validated automatically (including any configured file validation). With
  `error_on_fail` enabled, simulations uploaded through the v1.2 API that fail
  are rejected. Uploads through the v1.3 API are validated by a background
  worker after the ingestion has completed, and are kept whatever the outcome
  of that validation. `simdb simulation push_local` still checks the metadata
  on the client first, and does not push a simulation whose metadata fails
  (see [Push and pull](../how-to/push-pull.md#push-on-a-shared-file-system)).

The outcome is reflected in the simulation's
[status](concepts.md#status-and-lifecycle), and the result of every check is
stored in its validation report so it can be read back later.

### The validation report

The report is kept with the simulation but apart from its metadata, so only
the server can write it: a client cannot upload one, and the metadata schemas
never see it. Re-validating a simulation checks its metadata and replaces the
last report.

The report is a structured value, so a client can show how many tests
passed or which rule failed without parsing text. Every level, from the whole
simulation down to a single rule on one IDS, says whether it passed and how
many tests it ran. See [the validation report reference](../reference/validation-report.md)
for its fields.

When the validation cannot run at all, for example because the file validator
is misconfigured, the background validation of a v1.3 upload marks the
simulation failed and sets the report's `error`. Its watchers are not emailed,
because this is a problem for the operator rather than for them. A v1.2 upload
or a call to the `validate` endpoint is validated inside the request instead,
so the client gets a server error and nothing is stored.
