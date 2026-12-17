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


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(np.array([INT_MISSING_VALUE, 0, 1]), id="numpy"),
        pytest.param([0, 1], id="list"),
    ],
)
def test_integer_array_range_keeps_integer_bounds(value):
    """IMAS INT_1D quantities, such as summary boundary.type, are integers."""
    value_range = _array_to_range(value)

    assert value_range == RangeValue(min=0, max=1)
    assert isinstance(value_range.min, int)
    assert isinstance(value_range.max, int)


def test_mixed_int_and_float_array_range_has_float_bounds():
    value_range = _array_to_range([0, 1.5])

    assert value_range == RangeValue(min=0.0, max=1.5)
    assert isinstance(value_range.min, float)


def test_stored_integer_range_stays_integer():
    value_range = RangeValue.model_validate({"min": 0, "max": 1})

    assert isinstance(value_range.min, int)
    assert isinstance(value_range.max, int)
