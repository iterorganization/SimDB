import numpy as np
import pytest

from simdb.imas.utils import FLOAT_MISSING_VALUE, INT_MISSING_VALUE
from simdb.remote.models import RangeValue, _array_to_range, is_invalid_number


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(float("nan"), id="nan"),
        pytest.param(float("inf"), id="inf"),
        pytest.param(float("-inf"), id="-inf"),
        pytest.param(FLOAT_MISSING_VALUE, id="imas-empty-float"),
        pytest.param(INT_MISSING_VALUE, id="imas-empty-int"),
        pytest.param(np.float64("nan"), id="numpy-nan"),
        pytest.param(np.int32(INT_MISSING_VALUE), id="numpy-imas-empty-int"),
    ],
)
def test_nan_inf_and_imas_empty_numbers_are_invalid(value):
    assert is_invalid_number(value)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(1.5, id="float"),
        pytest.param(3, id="int"),
        pytest.param(True, id="bool"),
        pytest.param("text", id="string"),
        pytest.param(None, id="none"),
        pytest.param(float(INT_MISSING_VALUE), id="imas-empty-int-as-float"),
    ],
)
def test_other_values_are_not_invalid_numbers(value):
    assert not is_invalid_number(value)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(float("nan"), id="nan"),
        pytest.param(FLOAT_MISSING_VALUE, id="imas-empty-float"),
    ],
)
def test_array_to_range_returns_scalars_unchanged(value):
    # API reads and patches of stored metadata go through _array_to_range, so it
    # must not rewrite scalars: ingest drops invalid ones before they are stored.
    assert _array_to_range(value) is value


def test_array_with_only_invalid_samples_is_not_recorded():
    assert _array_to_range(np.array([np.nan, FLOAT_MISSING_VALUE])) is None


def test_array_range_skips_invalid_samples():
    assert _array_to_range(np.array([np.nan, 1.0, 2.0, np.inf])) == RangeValue(
        min=1.0, max=2.0
    )
