"""QC runs and meta-analyses as jobs.

Each job is described by a spec (see pipeline/runner/jobspec.py) and leaves result.json in its
output location. GWASHUB_JOBS picks where it runs:
  local  a thread in this process (development; tests run it inline);
  batch  AWS Batch. A QC run is one job per group of consecutive steps that share an image, each in
         that image, submitted one at a time: the worker submits the next group when a job succeeds, the group
         its hand-over names (after a block, straight to the report's, so the groups between never start a
         machine). A meta-analysis is one job. Batch state changes reach an SQS queue through EventBridge, and
         the worker (gwashub_api.worker) calls handle_batch_event to record them.
"""
import json
import logging
import os
import re
import tempfile
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from sqlalchemy import func, select

from gwashub_api import services, storage
from gwashub_api.config import settings
from gwashub_api.db import SessionLocal
from gwashub_api.models import Dataset, MetaAnalysis, QCRun

log = logging.getLogger(__name__)
_pool = None


def pool():
    global _pool
    if _pool is None:
        _pool = ThreadPoolExecutor(max_workers=settings().max_workers, thread_name_prefix="gwashub-job")
    return _pool


def _in_background(fn, *args):
    if settings().inline_jobs:
        fn(*args)
    else:
        pool().submit(fn, *args)


def now():
    return datetime.now(timezone.utc)


def status_from_result(result: dict) -> str:
    if result["status"] != "completed":
        return "failed"
    return {"pass": "passed", "warn": "review", "fail": "failed"}[result["overall_verdict"]]


def dataset_params(ds: Dataset) -> dict:
    return {"column_mapping": ds.column_mapping, "build": ds.build, "ancestry": ds.ancestry, "effect_type": ds.effect_type,
            "n_cases": ds.n_cases, "n_controls": ds.n_controls, "n_total": ds.n_total,
            "trait_type": services.trait_type(ds.project, ds.phenotype), "cohort": ds.cohort, "phenotype": ds.phenotype, "sex": ds.sex}


def latest_completed_run(ds: Dataset) -> QCRun | None:
    for r in reversed(ds.runs):
        if r.status == "completed" and r.result:
            return r
    return None


# ---------- specs ----------

def qc_spec(db, run: QCRun) -> dict:
    from pipeline.runner.pipeline import entries_from_dicts, plan_groups, resolve
    ds, pv = run.dataset, run.pipeline_version
    groups = plan_groups(resolve(entries_from_dicts(pv.steps), services.catalog(), images=services.images()))
    return {"kind": "qc", "run_id": run.id, "input": ds.storage_path, "params": dataset_params(ds), "steps": pv.steps,
            "resources": services.resource_locations(db, pv), "output": run.run_dir, "groups": groups,
            "images": {g["image"]: settings().images.get(g["image"], {}).get("uri", "local") for g in groups}}


def meta_spec(db, ma: MetaAnalysis) -> dict:
    inputs = []
    for did in ma.dataset_ids:
        ds = db.get(Dataset, did)
        run = latest_completed_run(ds) if ds else None
        if not run:
            raise RuntimeError(f"dataset {did} has no completed QC run")
        inputs.append({"id": ds.id, "label": f"{ds.cohort} · {ds.ancestry} · {ds.sex}", "loc": storage.join(run.run_dir, "gwas_qc.tsv"),
                       "cohort": ds.cohort, "phenotype": ds.phenotype, "n_cases": ds.n_cases, "n_controls": ds.n_controls,
                       "n_total": ds.n_total, "trait_type": services.trait_type(ds.project, ds.phenotype),
                       "ancestry": ds.ancestry, "sex": ds.sex, "qc_run_id": run.id})
    from gwashub_api.routers.meta import normalise
    s = normalise(ma.settings)
    image = meta_image(s["method"])
    # The 1000 Genomes LD panels (resources/build/kg1000_b38.sh) for clumping the lead loci: the chosen super-population's
    # and the others', which bound loci whose lead has no LD partner in the chosen one.
    # Plus the genes (genes_b38.tsv.gz) for the locus plots' gene track and each locus's nearest genes.
    panels = {k: r.storage_path for k, r in services.latest_resources(db, ma.project_id).items()
              if k.startswith("1kg_b38_") or k == "genes_b38.tsv.gz"}
    return {"kind": "meta", "meta_id": ma.id, "method": s["method"], "inputs": inputs, "params": s["params"].get(s["method"], {}),
            "common": s["common"], "resources": panels, "output": ma.run_dir,
            "images": {image: settings().images.get(image, {}).get("uri", "local")}}


def meta_image(method_key: str) -> str:
    from pipeline.runner.catalog import load_analyses
    md = load_analyses().get(method_key)
    return md.image if md else "gwashub/base"


def meta_compute(method_key: str) -> dict:
    """The Batch job size for a method: its analysis.yaml compute: over the defaults."""
    from pipeline.runner.catalog import DEFAULT_COMPUTE, load_analyses
    md = load_analyses().get(method_key)
    return {**DEFAULT_COMPUTE, **(md.compute if md else {})}


# ---------- starting jobs ----------

def start_qc(run_id: int):
    """Call after the QCRun is committed."""
    db = SessionLocal()
    try:
        run = db.get(QCRun, run_id)
        run.run_dir = storage.location("results", f"qc/{run.dataset.project_id}/{run.dataset_id}/{run.id}-{storage.stamp()}")
        spec = qc_spec(db, run)
        titles = services.step_titles()
        run.progress = [{"key": s["step"], "title": titles.get(s["step"], s["step"]), "state": "queued"} for s in spec["steps"]]
        db.commit()
        if settings().jobs == "batch":
            _put_spec(spec)
            run.batch_job_id = _submit_qc_group(spec, run.id, 0)
            db.commit()
        else:
            _in_background(_run_qc_locally, run.id, spec)
    except Exception as e:
        db.rollback()
        _fail_qc(db, run_id, f"Could not start QC: {e}\n{traceback.format_exc()[-1500:]}")
    finally:
        db.close()


def start_meta(meta_id: int):
    db = SessionLocal()
    try:
        ma = db.get(MetaAnalysis, meta_id)
        ma.run_dir = storage.location("results", f"meta/{ma.project_id}/{ma.id}-{storage.stamp()}")
        spec = meta_spec(db, ma)
        db.commit()
        if settings().jobs == "batch":
            ma.batch_job_id = _submit_batch(spec, f"gwashub-meta-{ma.id}", meta_image(spec["method"]), compute=meta_compute(spec["method"]),
                                           meta=True)
            db.commit()
        else:
            _in_background(_run_meta_locally, ma.id, spec)
    except Exception as e:
        db.rollback()
        _fail_meta(db, meta_id, f"Could not start the meta-analysis: {e}")
    finally:
        db.close()


def _batch():
    import boto3
    if not hasattr(_batch, "client"):
        _batch.client = boto3.client("batch", region_name=settings().aws_region)
    return _batch.client


def _put_spec(spec: dict) -> str:
    spec_loc = storage.join(spec["output"], "spec.json")
    bucket, key = storage.split_s3(spec_loc)
    storage._s3().put_object(Bucket=bucket, Key=key, Body=json.dumps(spec, default=str).encode(), ContentType="application/json")
    return spec_loc


def _submit_batch(spec: dict, name: str, image: str, extra_args=(), put_spec=True, compute: dict | None = None,
                  meta=False) -> str:
    """image_cfg may name its own job queue (x86-64 images run on their own compute environment) and, for
    meta-analyses (meta=True), an On-Demand one (meta_job_queue): a meta-analysis runs for hours and a Spot reclaim
    would restart it from the beginning."""
    image_cfg = settings().images.get(image)
    if not image_cfg:
        raise RuntimeError(f"No Batch job definition for image {image}; deploy it first (pipeline/images)")
    spec_loc = _put_spec(spec) if put_spec else storage.join(spec["output"], "spec.json")
    overrides = {"command": ["python", "-m", "pipeline.runner.aws.batch_entry", spec_loc, *extra_args]}
    if compute:
        overrides["resourceRequirements"] = [{"type": "VCPU", "value": str(compute["vcpus"])},
                                             {"type": "MEMORY", "value": str(int(compute["memory_gb"] * 1024))}]
    queue = (meta and image_cfg.get("meta_job_queue")) or image_cfg.get("job_queue") or settings().batch_queue
    r = _batch().submit_job(jobName=name, jobQueue=queue,
                            jobDefinition=image_cfg["job_definition"], containerOverrides=overrides,
                            tags={"gwashub": name})
    log.info("Submitted %s (%s) as Batch job %s", name, image, r["jobId"])
    return r["jobId"]


def _submit_qc_group(spec: dict, run_id: int, k: int) -> str:
    """The job for group k of a QC run (its spec.json already written). Returns the job id."""
    g = spec["groups"][k]
    return _submit_batch(spec, f"gwashub-qc-{run_id}-g{k}", g["image"], ["--group", str(k)], put_spec=False, compute=g.get("compute"))


def next_qc_group(db, run: QCRun) -> str:
    """After a QC job that didn't finish the run: submit the group its hand-over names (state.json next_group)."""
    state_loc = storage.join(run.run_dir, "_state", "state.json")
    if not storage.exists(state_loc):
        raise RuntimeError("The job finished without writing result.json or a hand-over for the next group")
    nxt = json.loads(storage.read_bytes(state_loc)).get("next_group")
    if nxt is None:
        raise RuntimeError("The job finished without writing result.json, and its hand-over names no next group")
    spec = json.loads(storage.read_bytes(storage.join(run.run_dir, "spec.json")))
    run.batch_job_id = _submit_qc_group(spec, run.id, nxt)
    db.commit()
    return f"qc run {run.id}: submitted group {nxt}"


# ---------- stopping ----------

class Stopped(Exception):
    """Raised in a local run when someone stops it."""


STOPPABLE = ("queued", "running")


def stop_qc(db, run: QCRun, by: str):
    """Stop a QC run that is queued or running: its Batch job is terminated (on AWS) or it ends at the next step
    (locally), it is recorded as stopped, and later events for it are ignored. The dataset goes back to pending, so QC
    can be started again. The caller commits."""
    run.status, run.finished_at, run.error = "stopped", now(), f"Stopped by {by}."
    run.progress = [{**p, "state": "skipped"} if p.get("state") in ("queued", "running") else p for p in (run.progress or [])]
    run.dataset.status = "pending"
    if settings().jobs == "batch" and run.batch_job_id:
        try:  # cancels a job still waiting for a machine, stops a running one; a job that already ended is left alone
            _batch().terminate_job(jobId=run.batch_job_id, reason=f"Stopped by {by}"[:200])
        except Exception as e:
            log.warning("Could not terminate Batch job %s of run %s: %s", run.batch_job_id, run.id, e)


def stop_meta(ma: MetaAnalysis, by: str):
    """Stop a queued or running meta-analysis: its Batch job is terminated (on AWS), it is recorded as stopped, and later
    events for it are ignored. Locally the method runs to the end, but its result isn't recorded. The caller commits."""
    ma.status, ma.finished_at, ma.error = "stopped", now(), f"Stopped by {by}."
    if settings().jobs == "batch" and ma.batch_job_id:
        try:
            _batch().terminate_job(jobId=ma.batch_job_id, reason=f"Stopped by {by}"[:200])
        except Exception as e:
            log.warning("Could not terminate Batch job %s of meta-analysis %s: %s", ma.batch_job_id, ma.id, e)


# ---------- local execution ----------

def _run_qc_locally(run_id: int, spec: dict):
    from pipeline.runner.jobspec import run_spec
    db = SessionLocal()
    try:
        run = db.get(QCRun, run_id)
        run.status, run.started_at = "running", now()
        db.commit()

        def on_step(i, state, res):
            db.refresh(run)
            if run.status == "stopped":  # someone pressed Stop: end at this step boundary (the step that ran isn't undone)
                raise Stopped()
            prog = [dict(p) for p in run.progress]
            if i < len(prog):
                prog[i]["state"] = state
                if res:  # the whole step record, so the website shows a finished step in full while the run goes on
                    prog[i].update({k: v for k, v in res.items() if k != "state"})
            run.progress = prog
            db.commit()

        result = run_spec(spec, os.path.join(run.run_dir, "_work"), on_step=on_step)
        db.refresh(run)
        if run.status != "stopped":
            apply_qc_result(db, run, result)
    except Stopped:
        db.rollback()
    except Exception as e:  # infrastructure error, not a QC verdict
        db.rollback()
        _fail_qc(db, run_id, f"{e}\n{traceback.format_exc()[-1500:]}")
    finally:
        db.close()


def _run_meta_locally(meta_id: int, spec: dict):
    from pipeline.runner.jobspec import run_spec
    db = SessionLocal()
    try:
        ma = db.get(MetaAnalysis, meta_id)
        ma.status = "running"
        db.commit()
        result = run_spec(spec, tempfile.mkdtemp(prefix="gwashub-meta-"))
        db.refresh(ma)
        if ma.status != "stopped":
            apply_meta_result(db, ma, result)
    except Exception as e:
        db.rollback()
        _fail_meta(db, meta_id, str(e)[-3000:])
    finally:
        db.close()


# ---------- recording outcomes ----------

def is_latest(db, run: QCRun) -> bool:
    """Only the dataset's newest run decides its status (an older run finishing late doesn't)."""
    return db.scalar(select(func.max(QCRun.id)).where(QCRun.dataset_id == run.dataset_id)) == run.id


def apply_qc_result(db, run: QCRun, result: dict):
    run.result, run.status, run.overall_verdict, run.finished_at = result, result["status"], result["overall_verdict"], now()
    run.progress = [{k: s.get(k) for k in ("key", "title", "state", "messages") if k in s} for s in result.get("steps", [])]
    ds = run.dataset
    if not ds.review and is_latest(db, run):
        ds.status = status_from_result(result)
    db.commit()


def apply_meta_result(db, ma: MetaAnalysis, result: dict):
    if result.get("status") != "completed":
        ma.result = {"source_commit": result.get("source_commit")}
        ma.status, ma.error, ma.finished_at = "failed", (result.get("error") or "Meta-analysis failed")[-3000:], now()
    else:
        ma.result = {"summary": result["summary"], "log": result["log"], "source_commit": result.get("source_commit")}
        ma.lambda_gc = result["summary"].get("lambda_gc")
        ma.status, ma.finished_at = "completed", now()
    db.commit()


def _fail_qc(db, run_id: int, error: str):
    run = db.get(QCRun, run_id)
    if not run or run.status == "stopped":  # a stopped run stays stopped
        return
    run.status, run.error, run.finished_at = "failed", error, now()
    if is_latest(db, run):
        run.dataset.status = "failed"
    db.commit()


def _fail_meta(db, meta_id: int, error: str):
    ma = db.get(MetaAnalysis, meta_id)
    if ma and ma.status != "stopped":
        ma.status, ma.error, ma.finished_at = "failed", error, now()
        db.commit()


def read_result(output_loc: str) -> dict | None:
    loc = storage.join(output_loc, "result.json")
    return json.loads(storage.read_bytes(loc)) if storage.exists(loc) else None


JOB_NAME = re.compile(r"^gwashub-(qc|meta)-(\d+)(?:-g(\d+))?$")
# Batch states before a job finishes, in the order one attempt goes through them.
WAITING = {"RUNNABLE": 1, "STARTING": 2, "RUNNING": 3}


def record_batch_state(target, group: int | None, d: dict) -> bool:
    """Keep the latest Batch state of the job working on a run (events can arrive out of order: an older one is
    ignored). `attempts` lists the attempts that have ended, so this event is about attempt len(attempts) + 1."""
    attempts = d.get("attempts") or []
    new = {"group": group, "status": d.get("status"), "attempt": len(attempts) + 1,
           "max_attempts": (d.get("retryStrategy") or {}).get("attempts"),
           "previous": [a.get("statusReason") or (a.get("container") or {}).get("reason") or "" for a in attempts],
           "at": now().isoformat()}
    old = target.batch_state or {}
    order = lambda st: (st.get("group") or 0, st.get("attempt") or 0, WAITING.get(st.get("status"), 0))  # noqa: E731
    if old and order(new) < order(old):
        return False
    target.batch_state = new
    return True


def batch_note(state: dict | None) -> str | None:
    """What the job is doing, in words, while it hasn't finished (the step list alone can't tell waiting from running)."""
    if not state:
        return None
    retry = state.get("attempt", 1) > 1
    of = f" of {state['max_attempts']}" if state.get("max_attempts") else ""
    reclaimed = any("Host EC2" in (r or "") or "terminated" in (r or "").lower() for r in state.get("previous") or [])
    why = "the machine it was running on was taken back by AWS" if reclaimed else "the previous attempt stopped"
    if state.get("status") == "RUNNING":
        return f"Attempt {state['attempt']}{of}: {why}, so it started again" if retry else None
    waiting = "Waiting for a machine" if state.get("status") == "RUNNABLE" else "Starting (machine found, loading the software)"
    return f"Re-queued ({why}); attempt {state['attempt']}{of}. {waiting}" if retry else waiting


def annotate_steps(run: QCRun, steps: list) -> list:
    """While a run is on AWS Batch: the steps of the job group that hasn't started show as queued (a reclaimed machine
    leaves its last progress.json saying "running"), and that group's next step carries a note saying what's happening."""
    st = run.batch_state
    if not st or run.status not in ("queued", "running"):
        return steps
    groups = next((x["groups"] for x in (run.pipeline_version.resolved or []) if "groups" in x), None)
    if not groups or st.get("group") is None or st["group"] >= len(groups):
        return steps
    idx = set(groups[st["group"]]["steps"])
    note = batch_note(st)
    out, noted = [], False
    for i, s in enumerate(steps):
        s = dict(s)
        if i in idx and s.get("state") in ("running", "queued"):
            if st.get("status") != "RUNNING":
                s["state"] = "queued"
            if note and not noted:
                s["note"], noted = note, True
        out.append(s)
    return out


def handle_batch_event(db, event: dict) -> str:
    """Record a Batch "Job State Change" event (from EventBridge via SQS). Returns what was done.
    QC runs have one job per image group; only the last group's success completes the run, and any
    group's failure fails it."""
    d = event.get("detail") or {}
    job_id, status = d.get("jobId"), d.get("status")
    m = JOB_NAME.match(d.get("jobName") or "")
    run = ma = None
    if m and m.group(1) == "qc":
        run = db.get(QCRun, int(m.group(2)))
    elif m:
        ma = db.get(MetaAnalysis, int(m.group(2)))
    if not run and not ma and job_id:
        run = db.scalar(select(QCRun).where(QCRun.batch_job_id == job_id))
        ma = None if run else db.scalar(select(MetaAnalysis).where(MetaAnalysis.batch_job_id == job_id))
    if not run and not ma:
        return f"ignored {job_id}: no matching run"
    target = run or ma
    if target.status in ("completed", "blocked", "failed", "stopped") and target.finished_at:
        return f"ignored {job_id}: already recorded"
    if status in WAITING:
        group = int(m.group(3)) if m and m.group(3) is not None else None
        if not record_batch_state(target, group, d):
            return f"{job_id} {status.lower()} (older event, ignored)"
        if status != "RUNNING":
            db.commit()
            return f"{job_id} {status.lower()}"
    if status == "RUNNING":
        if target.status != "running":
            target.status = "running"
            if run:
                run.started_at = now()
        db.commit()  # the status, or just the Batch state (attempt) recorded above
        return f"{job_id} running"
    if status == "SUCCEEDED" and run and job_id != run.batch_job_id:
        return f"{job_id} finished a group of run {run.id}"  # an earlier job (or, before one-at-a-time, a chained one)
    if status == "SUCCEEDED":
        result = read_result(target.run_dir)
        if result is None and run:
            try:
                return next_qc_group(db, run)
            except Exception as e:
                db.rollback()
                status, d["statusReason"] = "FAILED", f"Could not start the next group: {e}"
        elif result is None:
            status, d["statusReason"] = "FAILED", "The job finished without writing result.json"
        elif run:
            apply_qc_result(db, run, result)
            return f"qc run {run.id} recorded: {result['status']}"
        else:
            apply_meta_result(db, ma, result)
            return f"meta-analysis {ma.id} recorded: {ma.status}"
    if status == "FAILED":
        container = d.get("container") or {}
        reason = d.get("statusReason") or container.get("reason") or "Batch job failed"
        log_hint = f" (log stream {container['logStreamName']})" if container.get("logStreamName") else ""
        msg = f"The job failed on AWS Batch: {reason}{log_hint}"
        if run:
            _fail_qc(db, run.id, msg)
        else:
            _fail_meta(db, ma.id, msg)
        return f"{job_id} failed: {reason}"
    return f"ignored {job_id}: status {status}"


def live_progress(run: QCRun) -> list | None:
    """While a QC run runs (on Batch or locally), its step states are in progress.json next to its outputs, with the
    running step's last output lines ("tail", pipeline/runner/jobspec.py TailPublisher)."""
    if run.status not in ("queued", "running") or not run.run_dir:
        return None
    try:
        return json.loads(storage.read_bytes(storage.join(run.run_dir, "progress.json")))
    except Exception:
        return None


def live_meta(ma: MetaAnalysis) -> dict | None:
    """While a meta-analysis runs, the last lines of its console and which part is running ({stage, tail}), from
    progress.json next to its outputs (pipeline/runner/jobspec.py ConsoleTail)."""
    if ma.status != "running" or not ma.run_dir:
        return None
    try:
        return json.loads(storage.read_bytes(storage.join(ma.run_dir, "progress.json")))
    except Exception:
        return None


def recover():
    """On startup (local jobs only), restart work interrupted by a restart. Batch jobs carry on by themselves."""
    if settings().jobs != "local":
        return
    db = SessionLocal()
    try:
        runs = [r.id for r in db.scalars(select(QCRun).where(QCRun.status.in_(("queued", "running"))))]
        metas = [m.id for m in db.scalars(select(MetaAnalysis).where(MetaAnalysis.status.in_(("queued", "running"))))]
        for r in db.scalars(select(QCRun).where(QCRun.id.in_(runs))):
            r.status = "queued"
        for m in db.scalars(select(MetaAnalysis).where(MetaAnalysis.id.in_(metas))):
            m.status = "queued"
        db.commit()
    finally:
        db.close()
    for rid in runs:
        start_qc(rid)
    for mid in metas:
        start_meta(mid)
