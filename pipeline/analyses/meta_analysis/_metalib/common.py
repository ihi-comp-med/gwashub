"""Shared helpers for meta-analysis methods (pipeline/analyses/meta_analysis/<owner>/<method>/).

The method contract (see CONTRIBUTING.md):

    <command> --inputs inputs.json --params params.json --out OUT_DIR --log log.json

inputs.json: [{"id", "label", "path" (QC'd TSV in the GWASHub format: chr pos ea oa beta se p [eaf n ncase ncontrol rsid info]), "n_cases",
"n_controls", "n_total", "trait_type", "ancestry", "sex"}]. params.json: the method's own parameters (analysis.yaml).
A method must write OUT_DIR/meta_results.tsv.gz with at least  chr pos ea oa p n_studies  and either
beta + se or z; optional: rsid eaf n q het_p i2 direction. GWASHub's post-processing
(publish.py) then adds lead loci, forest-plot data, Manhattan/QQ plots and summary.json for every method.
Each method's own parameters, labels and help text are in its analysis.yaml.

Notes for whoever maintains this
- Every input has been through the same QC, so all datasets are on GRCh38 with ea = ALT of the same reference: the
  effect alleles already agree, and marker_id's sorted alleles are only a safeguard for methods' own orientation.
  An A/T or C/G SNP that a cohort reported on the other strand is not caught here (see harmonise_liftover's notes).
- load_study's sample size fallback, used only when a file has no N at all, is the study total (n_total, or cases +
  controls). It is not an effective N; a method that weights by N should use effective_n.
"""
import argparse
import json
import os
import re
import subprocess
import sys

import numpy as np
import pandas as pd

from _lib.plotting import lambda_gc

# Numbers in the tables GWASHub writes: 15 significant digits, so nothing the methods print (GWAMA: 6 decimals, METAL:
# EFFECT_PRINT_PRECISION) is lost; validation/01_gwama_default compares the results with GWAMA run by hand.
FLOAT_FORMAT = "%.15g"
RESULT_COLUMNS = ["chr", "pos", "rsid", "ea", "oa", "beta", "se", "z", "p", "n_studies", "n", "n_eff", "eaf", "q", "het_p", "i2",
                  "direction"]


def parse_args():
    ap = argparse.ArgumentParser()
    for a in ("--inputs", "--params", "--out", "--log"):
        ap.add_argument(a, required=True)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    with open(a.inputs) as f:
        specs = json.load(f)
    with open(a.params) as f:
        params = json.load(f)
    if len(specs) < 2:
        raise SystemExit("A meta-analysis needs at least 2 datasets")
    return a, specs, params


def load_study(spec, maf_min=0.0):
    """One QC'd dataset, filtered. Returns (DataFrame, info for the per-study table)."""
    df = pd.read_csv(spec["path"], sep="\t", dtype={"chr": str})
    info = {"id": spec["id"], "label": spec["label"], "variants_in": len(df)}
    # Every filter records how many variants it removed (shown per dataset with the results).
    n = len(df)
    df = df.dropna(subset=["beta", "se"])
    df = df[df["se"] > 0]
    # A BETA of -0.0 (in QC'd files written before harmonise_liftover normalised it) is 0: METAL's sample-size scheme
    # would otherwise count it as a negative effect, in the direction string and its overlap estimate.
    df["beta"] = df["beta"] + 0.0
    info["removed_missing_beta_se"] = n - len(df)
    lam = lambda_gc(df["p"]) if "p" in df else float("nan")
    info["lambda_gc"] = round(lam, 4) if np.isfinite(lam) else None
    if maf_min and "eaf" in df:
        n = len(df)
        maf = np.minimum(df["eaf"], 1 - df["eaf"])
        df = df[maf.isna() | (maf >= maf_min)]
        info["removed_maf"] = n - len(df)
    if "n" not in df or df["n"].isna().all():
        df["n"] = spec.get("n_total") or (spec.get("n_cases") or 0) + (spec.get("n_controls") or 0)
    info["variants_used"] = len(df)
    return df.reset_index(drop=True), info


def effective_n(df, spec):
    """Effective sample size per variant of a case/control dataset: 4 / (1/cases + 1/controls), so that an unbalanced
    study counts for what its data are worth. A quantitative trait, or a dataset without case and control counts, keeps N.
    From the counts, not by rescaling N, which may already be an effective N. Where the counts are the study's (the same
    for every variant) but N varies, each variant gets the share of the dataset's largest N that it has."""
    if spec.get("trait_type") == "quantitative":
        return df["n"]
    cases, controls = (pd.to_numeric(df[col], errors="coerce").fillna(spec.get(key) or np.nan) if col in df
                       else pd.Series(spec.get(key) or np.nan, index=df.index, dtype=float)
                       for col, key in (("ncase", "n_cases"), ("ncontrol", "n_controls")))
    neff = 4 / (1 / cases + 1 / controls)
    if cases.nunique() <= 1 and controls.nunique() <= 1:
        neff = neff * (df["n"] / df["n"].max()).fillna(1)
    return neff.where(neff > 0, df["n"])


def marker_id(df):
    """A study-independent marker name: chr:pos:allele1:allele2 with the alleles sorted, so the same
    variant matches across studies whichever allele each reports as effect allele. Indels match only when every
    dataset wrote them the same way; harmonise_liftover left-aligns and trims them, so they normally do."""
    a1 = np.where(df["ea"] < df["oa"], df["ea"], df["oa"])
    a2 = np.where(df["ea"] < df["oa"], df["oa"], df["ea"])
    return df["chr"].astype(str) + ":" + df["pos"].astype(int).astype(str) + ":" + pd.Series(a1, index=df.index) + ":" + pd.Series(a2, index=df.index)


def split_marker(markers):
    parts = markers.str.split(":", expand=True)
    return parts[0], parts[1].astype(int)


def sort_results(res):
    res = res.copy()
    res["_c"] = res["chr"].astype(str).map(lambda c: 23 if c == "X" else int(c) if str(c).isdigit() else 99)
    return res.sort_values(["_c", "pos"]).drop(columns="_c")


def say(msg):
    """A progress line on the method's console: the results page shows a running meta-analysis's last lines."""
    print(msg, flush=True)


def run_tool(cmd, console=None):
    """Run a program (GWAMA, METAL), passing its output through line by line as it prints (so it shows while it runs),
    and save it to console when given. Returns (exit code, all of its output)."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    seen = []
    for line in proc.stdout:
        seen.append(line)
        print(line, end="", flush=True)
    code, output = proc.wait(), "".join(seen)
    if console:
        with open(console, "w") as f:
            f.write("$ " + " ".join(cmd) + "\n\n" + output)
    return code, output


_COUNTER = re.compile(r"^\s*(Finding lambda\. )?Line: \d*\s*$")  # GWAMA's progress counter, every 10,000 lines


def tool_failed(name, code, output, where="", extra=""):
    """Stop the method after its program (GWAMA, METAL) failed, saying how that program ended: its own exit code, not
    the wrapper's, so an out-of-memory kill is named as one (the wrapper exits 137 then, which the runner explains too).
    The message has the program's last lines (progress counters left out) and anything in extra (e.g. its error file)."""
    lines = [ln for ln in output.splitlines() if ln.strip() and not _COUNTER.match(ln)]
    if code in (-9, 137):
        how = "was killed (signal 9), most likely because it ran out of memory"
    elif code < 0:
        how = f"was stopped by signal {-code}"
    elif code:
        how = f"exited with {code}"
    else:
        how = "finished without writing its results"
    msg = f"{name} {how}{where}."
    if lines:
        msg += "\nIts last output:\n" + "\n".join(lines[-12:])
    if extra:
        msg += "\n" + extra
    print(msg, file=sys.stderr, flush=True)
    raise SystemExit(137 if code in (-9, 137) else code if code > 0 else 1)


def write_results(res, out_dir):
    cols = [c for c in RESULT_COLUMNS if c in res.columns] + [c for c in res.columns if c not in RESULT_COLUMNS]
    sort_results(res)[cols].to_csv(os.path.join(out_dir, "meta_results.tsv.gz"), sep="\t", index=False,
                                   compression={"method": "gzip", "mtime": 0},  # no timestamp: re-runs give identical files
                                   float_format=FLOAT_FORMAT)


def write_log(path, method, verdict, metrics=None, messages=None, studies=None, files=None):
    """The method's log (like a QC step log). `studies` (optional): per-dataset rows for the results page.
    `files` (optional): [{"path", "label"}] for files the method wrote in OUT_DIR (e.g. the program's own logs),
    offered for download with the results."""
    with open(path, "w") as f:
        json.dump({"method": method, "verdict": verdict, "metrics": metrics or {}, "messages": messages or [],
                   **({"studies": studies} if studies is not None else {}),
                   **({"files": files} if files else {})}, f, indent=2, default=float)
