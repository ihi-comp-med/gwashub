"""devtools/aws_share_project.py: what it adds to the bucket and key policies, and that it takes back only that."""
from devtools import aws_share_project as sp

ARN = "arn:aws:iam::111122223333:user/someone"
OURS = {"Version": "2012-10-17", "Statement": [{"Sid": "TlsOnly", "Effect": "Deny", "Principal": {"AWS": "*"}, "Action": "s3:*", "Resource": "*"}]}


def test_bucket_access_is_read_only_and_one_project():
    p = sp.bucket_policy(OURS, "hcm", ARN, "res", ["qc/hcm/", "meta/hcm/"])
    assert p["Statement"][0] == OURS["Statement"][0]  # what was there is kept
    listing, read = p["Statement"][1:]
    assert listing["Condition"] == {"StringLike": {"s3:prefix": ["qc/hcm/*", "meta/hcm/*"]}}
    assert read["Resource"] == ["arn:aws:s3:::res/qc/hcm/*", "arn:aws:s3:::res/meta/hcm/*"]  # the slash: never hcm-2
    assert set(read["Action"]) == {"s3:GetObject", "s3:GetObjectTagging"} and listing["Principal"] == read["Principal"] == {"AWS": ARN}


def test_granting_twice_and_revoking():
    once = sp.bucket_policy(OURS, "hcm", ARN, "res", ["qc/hcm/"])
    assert sp.bucket_policy(once, "hcm", ARN, "res", ["qc/hcm/"]) == once
    assert sp.without(once, "hcm") == OURS
    both = sp.bucket_policy(once, "dcm", ARN, "res", ["qc/dcm/"])
    assert sp.without(both, "dcm") == once  # another project's grant stays


def test_key_is_decrypt_through_s3_only():
    s = sp.key_policy(OURS, "hcm", ARN, "eu-west-2")["Statement"][-1]
    assert s["Action"] == ["kms:Decrypt", "kms:DescribeKey"]
    assert s["Condition"] == {"StringEquals": {"kms:ViaService": "s3.eu-west-2.amazonaws.com"}}


def test_copy_commands_cover_what_the_export_lists():
    from gwashub_api.transfer import project_folders
    cmds = "\n".join(sp.copy_commands({"Uploads": "u", "Results": "r", "Resources": "f"}, "hcm", "eu-west-2"))
    for area, prefix in project_folders("hcm"):
        assert f"/{prefix}/ " in cmds
    assert "s3://r/transfer/hcm/ " in cmds  # and the export itself
