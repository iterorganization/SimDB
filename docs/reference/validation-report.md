# Validation report

When a server validates a simulation it stores the result in the simulation's
`validation_report` metadata. This page describes the fields of that value. For
when and why validation runs, see [Validation](../explanation/validation.md).

## Example

```json
{
  "passed": false,
  "error": null,
  "tests": {"total": 89559, "passed": 69383, "failed": 20176},
  "metadata": {"passed": true, "error": null},
  "files": [
    {
      "uri": "imas:hdf5?path=/data/simdb/simulations/.../run",
      "passed": false,
      "error": null,
      "tests": {"total": 89559, "passed": 69383, "failed": 20176},
      "ids": [
        {
          "name": "core_profiles",
          "occurrence": 0,
          "passed": false,
          "tests": {"total": 89559, "passed": 69383, "failed": 20176},
          "rules": [
            {
              "name": "generic/core_profiles.py:validate_zeff",
              "passed": false,
              "tests": {"total": 59736, "passed": 40520, "failed": 19216},
              "message": "Effective charge zeff not consistent with ion square charge and density",
              "failed_nodes": 159216,
              "sample_nodes": ["profiles_1d[0]/zeff", "profiles_1d[1]/zeff"]
            }
          ]
        }
      ]
    }
  ]
}
```

## Fields

Every level carries `passed` and `tests`. `tests` has `total`, `passed` and
`failed` counts.

| Field | Description |
| --- | --- |
| `passed` | Whether the metadata and every file passed. |
| `error` | Set, with nothing else filled in, when the validation could not run at all. For example, the file validator is not installed on the worker, or the configuration names an unknown validator. It names the type of error only, because every user can read the report. The details are in the worker log. |
| `tests` | The test counts over every file. |
| `metadata.passed` | Whether the metadata satisfied the schemas. |
| `metadata.error` | The schema violations, when the metadata check failed. |
| `files[].uri` | The output file that was validated. |
| `files[].error` | Why the file could not be validated. A file the validator could not open has `error` set and no `ids`. A file that was not started because the validation time limit was reached has the error `Not validated: the validation time limit was reached`. |
| `files[].ids[]` | One entry per IDS occurrence, with its `name` and `occurrence`. |
| `files[].ids[].rules[].name` | The validation rule. |
| `files[].ids[].rules[].passed` | Whether every evaluation of the rule passed. A rule is evaluated once per node or time slice it covers, so it has test counts of its own. |
| `files[].ids[].rules[].message` | The reason of the first failure. |
| `files[].ids[].rules[].failed_nodes` | How many nodes the failures affect. |
| `files[].ids[].rules[].sample_nodes` | A few of the affected nodes. |

Rules that a rule filter excluded did not run, so they are not listed.

## Reading the report

The API returns the report with the rest of the simulation's metadata.
`simdb remote REMOTE info SIM_ID` prints it as a single value. When a background
validation fails, the email sent to watchers contains the report as text.

To find simulations by outcome, query their `status`, for example
`simdb remote query status=failed`. Queries match top-level metadata keys only,
so fields inside the report, such as `validation_report.passed`, cannot be
queried.
