"""Moving a project to another GWASHub: its database records as one JSON file, its files copied bucket to bucket.

The old site runs `admin export-project`, someone copies the files (same keys, the other site's buckets) and the new site
runs `admin import-project`. docs/PROJECT_TRANSFER.md has the steps.

What the file holds: the project and its settings, cohorts, pipelines and their versions, project resources, datasets, QC
runs, meta-analyses, the people involved (email, name, institution, role) and a list of every file with its size, which the
import checks before it writes anything. What it leaves out: passwords and authenticator apps (they can't leave Cognito),
platform admin rights, upload tokens, and uploads that never finished.

Ids start again on the new site, so every reference is mapped, including those inside JSON columns. File locations are
written as `gwashub-file://<area>/<key>`, and become the new site's own buckets on import.
"""
import json
import os
from datetime import datetime

from sqlalchemy import select

from gwashub_api import storage
from gwashub_api.config import settings
from gwashub_api.dbtypes import UTCDateTime
from gwashub_api.models import Cohort, Dataset, Membership, MetaAnalysis, Pipeline, PipelineVersion, Project, QCRun, Resource, User

FORMAT = 1
PLACEHOLDER = "gwashub-file://"
MODELS = {"project": Project, "cohorts": Cohort, "pipelines": Pipeline, "pipeline_versions": PipelineVersion, "resources": Resource,
          "datasets": Dataset, "qc_runs": QCRun, "meta_analyses": MetaAnalysis}


class TransferError(Exception):
    pass


# ---------- locations ----------

def _roots() -> list[tuple[str, str]]:
    """(area, start of its locations). Locally uploads and resources share one folder, so "uploads" stands for both."""
    s = settings()
    if s.storage == "s3":
        return [(a, f"s3://{s.buckets[a]}/") for a in storage.AREAS]
    return [("uploads", s.storage_dir + os.sep), ("results", os.path.join(s.data_dir, "runs") + os.sep)]


def _swap(value, pairs: list[tuple[str, str]]):
    """Replace text in every string of a JSON value."""
    if isinstance(value, str):
        for old, new in pairs:
            value = value.replace(old, new)
        return value
    if isinstance(value, list):
        return [_swap(v, pairs) for v in value]
    if isinstance(value, dict):
        return {k: _swap(v, pairs) for k, v in value.items()}
    return value


def project_folders(pid: str) -> list[tuple[str, str]]:
    """(area, key prefix) of everything a project keeps in storage."""
    return [("uploads", f"uploads/{pid}"), ("results", f"qc/{pid}"), ("results", f"meta/{pid}"), ("resources", f"resources/{pid}")]


def _files(pid: str) -> dict[tuple[str, str], int]:
    return {(area, f"{prefix}/{f['path']}"): f["size"] for area, prefix in project_folders(pid)
            for f in storage.list_files(storage.location(area, prefix))}


# ---------- export ----------

def _row(obj) -> dict:
    out = {}
    for c in obj.__table__.columns:
        v = getattr(obj, c.key)
        out[c.key] = v.isoformat() if isinstance(v, datetime) else v
    return out


def export_project(db, pid: str) -> tuple[str, list[str]]:
    """Write the project's records to storage. Returns (location, lines to show)."""
    project = db.get(Project, pid)
    if not project:
        raise TransferError(f"No project {pid}")

    def rows(model):
        return list(db.scalars(select(model).where(model.project_id == pid).order_by(model.id)))
    datasets, metas = rows(Dataset), rows(MetaAnalysis)
    busy = [f"dataset {d.id}" for d in datasets if d.status == "processing"] + \
           [f"meta-analysis {m.id}" for m in metas if m.status in ("queued", "running")]
    if busy:
        raise TransferError(f"Jobs still running ({', '.join(busy)}): export when they have finished")
    unfinished = [d for d in datasets if d.status == "uploading"]
    datasets = [d for d in datasets if d.status != "uploading"]
    runs = [r for d in datasets for r in d.runs]
    cohorts, pipelines, versions, resources = rows(Cohort), rows(Pipeline), rows(PipelineVersion), rows(Resource)
    members = list(db.scalars(select(Membership).where(Membership.project_id == pid).order_by(Membership.id)))

    people = {m.user_id for m in members} | {d.uploaded_by for d in datasets} | {m.created_by for m in metas}
    people |= {x.created_by for x in (*cohorts, *pipelines, *versions)} | {r.added_by for r in resources}
    users = [{"id": u.id, "email": u.email, "name": u.name, "institution": u.institution}
             for u in db.scalars(select(User).where(User.id.in_(people - {None})).order_by(User.id))]
    # The shared resources the pipeline versions pin, by content: the new site has its own copies under its own ids.
    pinned = {i for v in versions for item in v.resolved or [] for i in (item.get("resources") or {}).values()}
    pins = {str(r.id): {"key": r.key, "sha256": r.sha256, "version": r.version}
            for r in db.scalars(select(Resource).where(Resource.id.in_(pinned), Resource.project_id.is_(None)))}

    doc = {"format": FORMAT, "storage": settings().storage, "project_id": pid, "exported_at": storage.stamp(), "users": users,
           "members": [{"user_id": m.user_id, "role": m.role} for m in members], "shared_resources": pins,
           "records": {"project": [_row(project)], "cohorts": [_row(x) for x in cohorts], "pipelines": [_row(x) for x in pipelines],
                       "pipeline_versions": [_row(x) for x in versions], "resources": [_row(x) for x in resources],
                       "datasets": [_row(x) for x in datasets], "qc_runs": [_row(x) for x in runs],
                       "meta_analyses": [_row(x) for x in metas]}}
    doc = _swap(doc, [(root, f"{PLACEHOLDER}{area}/") for area, root in _roots()])
    files = _files(pid)
    doc["files"] = [{"area": a, "key": k, "size": n} for (a, k), n in files.items()]
    loc, _, _ = storage.save_stream("results", f"transfer/{pid}/{doc['exported_at']}.json", _Bytes(json.dumps(doc).encode()))
    lines = [f"Exported {pid}: {_counts(doc)}", f"Files to copy: {len(files)}, {sum(files.values()) / 1e9:.1f} GB"]
    lines += [f"Left out: dataset {d.id} ({d.cohort}, {d.file_name}), whose upload never finished" for d in unfinished]
    return loc, [*lines, f"Records: {loc}"]


class _Bytes:
    """Bytes as a stream for storage.save_stream (which asks for chunks)."""

    def __init__(self, data: bytes):
        self.data, self.at = data, 0

    def read(self, n: int) -> bytes:
        chunk = self.data[self.at:self.at + n]
        self.at += n
        return chunk


def _counts(doc: dict) -> str:
    r = doc["records"]
    return (f"{len(r['datasets'])} datasets, {len(r['qc_runs'])} QC runs, {len(r['meta_analyses'])} meta-analyses, "
            f"{len(r['cohorts'])} cohorts, {len(doc['members'])} members")


# ---------- import ----------

def import_project(db, loc: str, dry_run: bool = False) -> list[str]:
    """Create the project from an export whose files are already in this site's storage. All or nothing: one transaction.
    Sends no email. Returns the lines to show."""
    doc = json.loads(storage.read_bytes(loc))
    if doc.get("format") != FORMAT:
        raise TransferError(f"This export is format {doc.get('format')}; this GWASHub reads format {FORMAT}")
    if doc["storage"] != settings().storage:
        raise TransferError(f"The export is from {doc['storage']} storage and this site uses {settings().storage}")
    pid = doc["project_id"]
    if db.get(Project, pid):
        raise TransferError(f"Project {pid} already exists here: nothing was imported")
    for name, model in MODELS.items():  # the two sites must have the same tables
        columns = {c.key for c in model.__table__.columns}
        for row in doc["records"][name][:1]:
            if set(row) != columns:
                raise TransferError(f"The sites run different versions of GWASHub ({name}: {', '.join(sorted(set(row) ^ columns))}): "
                                    "deploy the same version on both, then export again")
    have = _files(pid)
    wrong = [f"{f['area']}: {f['key']}" for f in doc["files"] if have.get((f["area"], f["key"])) != f["size"]]
    if wrong:
        raise TransferError(f"{len(wrong)} of {len(doc['files'])} files are missing here or a different size (copy them first), "
                            f"for example {'; '.join(wrong[:5])}")
    lines = [f"Files: all {len(doc['files'])} are here with the right sizes"]
    records = _swap(doc["records"], [(f"{PLACEHOLDER}{area}/", root) for area, root in _roots()])
    try:
        lines += _create(db, doc, records)
        if dry_run:
            db.rollback()
            return [*lines, f"Dry run, nothing was written. It would import {pid}: {_counts(doc)}"]
        db.commit()
    except Exception:
        db.rollback()
        raise
    return [*lines, f"Imported {pid}: {_counts(doc)}", f"Nobody has been emailed. When you have checked it: invite-project {pid}"]


def _create(db, doc: dict, records: dict) -> list[str]:
    lines, pid = [], doc["project_id"]
    users, new_people = {None: None}, 0
    for u in doc["users"]:
        email = u["email"].strip().lower()
        user = db.scalar(select(User).where(User.email == email))
        if not user:  # never a platform admin here because of what they were there
            user = User(email=email, name=u["name"], institution=u["institution"])
            db.add(user)
            db.flush()
            new_people += 1
        users[u["id"]] = user.id
    lines.append(f"People: {new_people} new, {len(doc['users']) - new_people} already here")

    def add(model, row: dict, **changes) -> int:
        values = {**row, **changes}
        if "id" not in changes:
            values.pop("id")
        for c in model.__table__.columns:
            if isinstance(c.type, UTCDateTime) and values.get(c.key):
                values[c.key] = datetime.fromisoformat(values[c.key])
        obj = model(**values)
        db.add(obj)
        db.flush()
        return obj.id

    add(Project, records["project"][0], id=pid)
    for m in doc["members"]:
        db.add(Membership(user_id=users[m["user_id"]], project_id=pid, role=m["role"]))
    cohorts = {r["id"]: add(Cohort, r, created_by=users[r["created_by"]]) for r in records["cohorts"]}
    pipelines = {r["id"]: add(Pipeline, r, created_by=users[r["created_by"]]) for r in records["pipelines"]}
    resources = {r["id"]: add(Resource, r, added_by=users[r["added_by"]]) for r in records["resources"]}
    for old, want in doc["shared_resources"].items():
        here = db.scalar(select(Resource).where(Resource.project_id.is_(None), Resource.key == want["key"], Resource.sha256 == want["sha256"])
                         .order_by(Resource.version.desc()).limit(1)) if want["sha256"] else None
        if here:
            resources[int(old)] = here.id
        else:
            lines.append(f"Warning: shared resource {want['key']} (v{want['version']} there) isn't here with the same content; "
                         "pipeline versions that pin it will use this site's latest")

    def resolved(items):  # a pin with no match is dropped: services.resource_locations then takes the latest version
        return [{**i, "resources": {k: resources[v] for k, v in i["resources"].items() if v in resources}} if "resources" in i else i
                for i in items or []]
    versions = {r["id"]: add(PipelineVersion, r, created_by=users[r["created_by"]], pipeline_id=pipelines.get(r["pipeline_id"]),
                             resolved=resolved(r["resolved"])) for r in records["pipeline_versions"]}
    datasets = {r["id"]: add(Dataset, r, uploaded_by=users[r["uploaded_by"]], cohort_id=cohorts.get(r["cohort_id"]),
                             pipeline_id=pipelines.get(r["pipeline_id"]), uploaded_with_token=None, upload_id="", replacement=None)
                for r in records["datasets"]}
    # Batch job ids belong to the old site's account.
    runs = {r["id"]: add(QCRun, r, dataset_id=datasets[r["dataset_id"]], pipeline_version_id=versions[r["pipeline_version_id"]],
                         batch_job_id="", batch_state=None) for r in records["qc_runs"]}

    def mapped(ids: dict, old):
        """The new id. One deleted on the old site gets a negative id: no record has it, where its old number could by now
        be another dataset's here."""
        return None if old is None else ids.get(old, -abs(old))
    for r in records["meta_analyses"]:
        result = r["result"]
        studies = ((result or {}).get("summary") or {}).get("studies")
        if studies:
            studies = [{**s, **({"id": mapped(datasets, s["id"])} if "id" in s else {}),
                        **({"qc_run_id": mapped(runs, s["qc_run_id"])} if "qc_run_id" in s else {})} for s in studies]
            result = {**result, "summary": {**result["summary"], "studies": studies}}
        add(MetaAnalysis, r, created_by=users[r["created_by"]], dataset_ids=[mapped(datasets, i) for i in r["dataset_ids"]],
            result=result, batch_job_id="", batch_state=None)
    return lines


# ---------- invitations ----------

def invite_members(db, pid: str, resend: bool = False) -> list[str]:
    """Email a sign-in invitation to every member who hasn't signed in to this site yet."""
    from gwashub_api.accounts import cognito_invite
    if settings().auth_mode != "cognito":
        raise TransferError("Invitations are sent by Cognito, which this site doesn't use")
    if not db.get(Project, pid):
        raise TransferError(f"No project {pid}")
    lines = []
    for m in db.scalars(select(Membership).where(Membership.project_id == pid).order_by(Membership.id)):
        if m.user.cognito_sub:
            lines.append(f"{m.user.email}: has signed in here before")
            continue
        try:
            lines.append(f"{m.user.email}: {cognito_invite(m.user.email, m.user.name, resend)}")
        except Exception as e:  # one bad address (or Cognito's daily email limit) mustn't hide who was invited
            lines.append(f"{m.user.email}: NOT invited ({e})")
    return lines
