# Configure validation

A server can validate simulations automatically when they are uploaded:
checksums, a metadata schema, and optionally the contents of data files. For the
concepts, see [Validation](../../explanation/validation.md).

## Validate uploads automatically

In `app.cfg`:

```ini
[validation]
auto_validate = True
error_on_fail = True
```

- `auto_validate` runs validation (including any file validation) on every
  upload.
- `error_on_fail` rejects simulations that fail. It requires `auto_validate`.

Validation depends on the push command:

- `simdb simulation push` (v1.2) validates inside the request. `error_on_fail`
  rejects a failing simulation, and a validator that cannot run gives a server
  error.
- `simdb simulation push_local` (v1.3) validates in a
  [background worker](run-celery-workers.md) after ingestion. `error_on_fail`
  does not apply: the simulation is kept, and its watchers are emailed if it
  fails. The client checks the metadata before pushing. Give the worker the
  same `[validation]` and `[file_validation]` configuration as the server.

Read the outcome with `simdb remote REMOTE info SIM_ID`, or find failures with
`simdb remote REMOTE query status=failed`. With a shared response
[cache](../../reference/server-configuration.md#cache), a worker's result shows
once the cached response expires.

## Require metadata

Create `validation-schema.yaml` in the same directory as `app.cfg`, using
[Cerberus](https://docs.python-cerberus.org/) rules:

```yaml
description:
  required: true
  type: string
machine:
  required: true
  type: string
```

Clients can read the active schema with `simdb remote SERVER schema` and check
against it with `simdb simulation validate`.

## Validate file contents (IDS validator)

To check the contents of IMAS data files, enable a file validator. The
`ids_validator` uses the `imas-validator` package, which comes with the `server`
[extra](../../getting-started/installation.md#optional-extras).

```ini
[file_validation]
type = ids_validator
bundled_ruleset = True
apply_generic = True
rule_filter_ids = core_profiles
```

A rule must match every value of a filter, and generic rules are not selected
by `rule_filter_ids`. A filter that matches no rule passes with zero tests.

Validating a large dataset takes minutes, so set the worker's
[`task_soft_time_limit`](../../reference/server-configuration.md#celery) well
above the time needed for all outputs of a simulation.

See the
[file validation options](../../reference/server-configuration.md#file_validation)
for the full list, including custom rule directories and ruleset filters.
