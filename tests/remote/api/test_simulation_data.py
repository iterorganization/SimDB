"""Tests for the /simulation/<sim_id>/data endpoint helpers."""

import imas
import pytest
from imas.ids_defs import IDS_TIME_MODE_HOMOGENEOUS

from simdb.remote.apis.v1_3 import simulation_data


@pytest.fixture
def summary_entry(tmp_path):
    """Write a minimal summary IDS to HDF5, return a read-mode DBEntry."""
    uri = f"imas:hdf5?path={tmp_path}"
    with imas.DBEntry(uri, "x") as entry:
        summary = entry.factory.new("summary")
        summary.ids_properties.homogeneous_time = IDS_TIME_MODE_HOMOGENEOUS
        summary.global_quantities.ip.value = [1.5e6]
        summary.time = [0.0]
        entry.put(summary)
    return imas.DBEntry(uri, "r")


def test_get_ids_node_returns_correct_value(summary_entry):
    """Happy path: _get_ids_node returns the real IDSPrimitive with correct value."""
    with summary_entry as entry:
        node = simulation_data._get_ids_node(
            entry, "summary", 0, "global_quantities/ip/value"
        )

    assert node.has_value
    assert list(node.value) == [1.5e6]
    assert node.metadata.units == "A"


def test_get_ids_node_with_dd_version_returns_converted_value(summary_entry):
    """convert_ids round-trip with matching dd_version preserves value."""
    with summary_entry as entry:
        stored_version = entry.factory.version
        node = simulation_data._get_ids_node(
            entry,
            "summary",
            0,
            "global_quantities/ip/value",
            dd_version=stored_version,
        )

    assert node.has_value
    assert list(node.value) == [1.5e6]


@pytest.fixture
def summary_entry_with_time(tmp_path):
    """Summary IDS whose time base is not 0..N-1, so an index cannot pass for it."""
    uri = f"imas:hdf5?path={tmp_path}"
    with imas.DBEntry(uri, "x") as entry:
        summary = entry.factory.new("summary")
        summary.ids_properties.homogeneous_time = IDS_TIME_MODE_HOMOGENEOUS
        summary.global_quantities.ip.value = [1.0e6, 2.0e6, 3.0e6]
        summary.time = [1.5, 2.5, 4.0]
        entry.put(summary)
    return imas.DBEntry(uri, "r")


@pytest.mark.parametrize("with_dd_version", [False, True])
def test_coordinates_keep_time_with_and_without_dd_version(
    summary_entry_with_time, with_dd_version
):
    """The time coordinate must be the stored time, also after DD conversion."""
    with summary_entry_with_time as entry:
        dd_version = entry.factory.version if with_dd_version else None
        node = simulation_data._get_ids_node(
            entry,
            "summary",
            0,
            "global_quantities/ip/value",
            dd_version=dd_version,
        )
        coords = simulation_data._get_coordinates(node, "summary")

    assert len(coords) == 1
    assert coords[0].name == "summary/time"
    assert coords[0].units == "s"
    assert coords[0].data == [1.5, 2.5, 4.0]
