from unittest import mock

import imas
import numpy as np

from simdb.imas.metadata import load_imas_metadata


def test_imas_values_without_a_valid_value_are_not_recorded():
    summary = imas.IDSFactory(imas.dd_zip.latest_dd_version()).new("summary")
    summary.ids_properties.homogeneous_time = 1
    summary.time = np.array([0.0])
    summary.global_quantities.r0.value = float("nan")
    summary.global_quantities.ip.value = np.array([np.nan])
    summary.global_quantities.b0.value = np.array([5.3])
    entry = mock.Mock()
    entry.get.return_value = summary
    entry.list_all_occurrences.return_value = [0]

    metadata = load_imas_metadata({"summary": {}}, entry)

    assert "global_quantities.r0.value" not in metadata
    assert "global_quantities.ip.value" not in metadata
    assert metadata["global_quantities.b0.value"].min == 5.3
