"""devtools/aws_org_exception.py: only the block on outsiders changes, only for the person named, and revoking puts it back."""
import json
import re
import subprocess
import sys

import pytest

from devtools import aws_org_exception as oe

ARN, OTHER = "arn:aws:iam::111122223333:user/someone", "arn:aws:iam::111122223333:role/other"
POLICY = {"Version": "2012-10-17", "Statement": [
    {"Sid": "Outsiders", "Effect": "Deny", "Principal": "*", "Action": ["s3:*", "kms:*"], "Resource": "*", "Condition": {
        "StringNotEqualsIfExists": {"aws:PrincipalOrgID": "${aws:ResourceOrgID}"}, "Null": {"aws:PrincipalARN": "false"}}},
    {"Sid": "Services", "Effect": "Deny", "Principal": "*", "Action": "s3:*", "Resource": "*", "Condition": {
        "StringNotEquals": {"aws:SourceOrgID": "${aws:ResourceOrgID}"}}}]}


def test_adds_only_the_person_to_only_the_outsider_block():
    before = json.dumps(POLICY)
    new = oe.with_exception(POLICY, ARN)
    assert json.dumps(POLICY) == before
    outsiders, services = new["Statement"]
    assert services == POLICY["Statement"][1]
    assert outsiders["Condition"].pop("ArnNotEqualsIfExists") == {"aws:PrincipalArn": [ARN]}
    assert outsiders == POLICY["Statement"][0]  # every condition that was there is kept


def test_twice_and_revoking():
    once = oe.with_exception(POLICY, ARN)
    assert oe.with_exception(once, ARN) == once
    assert oe.without_exception(once, ARN) == POLICY
    both = oe.with_exception(once, OTHER)
    assert oe.without_exception(both, OTHER) == once  # another person's exception stays
    assert oe.without_exception(POLICY, ARN) == POLICY


def test_an_exception_written_as_plain_text_or_in_other_case():
    p = oe.with_exception(POLICY, ARN)
    p["Statement"][0]["Condition"]["ArnNotEqualsIfExists"] = {"aws:PrincipalARN": ARN}
    assert oe.with_exception(p, OTHER)["Statement"][0]["Condition"]["ArnNotEqualsIfExists"] == {"aws:PrincipalARN": [ARN, OTHER]}
    assert oe.without_exception(p, ARN) == POLICY


@pytest.fixture
def org(monkeypatch, tmp_path):
    """A pretend AWS: one policy of ours and AWS's own."""
    state = {"policy": json.dumps(POLICY), "updates": 0}

    def run(cmd, **_):
        what = cmd[cmd.index("organizations") + 1]
        if what == "list-policies":
            out = {"Policies": [{"Id": "p-ours", "Name": "Ours", "AwsManaged": False}, {"Id": "p-aws", "Name": "Full", "AwsManaged": True}]}
        elif what == "describe-policy":
            out = {"Policy": {"Content": state["policy"]}}
        elif what == "list-targets-for-policy":
            out = {"Targets": [{"Name": "Root"}]}
        else:
            assert what == "update-policy" and "p-ours" in cmd
            # AWS stores a list of one as plain text
            stored = re.sub(r'\["([^"]*)"\]', r'"\1"', cmd[cmd.index("--content") + 1])
            state.update(policy=stored, updates=state["updates"] + 1)
            out = {}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(out), "")
    monkeypatch.setattr(oe.subprocess, "run", run)
    monkeypatch.setattr(oe, "ROOT", str(tmp_path))

    def call(*args):
        monkeypatch.setattr(sys, "argv", ["x", *args])
        oe.main()
    return state, call, tmp_path


def test_shows_applies_and_revokes(org, capsys):
    state, call, folder = org
    call(ARN)
    assert state["updates"] == 0 and "Nothing was changed" in capsys.readouterr().out
    call(ARN, "--apply")
    assert json.loads(state["policy"])["Statement"][0]["Condition"]["ArnNotEqualsIfExists"] == {"aws:PrincipalArn": ARN}
    saved = list((folder / "local" / "aws").glob("p-ours-*.json"))
    assert len(saved) == 1 and json.loads(saved[0].read_text()) == POLICY
    call(ARN, "--apply")
    assert state["updates"] == 1
    call(ARN, "--revoke")
    assert json.loads(state["policy"]) == POLICY


@pytest.mark.parametrize("arn", ["*", "arn:aws:iam::111122223333:user/*", "arn:aws:iam::111122223333:root"])
def test_refuses_anything_wider_than_one_person(org, arn):
    state, call, _ = org
    with pytest.raises(SystemExit):
        call(arn, "--apply")
    assert state["updates"] == 0
