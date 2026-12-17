"""Storing all array values in metadata (keep_values)."""

import json
import os
import shutil
import tempfile
from pathlib import Path

import numpy as np
import pytest
from conftest import HEADERS, TEST_PASSWORD, generate_simulation_data, has_flask

from simdb.config import Config
from simdb.imas.utils import FLOAT_MISSING_VALUE, INT_MISSING_VALUE
from simdb.json import CustomEncoder
from simdb.remote.app import create_app
from simdb.remote.models import (
    RangeValue,
    SimulationDataResponse,
    _array_to_range,
    drop_values,
)

SERIES = [1.0, 2.0, np.nan, FLOAT_MISSING_VALUE, 3.0]
SERIES_VALUES = [1.0, 2.0, None, None, 3.0]


def test_array_to_range_keeps_values_in_order():
    rv = _array_to_range(np.array(SERIES), keep_values=True)
    assert rv == RangeValue(min=1.0, max=3.0, values=SERIES_VALUES)


def test_array_to_range_keeps_empty_int_as_none():
    rv = _array_to_range([4, INT_MISSING_VALUE, 2], keep_values=True)
    assert rv == RangeValue(min=2.0, max=4.0, values=[4.0, None, 2.0])


def test_array_to_range_default_has_no_values():
    rv = _array_to_range(np.array(SERIES))
    assert rv == RangeValue(min=1.0, max=3.0)
    assert rv.values is None


def test_array_to_range_non_numeric_unchanged():
    assert _array_to_range(["a", "b"], keep_values=True) == ["a", "b"]


def test_range_value_serialises_values_only_when_kept():
    assert RangeValue(min=1, max=2).model_dump() == {"min": 1.0, "max": 2.0}
    assert json.loads(RangeValue(min=1, max=2).model_dump_json()) == {
        "min": 1.0,
        "max": 2.0,
    }
    kept = RangeValue(min=1, max=2, values=[1, None, 2])
    assert json.loads(kept.model_dump_json()) == {
        "min": 1.0,
        "max": 2.0,
        "values": [1.0, None, 2.0],
    }


def test_custom_encoder_writes_values():
    kept = RangeValue(min=1, max=2, values=[1, None, 2])
    assert json.loads(json.dumps({"x": kept}, cls=CustomEncoder)) == {
        "x": {"min": 1.0, "max": 2.0, "values": [1.0, None, 2.0]}
    }
    plain = RangeValue(min=1, max=2)
    assert json.loads(json.dumps({"x": plain}, cls=CustomEncoder)) == {
        "x": {"min": 1.0, "max": 2.0}
    }


def test_drop_values():
    kept = RangeValue(min=1, max=2, values=[1, 2])
    assert drop_values(kept) == RangeValue(min=1, max=2)
    assert drop_values({"min": 1, "max": 2, "values": [1, 2]}) == {
        "min": 1,
        "max": 2,
    }
    assert drop_values({"a": {"min": 1, "max": 2, "values": [1, 2]}}) == {
        "a": {"min": 1, "max": 2}
    }
    assert drop_values("text") == "text"


def _make_client(keep_values):
    config = Config()
    config.load()
    db_fd, db_file = tempfile.mkstemp()
    upload_dir = tempfile.mkdtemp()
    config.set_option("database.type", "sqlite")
    config.set_option("database.file", db_file)
    config.set_option("server.admin_password", TEST_PASSWORD)
    config.set_option("server.upload_folder", upload_dir)
    config.set_option("authentication.type", "None")
    config.set_option("server.copy_files", False)
    config.set_option("role.admin.users", "admin,admin2")
    if keep_values is not None:
        config.set_option("server.keep_values", keep_values)
    app = create_app(config=config, testing=True, debug=True)
    app.testing = True
    return app, db_fd, db_file, upload_dir


@pytest.fixture(params=[True, False, None], ids=["allowed", "refused", "unset"])
def server(request):
    if not has_flask:
        pytest.skip("Flask not installed")
    app, db_fd, db_file, upload_dir = _make_client(request.param)
    with app.test_client() as client:
        yield client, bool(request.param)
    os.close(db_fd)
    Path(db_file).unlink()
    shutil.rmtree(upload_dir)


def _post(client, keep_values):
    data = generate_simulation_data(
        metadata={"ip": _array_to_range(np.array(SERIES), keep_values=True)}
    )
    data.keep_values = keep_values
    rv = client.post(
        "/v1.2/simulations",
        json=data.model_dump(mode="json"),
        headers=HEADERS,
        content_type="application/json",
    )
    return data, rv


def _stored_ip(client, data):
    rv = client.get(f"/v1.2/simulation/{data.simulation.uuid.hex}", headers=HEADERS)
    assert rv.status_code == 200
    sim = SimulationDataResponse.model_validate(rv.json)
    return next(m.value for m in sim.metadata.root if m.element == "ip")


def test_upload_options_report_setting(server):
    client, allowed = server
    rv = client.get("/v1.2/upload_options", headers=HEADERS)
    assert rv.status_code == 200
    assert rv.json["keep_values"] is allowed


def test_upload_with_keep_values(server):
    client, allowed = server
    data, rv = _post(client, keep_values=True)
    if not allowed:
        assert rv.status_code == 400
        assert "keep array values" in rv.json["error"]
        return
    assert rv.status_code == 200
    ip = _stored_ip(client, data)
    assert ip == RangeValue(min=1.0, max=3.0, values=SERIES_VALUES)


def test_upload_without_keep_values(server):
    client, _ = server
    data, rv = _post(client, keep_values=False)
    assert rv.status_code == 200
    ip = _stored_ip(client, data)
    assert ip == RangeValue(min=1.0, max=3.0)
    assert ip.values is None


def test_range_query_ignores_values(server):
    client, allowed = server
    if not allowed:
        pytest.skip("values are only stored when the server allows it")
    data, rv = _post(client, keep_values=True)
    assert rv.status_code == 200
    found = client.get("/v1.2/simulations?ip=gt:0.5", headers=HEADERS)
    assert found.status_code == 200
    aliases = [r["alias"] for r in found.json["results"]]
    assert data.simulation.alias in aliases
    none = client.get("/v1.2/simulations?ip=gt:10", headers=HEADERS)
    assert data.simulation.alias not in [r["alias"] for r in none.json["results"]]
