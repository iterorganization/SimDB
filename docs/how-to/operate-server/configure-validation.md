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

How the upload is validated depends on the command used to push it:

- `simdb simulation push` (v1.2 API) is validated inside the request.
  `error_on_fail` rejects a simulation that fails. If the file validator cannot
  run, for example because it is not installed, the request fails with a server
  error.
- `simdb simulation push_local` (v1.3 API) is validated by a
  [background worker](run-celery-workers.md) after the ingestion has completed.
  `error_on_fail` does not apply, so the server keeps the simulation whatever the
  outcome. The client still checks the metadata against the server's schemas
  before it pushes, and stops if the metadata fails.

For `push_local`, give the worker the same `[validation]` and
`[file_validation]` configuration as the server. When the IDS validator is
enabled, install the `imas-validator` extra on the worker too.

To read the outcome, run `simdb remote REMOTE info SIM_ID`. To find simulations
that failed, run `simdb remote REMOTE query status=failed`. The
[validation report reference](../../reference/validation-report.md) lists what
the stored report contains. If the server has a shared response
[cache](../../reference/server-configuration.md#cache), a result recorded by the
worker shows only once the cached response for the simulation expires.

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
`ids_validator` requires the `imas-validator`
[extra](../../getting-started/installation.md#optional-extras).

```ini
[file_validation]
type = ids_validator
bundled_ruleset = True
apply_generic = True
rule_filter_ids = core_profiles
```

The rule filters select the rules to run. `rule_filter_ids` keeps only the
rules written for the given IDS, and a rule must match every listed value, so
`rule_filter_ids = core_profiles,equilibrium` runs only rules that cover both
IDSs. Generic rules that apply to every IDS are not selected by an IDS filter.
A filter that matches no rule makes the validation pass with zero tests: the
stored report has `"tests": {"total": 0, ...}`.

Validating a large dataset takes minutes, because the validator loads every
IDS and evaluates the rules on each time slice. A worker validates each output
file in turn and cannot stop part-way through one. Set the worker's
[`task_soft_time_limit`](../../reference/server-configuration.md#celery) well
above the time needed to validate all the outputs of a simulation. Files that
have not been started a minute before the limit are recorded as not validated.

See the
[file validation options](../../reference/server-configuration.md#file_validation)
for the full list, including custom rule directories and ruleset filters.
