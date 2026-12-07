import json
from pathlib import Path
from traceback import StackSummary
from types import SimpleNamespace
from unittest import mock

import imas
import numpy as np
import pytest
from imas_validator.rules.data import IDSValidationRule
from imas_validator.validate.result import (
    IDSValidationResult,
    IDSValidationResultCollection,
)
from imas_validator.validate_options import ValidateOptions

from simdb.cli.manifest import Manifest
from simdb.config import Config
from simdb.database.models import Simulation
from simdb.imas.utils import SimDBUrl
from simdb.validation import VALIDATION_REPORT_KEY
from simdb.validation.file import ids_validator
from simdb.validation.file.ids_validator import IdsValidator
from simdb.validation.report import (
    FileReport,
    IdsReport,
    RuleReport,
    ValidationCounts,
)
from simdb.validation.simulation import TIME_LIMIT_REACHED, validate_files
from simdb.validation.validator import Validator

URI = "imas:hdf5?path=/data/run"


RULESET = "simdb_test"

RULES = """\
@validator("core_profiles")
def validate_zeff(ids):
    for profiles_1d in ids.profiles_1d:
        assert profiles_1d.zeff >= 1, "zeff below 1"


@validator("core_profiles")
def validate_missing(ids):
    {}["zeff"]
"""


@pytest.fixture
def rule_dir(tmp_path):
    """A ruleset of our own, so the outcome does not depend on the bundled rules."""
    ruleset = tmp_path / "rules" / RULESET
    ruleset.mkdir(parents=True)
    (ruleset / "core_profiles.py").write_text(RULES)
    return ruleset.parent


@pytest.fixture
def dataset(tmp_path):
    """A core_profiles IDS whose zeff is below 1 at one node of the second slice."""
    path = tmp_path / "run"
    with imas.DBEntry(f"imas:hdf5?path={path}", "w") as entry:
        core_profiles = entry.factory.core_profiles()
        core_profiles.ids_properties.homogeneous_time = 1
        core_profiles.time = [0.0, 1.0]
        core_profiles.profiles_1d.resize(2)
        for profiles_1d, zeff in zip(
            core_profiles.profiles_1d, ([1.5, 1.5], [1.5, 0.5])
        ):
            profiles_1d.grid.rho_tor_norm = [0.0, 1.0]
            profiles_1d.zeff = zeff
        entry.put(core_profiles)
    return path


@pytest.mark.parametrize(
    "uri",
    ["imas:hdf5?path={}", "imas://uda.example.org:3090/uda?path={}&backend=hdf5"],
    ids=["local", "remote"],
)
def test_ids_validator_reports_each_rule_of_the_local_dataset(rule_dir, dataset, uri):
    uri = uri.format(dataset)
    validator = IdsValidator()
    options = validator.configure(
        {
            "rulesets": RULESET,
            "extra_rule_dirs": str(rule_dir),
            "bundled_ruleset": False,
            "apply_generic": False,
        }
    )

    report = validator.validate_uri(SimDBUrl(uri), options)

    zeff = RuleReport(
        f"{RULESET}/core_profiles.py:validate_zeff",
        ValidationCounts(1, 1),
        message="zeff below 1",
        failed_nodes=1,
        sample_nodes=["profiles_1d[1]/zeff"],
    )
    # A rule that raised has no message of its own, so the exception is the reason.
    missing = RuleReport(
        f"{RULESET}/core_profiles.py:validate_missing",
        ValidationCounts(0, 1),
        message="KeyError: 'zeff'",
    )
    assert report == FileReport(
        uri=uri, ids=[IdsReport("core_profiles", 0, [zeff, missing])]
    )
    assert f"FAILED {missing.name}: KeyError: 'zeff'" in report.text


def _rule_result(name, ids, success, msg="", nodes=(), exc=None):
    """An IDSValidationResult as the validator's ResultCollector builds it.

    IDS None is a rule that failed before it was bound to an IDS, which a real
    dataset does not readily produce.
    """

    def rule(ids):
        pass

    rule.__name__ = name
    key = (ids, np.int32(0))
    return IDSValidationResult(
        success=success,
        msg=msg,
        rule=IDSValidationRule(Path(RULESET, "rules.py"), rule, ids or "pf_active"),
        idss=[] if ids is None else [key],
        tb=StackSummary(),
        nodes_dict={} if ids is None else {key: set(nodes)},
        exc=exc,
    )


def _file_report(*results):
    return ids_validator._file_report(
        URI,
        IDSValidationResultCollection(
            results=list(results),
            coverage_dict={},
            validate_options=ValidateOptions(),
            imas_uri=URI,
        ),
    )


def test_file_report_groups_results_per_ids_and_rule():
    nodes = [f"profiles_1d[{i}]/zeff" for i in range(12)]
    report = _file_report(
        _rule_result("validate_zeff", "core_profiles", True),
        _rule_result("validate_zeff", "core_profiles", False, "zeff bad", nodes),
        _rule_result("validate_time", "core_profiles", True),
        _rule_result("validate_time", "equilibrium", True),
        _rule_result("validate_empty", "equilibrium", False, "", [""]),
    )

    assert report.tests == ValidationCounts(3, 2)
    json.dumps(report.to_dict())  # no numpy types left behind
    core_profiles, equilibrium = report.ids
    assert type(core_profiles.occurrence) is int
    assert (core_profiles.name, core_profiles.occurrence) == ("core_profiles", 0)
    zeff = next(
        rule for rule in core_profiles.rules if rule.name.endswith(":validate_zeff")
    )
    assert (zeff.tests, zeff.message) == (ValidationCounts(1, 1), "zeff bad")
    assert zeff.failed_nodes == 12
    assert len(zeff.sample_nodes) == ids_validator.NODES_SHOWN
    assert set(zeff.sample_nodes) < set(nodes)
    empty = next(
        rule for rule in equilibrium.rules if rule.name.endswith(":validate_empty")
    )
    assert (empty.passed, empty.failed_nodes, empty.sample_nodes) == (False, 0, [])


def test_file_report_fails_the_file_for_a_failure_without_an_ids():
    """A rule that crashed before it was bound to an IDS still fails the file,
    without discarding the other rules that ran."""
    unbound = _rule_result("rule_x", None, False, exc=IndexError("out of range"))

    report = _file_report(_rule_result("rule_a", "pf_active", True), unbound)

    assert report.passed is False
    assert report.error == f"{RULESET}/rules.py:rule_x: IndexError: out of range"
    assert [(ids.name, ids.passed) for ids in report.ids] == [("pf_active", True)]


def test_metadata_schemas_do_not_see_an_earlier_validation_report():
    """Re-validating checks the metadata, not the report the server stored."""
    config = Config()
    simulation = Simulation(Manifest())
    simulation.set_meta(VALIDATION_REPORT_KEY, {"passed": True})
    validator = Validator({VALIDATION_REPORT_KEY: {"type": "string"}}, config)

    validator.validate(simulation)

    assert simulation.meta_dict()[VALIDATION_REPORT_KEY] == {"passed": True}


def test_validate_files_starts_no_file_after_the_deadline():
    """A file in progress cannot be interrupted, so once the deadline has
    passed the remaining files are reported as not validated rather than the
    whole report being lost to the task's time limit."""
    config = Config()
    config.set_option("file_validation.type", "ids_validator")
    outputs = [SimpleNamespace(uri=SimDBUrl(f"{URI}{n}")) for n in range(2)]
    simulation = SimpleNamespace(outputs=outputs)
    validator = mock.MagicMock()
    validator.validate_uri.side_effect = lambda uri, _: FileReport(uri=str(uri))

    with mock.patch(
        "simdb.validation.simulation.find_file_validator",
        return_value=(validator, "options"),
    ), mock.patch("simdb.validation.simulation.time.monotonic", side_effect=[0, 100]):
        reports = validate_files(simulation, config, deadline=50)

    validator.validate_uri.assert_called_once_with(outputs[0].uri, "options")
    assert [report.error for report in reports] == [None, TIME_LIMIT_REACHED]
