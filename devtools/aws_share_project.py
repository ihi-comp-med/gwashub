"""Let one person in another AWS account read one project's files, so they can copy them (docs/PROJECT_TRANSFER.md).

    .venv/bin/python devtools/aws_share_project.py dev hcm arn:aws:iam::<account>:user/<name>            # show the changes
    .venv/bin/python devtools/aws_share_project.py dev hcm arn:aws:iam::<account>:user/<name> --apply    # make them
    .venv/bin/python devtools/aws_share_project.py dev hcm arn:aws:iam::<account>:user/<name> --revoke   # take them away

Adds statements to the policies of the three file buckets (list and read, this project's folders only) and of the KMS key
the files are encrypted with (decrypt, only through S3). Everything else in those policies is kept. It can't give write
access. Uses the AWS CLI's sign-in (AWS_PROFILE, else gwashub-<env>).
"""
import argparse
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ARN = re.compile(r"arn:aws:iam::\d{12}:(user|role)/[\w+=,.@/-]+")
# The project's folders in each area, as api/gwashub_api/transfer.py lists them, and the export's own.
FOLDERS = {"Uploads": ["uploads/{p}/"], "Results": ["qc/{p}/", "meta/{p}/", "transfer/{p}/"], "Resources": ["resources/{p}/"]}


def sids(project: str) -> dict[str, str]:
    name = "".join(w.capitalize() for w in re.split(r"[^A-Za-z0-9]+", project))
    return {k: f"GwashubShare{name}{k}" for k in ("List", "Read", "Decrypt")}


def without(policy: dict, project: str) -> dict:
    ours = set(sids(project).values())
    return {**policy, "Statement": [s for s in policy["Statement"] if s.get("Sid") not in ours]}


def bucket_policy(policy: dict, project: str, arn: str, bucket: str, folders: list[str]) -> dict:
    sid, who, b = sids(project), {"AWS": arn}, f"arn:aws:s3:::{bucket}"
    policy = without(policy, project)
    return {**policy, "Statement": policy["Statement"] + [
        {"Sid": sid["List"], "Effect": "Allow", "Principal": who, "Action": "s3:ListBucket", "Resource": b,
         "Condition": {"StringLike": {"s3:prefix": [f"{f}*" for f in folders]}}},
        # The AWS CLI reads an object's tags when it copies a large file in parts.
        {"Sid": sid["Read"], "Effect": "Allow", "Principal": who, "Action": ["s3:GetObject", "s3:GetObjectTagging"],
         "Resource": [f"{b}/{f}*" for f in folders]}]}


def key_policy(policy: dict, project: str, arn: str, region: str) -> dict:
    policy = without(policy, project)
    return {**policy, "Statement": policy["Statement"] + [
        {"Sid": sids(project)["Decrypt"], "Effect": "Allow", "Principal": {"AWS": arn}, "Action": ["kms:Decrypt", "kms:DescribeKey"],
         "Resource": "*", "Condition": {"StringEquals": {"kms:ViaService": f"s3.{region}.amazonaws.com"}}}]}


def copy_commands(buckets: dict[str, str], project: str, region: str) -> list[str]:
    return [f"aws s3 sync s3://{buckets[area]}/{f.format(p=project)} s3://YOUR_{area.upper()}_BUCKET/{f.format(p=project)} "
            f"--source-region {region} --region YOUR_REGION" for area, folders in FOLDERS.items() for f in folders]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("env")
    ap.add_argument("project")
    ap.add_argument("arn", help="the IAM user or role to give access to")
    what = ap.add_mutually_exclusive_group()
    what.add_argument("--apply", action="store_true")
    what.add_argument("--revoke", action="store_true")
    a = ap.parse_args()
    if not ARN.fullmatch(a.arn):
        sys.exit("Give one IAM user or role ARN: arn:aws:iam::<12 digits>:user/<name>")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", a.project):
        sys.exit("The project is its id, as in its web address (for example hcm)")
    region = os.environ.get("AWS_REGION", "eu-west-2")
    profile = os.environ.get("AWS_PROFILE", f"gwashub-{a.env}")

    def aws(*args, missing: str | None = None):
        r = subprocess.run(["aws", "--profile", profile, "--region", region, "--output", "json", *args], capture_output=True, text=True)
        if r.returncode and missing and missing in r.stderr:
            return None
        if r.returncode:
            sys.exit(r.stderr.strip())
        return json.loads(r.stdout) if r.stdout.strip() else {}

    with open(os.path.join(ROOT, "infra", f"cdk-outputs-{a.env}.json")) as f:
        data = json.load(f)[f"Gwashub-{a.env}-Data"]

    def output(start: str) -> str:
        return next(v for k, v in data.items() if k.startswith(start))
    buckets = {area: output(f"ExportsOutputRef{area}") for area in FOLDERS}
    key = output("ExportsOutputFnGetAttKey")

    changes = []  # (what, the policy now, the policy after, how to set it)
    for area, bucket in buckets.items():
        got = aws("s3api", "get-bucket-policy", "--bucket", bucket, missing="NoSuchBucketPolicy")
        old = json.loads(got["Policy"]) if got else {"Version": "2012-10-17", "Statement": []}
        new = without(old, a.project) if a.revoke else bucket_policy(old, a.project, a.arn, bucket, [f.format(p=a.project) for f in FOLDERS[area]])
        changes.append((f"bucket {bucket}", old, new, ["s3api", "put-bucket-policy", "--bucket", bucket]))
    old = json.loads(aws("kms", "get-key-policy", "--key-id", key, "--policy-name", "default")["Policy"])
    new = without(old, a.project) if a.revoke else key_policy(old, a.project, a.arn, region)
    changes.append((f"key {key}", old, new, ["kms", "put-key-policy", "--key-id", key, "--policy-name", "default"]))

    for what, old, new, put in changes:
        added = [s for s in new["Statement"] if s not in old["Statement"]]
        removed = [s.get("Sid") for s in old["Statement"] if s not in new["Statement"]]
        print(f"{what}: {'no change' if old == new else ''}")
        for s in added:
            print("  + " + json.dumps(s))
        for s in removed:
            print(f"  - {s}")
        if (a.apply or a.revoke) and old != new:
            aws(*put, "--policy", json.dumps(new))
            print("  done")
    if a.revoke:
        return
    if not a.apply:
        print("\nNothing was changed. Add --apply to make these changes.")
        return
    print(f"\n{a.arn} can now read project {a.project}. Commands to send them, with their own bucket names and region:\n")
    print("\n".join(copy_commands(buckets, a.project, region)))


if __name__ == "__main__":
    main()
