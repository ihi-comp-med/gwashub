"""The Practice project's files (practice/) are consistent: their standard errors are those of log-odds ratios with the
cases, controls and allele frequencies given, so QC doesn't warn people following the guided tours about them."""
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

PRACTICE = Path(__file__).resolve().parents[2] / "practice"
FILES = json.loads((PRACTICE / "files.json").read_text())


@pytest.mark.parametrize("entry", FILES, ids=lambda e: e["file"])
def test_standard_errors_match_the_sample_size(entry):
    df = pd.read_csv(PRACTICE / entry["file"], sep="\t").rename(columns={v: k for k, v in entry["columns"].items()})
    assert (df["n"] == entry["n_cases"] + entry["n_controls"]).all()
    expected = np.sqrt((1 / entry["n_cases"] + 1 / entry["n_controls"]) / (2 * df["eaf"] * (1 - df["eaf"])))
    assert 0.95 < (df["se"] / expected).median() < 1.05
