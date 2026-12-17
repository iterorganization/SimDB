from pathlib import Path
from unittest import mock

from simdb.cli.manifest import DataType
from simdb.database.models import Simulation
from simdb.imas.utils import FLOAT_MISSING_VALUE, INT_MISSING_VALUE, SimDBUrl


def test_create_simulation_without_manifest_creates_empty_sim():
    sim = Simulation(manifest=None)
    assert sim.id is None
    assert sim.uuid is None
    assert sim.alias is None
    assert sim.inputs == []
    assert sim.outputs == []
    assert sim.meta == []


@mock.patch("simdb.cli.manifest.DataObject")
@mock.patch("simdb.cli.manifest.Manifest")
def test_create_simulation_with_manifest(manifest_cls, data_object_cls):
    # Setup mock objects
    path = Path(__file__).absolute()
    manifest = manifest_cls()
    data_object = data_object_cls()
    data_object.type = DataType.FILE
    data_object.uri = SimDBUrl(f"file://{path}")
    manifest.inputs = [data_object]
    manifest.outputs = [data_object]
    manifest.metadata = {"description": "test description", "uploaded_by": "test user"}
    sim = Simulation(manifest=manifest)
    assert len(sim.inputs) == 1
    assert sim.inputs[0].type == DataType.FILE
    assert sim.inputs[0].uri == SimDBUrl(f"file://{path}")
    assert len(sim.outputs) == 1
    assert sim.outputs[0].type == DataType.FILE
    assert sim.outputs[0].uri == SimDBUrl(f"file://{path}")
    assert len(sim.meta) == 3
    meta = {m.element: m.value for m in sim.meta}
    assert meta == {
        "description": "test description",
        "status": "not validated",
        "uploaded_by": "test user",
    }


@mock.patch("simdb.cli.manifest.Manifest")
def test_manifest_metadata_without_a_valid_value_is_not_recorded(manifest_cls):
    manifest = manifest_cls()
    manifest.inputs = []
    manifest.outputs = []
    manifest.responsible_name = None
    manifest.metadata = {
        "description": "kept",
        "plasma": {"r0": float("nan"), "b0": 5.3},
        "ip": float("inf"),
        "te": FLOAT_MISSING_VALUE,
        "shot": INT_MISSING_VALUE,
    }

    sim = Simulation(manifest=manifest)

    assert {m.element: m.value for m in sim.meta} == {
        "description": "kept",
        "plasma.b0": 5.3,
        "status": "not validated",
    }
