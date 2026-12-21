import importlib.util
import os

import pytest

spec = importlib.util.spec_from_file_location("gwashub_ldsc", os.path.join(os.path.dirname(__file__), "ldsc.py"))
ldsc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ldsc)


@pytest.mark.parametrize("intercept, se, verdict", [
    (1.04, 0.01, "pass"),   # large polygenic study: clearly above 1, but under the limit
    (1.15, 0.02, "warn"),   # above the limit and well measured
    (1.15, 0.10, "pass"),   # above the limit, but within two standard errors of 1
    (1.15, None, "warn"),   # no standard error to excuse it
])
def test_warns_only_when_the_intercept_is_high_and_well_measured(intercept, se, verdict):
    got, messages = ldsc.judge({"intercept": intercept, "intercept_se": se}, 1.1)
    assert got == verdict
    assert bool(messages) == (intercept > 1.1)
    assert any("too uncertain" in m for m in messages) == (intercept > 1.1 and verdict == "pass")
