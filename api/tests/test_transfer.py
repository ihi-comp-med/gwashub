"""Moving a project between sites (gwashub_api/transfer.py): the export is imported into a second, empty deployment."""
import json
import os
import shutil
import sys

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(__file__))
from test_api import as_user, client, upload  # noqa: F401  (client is a fixture)  # noqa: E402


def _switch(data_dir):
    """Point the app at another deployment's folder (and so its database)."""
    from gwashub_api import config, db
    db.reset_engine()
    os.environ["GWASHUB_DATA_DIR"] = str(data_dir)
    config.settings.cache_clear()


@pytest.mark.skipif(bool(os.environ.get("GWASHUB_TEST_DB_URL")), reason="needs two databases: SQLite only")
def test_project_moves_to_another_site(client, synth_small, tmp_path, monkeypatch):  # noqa: F811
    from gwashub_api import accounts, admin, config, transfer
    from gwashub_api.db import SessionLocal, create_all
    from gwashub_api.models import ApiToken, Dataset, Membership, MetaAnalysis, PipelineVersion, Project, QCRun, Resource, User
    as_user(client, "jonas@example.org")
    ids = [upload(client, synth_small, synth_small["manifest"][i])["id"] for i in (0, 1, 2)]
    as_user(client, "ama@example.org")
    for i in ids:
        if client.get(f"/api/datasets/{i}").json()["status"] == "review":
            client.post(f"/api/datasets/{i}/review", json={"decision": "approve"})
    r = client.post("/api/projects/hermes3/meta", json={"name": "HF", "dataset_ids": ids})
    assert r.status_code == 201, r.text
    before = client.get(f"/api/meta/{r.json()['id']}").json()
    assert before["status"] == "completed", before["error"]
    assert client.delete(f"/api/datasets/{ids[2]}").status_code == 204  # deleted since: the meta-analysis still names it

    with SessionLocal() as db:
        db.get(Dataset, ids[0]).status = "processing"
        db.commit()
        with pytest.raises(transfer.TransferError, match="still running"):
            transfer.export_project(db, "hermes3")
        db.get(Dataset, ids[0]).status = "passed"
        db.add(Dataset(project_id="hermes3", uploaded_by=1, cohort="Half", phenotype="HF", ancestry="EUR", sex="Combined", build="GRCh38",
                       column_mapping={}, file_name="half.gz", file_size=1, storage_path="x", upload_id="u", status="uploading"))
        db.commit()
        loc, lines = transfer.export_project(db, "hermes3")
        assert any("never finished" in x and "half.gz" in x for x in lines)
        old_people = {(m.user.email, m.role) for m in db.scalars(select(Membership).where(Membership.project_id == "hermes3"))}
        assert any(m.user.is_admin for m in db.scalars(select(Membership).where(Membership.project_id == "hermes3")))
    text = open(loc).read()
    here = config.settings().data_dir
    assert here not in text and "token_hash" not in text and "is_admin" not in text and "cognito_sub" not in text

    there = tmp_path / "there"
    try:
        _switch(there)
        create_all()
        with SessionLocal() as db:  # the new site has people and datasets of its own, so every id differs
            db.add_all([User(email=f"other{i}@example.org", name="Other") for i in range(30)])
            db.add(User(email="jonas@example.org", name="Jonas, here already", cognito_sub="sub"))
            db.add(Project(id="other", name="Other", short="Other"))
            db.flush()
            db.add_all([Dataset(project_id="other", uploaded_by=1, cohort="C", phenotype="HF", ancestry="EUR", sex="Combined", build="GRCh38",
                                column_mapping={}, file_name="f", file_size=1, storage_path="x") for _ in range(50)])
            doc = json.loads(text)
            pins = list(doc["shared_resources"].values())
            assert pins
            db.add_all([Resource(key=p["key"], title=p["key"], sha256=p["sha256"], version=1, storage_path=f"/{p['key']}") for p in pins[1:]])
            db.commit()
            export = tmp_path / "export.json"
            export.write_text(text)
            with pytest.raises(SystemExit, match="files are missing"):
                admin.main(["import-project", str(export)])
            for sub in ("storage/uploads/hermes3", "runs/qc/hermes3", "runs/meta/hermes3"):
                shutil.copytree(os.path.join(here, sub), there / sub)
            admin.main(["import-project", str(export), "--dry-run"])
        with SessionLocal() as db:
            assert db.get(Project, "hermes3") is None and db.scalar(select(User).where(User.email == "ama@example.org")) is None
            out = transfer.import_project(db, str(export))
            assert any("Warning: shared resource " + pins[0]["key"] in x for x in out)
            with pytest.raises(transfer.TransferError, match="already exists"):
                transfer.import_project(db, str(export))

            people = list(db.scalars(select(Membership).where(Membership.project_id == "hermes3")))
            assert {(m.user.email, m.role) for m in people} == old_people and not any(m.user.is_admin for m in people)
            sets = list(db.scalars(select(Dataset).where(Dataset.project_id == "hermes3")))
            assert sets and all(d.id > 50 and d.storage_path.startswith(str(there)) and os.path.isfile(d.storage_path) for d in sets)
            assert all(d.uploader.email and (d.cohort_ref is None or d.cohort_ref.project_id == "hermes3") for d in sets)
            assert all(r.run_dir.startswith(str(there)) and r.pipeline_version.project_id == "hermes3" for d in sets for r in d.runs)
            have = {r.id for r in db.scalars(select(Resource))}
            for pv in db.scalars(select(PipelineVersion).where(PipelineVersion.project_id == "hermes3")):
                assert {i for x in pv.resolved for i in (x.get("resources") or {}).values()} <= have
            assert db.scalar(select(ApiToken)) is None
            ma = db.scalar(select(MetaAnalysis).where(MetaAnalysis.project_id == "hermes3").order_by(MetaAnalysis.id.desc()))
            assert len(ma.dataset_ids) == 3 and ma.dataset_ids[2] < 0  # the deleted one points at nothing
            assert {db.get(Dataset, i).project_id for i in ma.dataset_ids[:2]} == {"hermes3"}
            studies = ma.result["summary"]["studies"]
            assert [s["id"] for s in studies] == ma.dataset_ids
            assert all(db.get(QCRun, s["qc_run_id"]).dataset_id == s["id"] for s in studies[:2])
            meta_id = ma.id

            sent = []
            monkeypatch.setattr(config.settings(), "auth_mode", "cognito")
            monkeypatch.setattr(accounts, "cognito_invite", lambda email, name, resend=False: sent.append(email) or "invitation email sent")
            transfer.invite_members(db, "hermes3")
            monkeypatch.setattr(config.settings(), "auth_mode", "dev")
            assert "ama@example.org" in sent and "jonas@example.org" not in sent  # already signs in there
        as_user(client, "ama@example.org")  # and the site itself shows it
        after = client.get(f"/api/meta/{meta_id}").json()
        assert after["lead_loci"] == before["lead_loci"] and len(after["datasets"]) == 2
        assert client.get(f"/api/datasets/{sets[0].id}").json()["run"]["steps"]
    finally:
        _switch(here)


def test_s3_locations_become_the_new_sites_buckets(monkeypatch):
    from types import SimpleNamespace

    from gwashub_api import transfer
    site = SimpleNamespace(storage="s3", buckets={"uploads": "old-up", "results": "old-res", "resources": "old-ref"})
    monkeypatch.setattr(transfer, "settings", lambda: site)
    row = {"run_dir": "s3://old-res/qc/hcm/1/2-x", "result": {"files": ["s3://old-up/uploads/hcm/1/a.gz"], "n": 3}}
    out = transfer._swap(row, [(root, f"{transfer.PLACEHOLDER}{area}/") for area, root in transfer._roots()])
    assert "old-" not in json.dumps(out)
    site.buckets = {"uploads": "new-up", "results": "new-res", "resources": "new-ref"}
    back = transfer._swap(out, [(f"{transfer.PLACEHOLDER}{area}/", root) for area, root in transfer._roots()])
    assert back == {"run_dir": "s3://new-res/qc/hcm/1/2-x", "result": {"files": ["s3://new-up/uploads/hcm/1/a.gz"], "n": 3}}
