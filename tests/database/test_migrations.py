import json
import pickle
import uuid
from unittest import mock

import numpy as np
import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

from simdb.database.database import (
    Confirm,
    DatabaseOutdatedError,
    DatabaseTooNewError,
    _alembic_config,
    check_migrations,
    get_local_db,
    run_migrations,
)
from simdb.imas.utils import FLOAT_MISSING_VALUE, INT_MISSING_VALUE


def test_migrations_initialize_outside_checkout(tmp_path, monkeypatch):
    """Alembic must locate its config and version scripts from the packaged
    migrations directory"""
    monkeypatch.chdir(tmp_path)
    engine = create_engine("sqlite:///:memory:")

    run_migrations(engine)

    assert check_migrations(engine)
    assert "simulations" in inspect(engine).get_table_names()


UNKNOWN_REVISION = "from_newer_simdb"
REVISION_BEFORE_METADATA_JSON = "9e9a4a7cd639"


def _migrated_engine(db_file, revision=None):
    """A database migrated to head, then optionally stamped with ``revision``."""
    engine = create_engine(f"sqlite:///{db_file}")
    run_migrations(engine)
    if revision is not None:
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE alembic_version SET version_num = :rev"), {"rev": revision}
            )
    return engine


def _local_config(db_file):
    config = mock.Mock()
    config.get_string_option.side_effect = lambda key, default=None: (
        str(db_file) if key == "db.file" else default
    )
    return config


def test_check_migrations_rejects_a_revision_from_a_newer_simdb(tmp_path):
    engine = _migrated_engine(tmp_path / "sim.db", UNKNOWN_REVISION)

    with pytest.raises(DatabaseTooNewError, match="newer version of SimDB"):
        check_migrations(engine)


def test_check_migrations_still_reports_an_older_revision_as_outdated(tmp_path):
    base = ScriptDirectory.from_config(_alembic_config()).get_base()
    engine = _migrated_engine(tmp_path / "sim.db", base)

    with pytest.raises(DatabaseOutdatedError):
        check_migrations(engine)


@mock.patch.object(Confirm, "ask")
def test_local_db_from_a_newer_simdb_explains_how_to_recover(ask, tmp_path):
    """#120: downgrading the client must not offer to migrate (and then crash)."""
    db_file = tmp_path / "sim.db"
    _migrated_engine(db_file, UNKNOWN_REVISION).dispose()

    with pytest.raises(DatabaseTooNewError) as excinfo:
        get_local_db(_local_config(db_file))

    assert not ask.called
    assert not (tmp_path / "backups").exists()
    message = str(excinfo.value)
    assert "newer version of SimDB" in message
    assert str(db_file) in message
    assert str(tmp_path / "backups") in message


def _migrate_pickled_metadata(tmp_path, values):
    """Store ``values`` as pickled metadata rows the way SimDB did before the
    metadata JSON column, run the remaining migrations and return the result."""
    engine = create_engine(f"sqlite:///{tmp_path / 'sim.db'}")
    run_migrations(engine, REVISION_BEFORE_METADATA_JSON)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO simulations (id, uuid, alias, datetime) "
                "VALUES (1, :uuid, 'jorek-case', '2026-01-01 00:00:00')"
            ),
            {"uuid": uuid.uuid4().hex},
        )
        for element, value in values.items():
            conn.execute(
                text(
                    "INSERT INTO metadata (sim_id, element, value) "
                    "VALUES (1, :element, :value)"
                ),
                {"element": element, "value": pickle.dumps(value)},
            )

    run_migrations(engine)

    with engine.connect() as conn:
        stored = conn.execute(text("SELECT metadata FROM simulations")).scalar_one()
    return json.loads(stored)


def test_metadata_migration_ranges_ignore_nan_inf_and_imas_empty_samples(tmp_path):
    """#189: one NaN sample must not turn the migrated range into [nan, nan]."""
    metadata = _migrate_pickled_metadata(
        tmp_path,
        {
            "global_quantities.li_3.value": np.array(
                [np.nan, -np.inf, 0.8, 1.2, np.inf]
            ),
            "global_quantities.ip.value": np.array([FLOAT_MISSING_VALUE, -2.0, 3.0]),
            "time_slice.boundary.type": np.array([INT_MISSING_VALUE, 1, 4]),
        },
    )

    assert metadata["global_quantities.li_3.value"] == {"min": 0.8, "max": 1.2}
    assert metadata["global_quantities.ip.value"] == {"min": -2.0, "max": 3.0}
    boundary_type = metadata["time_slice.boundary.type"]
    assert boundary_type == {"min": 1.0, "max": 4.0}
    assert all(isinstance(bound, float) for bound in boundary_type.values())


def test_metadata_migration_drops_arrays_without_valid_samples(tmp_path):
    """Matches ingest, which does not record arrays holding only empty values."""
    metadata = _migrate_pickled_metadata(
        tmp_path,
        {
            "global_quantities.li_3.value": np.array([np.nan, np.nan]),
            "global_quantities.ip.value": np.array([1.0, 2.0]),
        },
    )

    assert "global_quantities.li_3.value" not in metadata
    assert metadata["global_quantities.ip.value"] == {"min": 1.0, "max": 2.0}


def test_metadata_migration_keeps_string_lists(tmp_path):
    """Ingest stores the IDS names as a list of strings, which has no range."""
    metadata = _migrate_pickled_metadata(tmp_path, {"ids": ["summary", "equilibrium"]})

    assert metadata["ids"] == ["summary", "equilibrium"]


def test_metadata_migration_drops_nested_arrays_without_valid_samples(tmp_path):
    metadata = _migrate_pickled_metadata(
        tmp_path,
        {"code": {"li_3": np.array([np.nan]), "ip": np.array([1.0, 2.0])}},
    )

    assert metadata["code"] == {"ip": {"min": 1.0, "max": 2.0}}


@pytest.mark.parametrize(
    "value",
    [
        np.nan,
        np.inf,
        -np.inf,
        np.float64(np.nan),
        FLOAT_MISSING_VALUE,
        INT_MISSING_VALUE,
        np.int32(INT_MISSING_VALUE),
    ],
)
def test_metadata_migration_drops_scalars_without_a_valid_value(tmp_path, value):
    """Scalars are treated like single-sample arrays."""
    metadata = _migrate_pickled_metadata(
        tmp_path, {"global_quantities.li_3.value": value, "ip": 2.5}
    )

    assert metadata == {"ip": 2.5}


def test_metadata_migration_drops_containers_left_without_valid_values(tmp_path):
    metadata = _migrate_pickled_metadata(
        tmp_path,
        {
            "code": {"li_3": np.nan},
            "tags": ["kept", np.nan, None],
            "empty_after_filter": np.array([np.nan], dtype=object),
            "ip": 2.5,
        },
    )

    assert metadata == {"tags": ["kept", None], "ip": 2.5}
