import pytest

from dosetrack import units


@pytest.mark.parametrize("val,unit,expected", [
    (1.0, "Gy.m2", 1e4), (1.0, "Gym2", 1e4), (126.596, "dGy.cm2", 12.6596), (1.0, "cGy.cm2", 0.01),
    (1.0, "uGy.m2", 0.01), (1.0, "mGy.cm2", 1e-3), (5.0, "Gy.cm2", 5.0), (1.0, None, 1e4),
])
def test_dap(val, unit, expected):
    assert units.to_gycm2(val, unit) == pytest.approx(expected)


@pytest.mark.parametrize("val,unit,expected", [(30.573, "mGy", 0.030573), (2.0, "Gy", 2.0), (500, "uGy", 5e-4)])
def test_dose(val, unit, expected):
    assert units.to_gy(val, unit) == pytest.approx(expected)


@pytest.mark.parametrize("val,unit,expected", [(100, "mGycm", 100), (100, "mGy.cm", 100), (1, "Gy.cm", 1000),
                                               (100, "mGy.mm", 10)])
def test_dlp(val, unit, expected):
    assert units.to_mgycm(val, unit) == pytest.approx(expected)


def test_time():
    assert units.to_seconds(1500, "ms") == 1.5
    assert units.to_seconds(2, "min") == 120
