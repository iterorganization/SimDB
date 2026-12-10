# Validation report

When a server validates a simulation it stores the result with the simulation,
apart from its metadata. This page describes the fields of that report. For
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
| `error` | Set when the validation could not run at all, such as an unknown validator. Names only the error type; details are in the worker log. Watchers are not emailed. |
| `tests` | The test counts over every file. |
| `metadata.passed` | Whether the metadata satisfied the schemas. |
| `metadata.error` | The schema violations, when the metadata check failed. |
| `files[].uri` | The output file that was validated. |
| `files[].error` | Why the file could not be validated, such as it could not be opened or the time limit was reached. Such a file has no `ids`. |
| `files[].ids[]` | One entry per IDS occurrence, with its `name` and `occurrence`. |
| `files[].ids[].rules[].name` | The validation rule. |
| `files[].ids[].rules[].passed` | Whether every evaluation of the rule passed. A rule runs once per node or time slice, so it has its own test counts. |
| `files[].ids[].rules[].message` | The reason of the first failure. |
| `files[].ids[].rules[].failed_nodes` | How many nodes the failures affect. |
| `files[].ids[].rules[].sample_nodes` | A few of the affected nodes. |

Rules that a rule filter excluded did not run, so they are not listed.

## Reading the report

`GET /simulation/SIM_ID` returns the report in its `validation` field (empty if
never validated). `simdb remote REMOTE info SIM_ID` prints a summary, and
`simdb simulation pull` keeps the report locally. Failure emails include it as
text.

The report cannot be queried; query `status` instead, for example
`simdb remote query status=failed`.
