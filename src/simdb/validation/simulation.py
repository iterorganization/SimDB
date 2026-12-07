"""Validation of a simulation as a whole: its metadata and its data files.

The same checks run on the server for every API version, synchronously inside
the request in v1.2 and earlier and from a Celery worker for v1.3, so they are
kept here, independent of Flask.
"""

import time
from typing import List, Optional

from simdb.config import Config, ConfigError
from simdb.database.models.simulation import Simulation
from simdb.database.models.utils import FLATTEN_DICT_DELIM
from simdb.validation.file import find_file_validator
from simdb.validation.report import (
    VALIDATION_REPORT_KEY,
    FileReport,
    MetadataReport,
    ValidationReport,
)
from simdb.validation.validator import ValidationError, Validator


def validate_metadata(simulation: Simulation, config: Config) -> None:
    """Validate the metadata of SIMULATION against the configured schemas.

    :raise ValidationError: if the metadata does not satisfy a schema
    """
    for schema in Validator.validation_schemas(config, simulation):
        Validator(schema, config).validate(simulation)


TIME_LIMIT_REACHED = "Not validated: the validation time limit was reached"


def validate_files(
    simulation: Simulation, config: Config, deadline: Optional[float] = None
) -> List[FileReport]:
    """Validate the output files of SIMULATION with the configured file validator.

    Every output is checked, so the report covers all of them even when an
    early one fails. Does nothing unless ``file_validation.type`` names a
    validator.

    A file that is being validated cannot be interrupted: the IMAS-Validator
    records any exception raised inside a rule, a time limit included, as that
    rule's error and carries on. So the time limit is checked between files
    instead: once DEADLINE (a :func:`time.monotonic` value) has passed, the
    remaining files are reported as not validated and none of them is started.

    :return: the report of every file that was checked, failed or not
    :raise ConfigError: if ``file_validation.type`` names an unknown validator
    """
    validator_type = config.get_string_option("file_validation.type", default=None)
    if validator_type in (None, "none", ""):
        return []

    options = config.get_section("file_validation", default={})
    validator, validate_options = find_file_validator(validator_type, options)
    if validator is None:
        raise ConfigError(
            f"Invalid file validator specified in configuration: {validator_type}"
        )

    reports = []
    for output in simulation.outputs:
        if deadline is not None and time.monotonic() >= deadline:
            reports.append(FileReport(uri=str(output.uri), error=TIME_LIMIT_REACHED))
            continue
        try:
            report = validator.validate_uri(output.uri, validate_options)
        except ValidationError as err:
            report = FileReport(uri=str(output.uri), error=str(err))
        if report is not None:
            reports.append(report)
    return reports


def validate_simulation(
    simulation: Simulation, config: Config, deadline: Optional[float] = None
) -> ValidationReport:
    """Validate the metadata and then the output files of SIMULATION.

    Neither failure stops the other check, so the report always describes both.
    No file is started after DEADLINE; see :func:`validate_files`.

    :raise ConfigError: if the validation configuration is invalid
    """
    try:
        validate_metadata(simulation, config)
    except ValidationError as err:
        metadata = MetadataReport(error=str(err))
    else:
        metadata = MetadataReport()

    files = validate_files(simulation, config, deadline)
    return ValidationReport(metadata=metadata, files=files)


def discard_validation_report(simulation: Simulation) -> None:
    """Remove any validation report from the metadata of SIMULATION.

    Only this server's own validation may report an outcome, so a report that
    came with uploaded metadata (forged, or carried over from another server)
    is dropped, whether it was sent as one value or as flattened keys such as
    ``validation_report.passed``.
    """
    prefix = VALIDATION_REPORT_KEY + FLATTEN_DICT_DELIM
    for meta in simulation.meta:
        if meta.element == VALIDATION_REPORT_KEY or meta.element.startswith(prefix):
            simulation.remove_meta(meta.element)


def record_validation(simulation: Simulation, report: ValidationReport) -> None:
    """Store the outcome of a validation on SIMULATION.

    Sets the simulation status to passed or failed and keeps the report as
    structured metadata, so the result can be read back whether or not it
    passed.
    """
    simulation.status = (
        Simulation.Status.PASSED if report.passed else Simulation.Status.FAILED
    )
    discard_validation_report(simulation)
    simulation.set_meta(VALIDATION_REPORT_KEY, report.to_dict())
