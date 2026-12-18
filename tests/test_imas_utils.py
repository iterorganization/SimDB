from pathlib import Path

import pytest
from pydantic import TypeAdapter

from simdb.imas.utils import SimDBUrl, get_path_for_legacy_uri, imas_files

# Tests for simdb.imas.utils.imas_files.
#
# The checksum is computed by feeding the files into a single running hash
# in the order imas_files returns them, so that order must be deterministic
# and identical across platforms. Path.glob() does not sort, so imas_files
# sorts explicitly by file name. See utils.imas_files / imas.checksum.checksum.


def _make_files(directory, names):
    # Create files in an order that does not match the expected sorted order
    for name in names:
        (Path(directory) / name).write_bytes(b"")


def test_hdf5_files_sorted_by_name(tmp_path):
    names = [
        "equilibrium.h5",
        "core_profiles.h5",
        "master.h5",
        "summary.h5",
    ]
    _make_files(tmp_path, names)
    uri = SimDBUrl(f"imas:hdf5?path={tmp_path}")
    result = [p.name for p in imas_files(uri)]
    assert result == sorted(names)


def test_ascii_files_sorted_by_name(tmp_path):
    names = ["equilibrium.ids", "core_profiles.ids", "summary.ids"]
    _make_files(tmp_path, names)
    uri = SimDBUrl(f"imas:ascii?path={tmp_path}")
    result = [p.name for p in imas_files(uri)]
    assert result == sorted(names)


def test_hdf5_files_returns_absolute_paths(tmp_path):
    _make_files(tmp_path, ["core_profiles.h5"])
    uri = SimDBUrl(f"imas:hdf5?path={tmp_path}")
    result = imas_files(uri)
    assert all(p.is_absolute() for p in result)


@pytest.mark.parametrize(
    "uri",
    [
        "imas:hdf5?user=/imasdb;pulse=1;run=2;database=test;version=3",
        "imas:hdf5?user=/imasdb&pulse=1&run=2&database=test&version=3",
        "imas:hdf5?user=/imasdb;shot=1;run=2;database=test",
        "imas:?backend=hdf5&user=/imasdb&shot=1&run=2&database=test",
    ],
)
def test_legacy_uri_path(uri):
    path = get_path_for_legacy_uri(TypeAdapter(SimDBUrl).validate_python(uri))
    assert path == Path("/imasdb/test/3/1/2")


def test_legacy_mdsplus_uri_path_stops_at_version():
    uri = "imas:mdsplus?user=/imasdb;pulse=1;run=2;database=test"
    path = get_path_for_legacy_uri(TypeAdapter(SimDBUrl).validate_python(uri))
    assert path == Path("/imasdb/test/3")


def test_legacy_uri_rejects_shot_and_pulse():
    uri = "imas:hdf5?user=/imasdb;shot=1;pulse=1;run=2;database=test"
    with pytest.raises(ValueError, match="shot or pulse"):
        get_path_for_legacy_uri(TypeAdapter(SimDBUrl).validate_python(uri))
