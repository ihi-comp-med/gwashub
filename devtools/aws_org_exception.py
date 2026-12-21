"""Let one person from outside the AWS organization past its block on outsiders, while they copy a project (docs/PROJECT_TRANSFER.md).

    .venv/bin/python devtools/aws_org_exception.py arn:aws:iam::<account>:user/<name>            # show the change
    .venv/bin/python devtools/aws_org_exception.py arn:aws:iam::<account>:user/<name> --apply    # make it
    .venv/bin/python devtools/aws_org_exception.py arn:aws:iam::<account>:user/<name> --revoke   # take it away

An organization can have a resource control policy that denies its S3 files and keys to everyone outside it. That beats any
bucket policy, so aws_share_project.py alone isn't enough. This adds the person to the exceptions of those statements, in
every such policy. It gives no access by itself: they can still open only what a bucket and key policy allows. The policies
as they were are saved in local/aws/ first. Uses the management account's sign-in (AWS_ORG_PROFILE, else gwashub-mgmt).
"""
import argparse
import copy
import json
import os
import subprocess
import sys
import time

if __package__:
    from .aws_share_project import ARN, ROOT
else:
    from aws_share_project import ARN, ROOT

LIMIT = 5120  # characters in a resource control policy


def as_list(v) -> list:
    return v if isinstance(v, list) else [v]


def key_in(block: dict, name: str) -> str | None:
    """Condition keys are not case sensitive."""
    return next((k for k in block if k.lower() == name.lower()), None)


def blocks_outsiders(s: dict) -> bool:
    """A Deny for principals that are not in this organization."""
    return s.get("Effect") == "Deny" and any(
        op.startswith("StringNot") and key_in(block, "aws:PrincipalOrgID") for op, block in s.get("Condition", {}).items())


def with_exception(policy: dict, arn: str) -> dict:
    """Every condition of a Deny must hold for it to apply, so `is not this person` leaves only them out of it."""
    policy = copy.deepcopy(policy)
    for s in filter(blocks_outsiders, as_list(policy["Statement"])):
        block = s["Condition"].setdefault("ArnNotEqualsIfExists", {})
        k = key_in(block, "aws:PrincipalArn") or "aws:PrincipalArn"
        have = as_list(block.get(k, []))
        if arn not in have:  # AWS stores a list of one as plain text: leave that as it is
            block[k] = have + [arn]
    return policy


def without_exception(policy: dict, arn: str) -> dict:
    policy = copy.deepcopy(policy)
    for s in filter(blocks_outsiders, as_list(policy["Statement"])):
        block = s["Condition"].get("ArnNotEqualsIfExists", {})
        k = key_in(block, "aws:PrincipalArn")
        if not k or arn not in as_list(block[k]):
            continue
        block[k] = [a for a in as_list(block[k]) if a != arn]
        if not block[k]:
            del block[k]
        if not block:
            del s["Condition"]["ArnNotEqualsIfExists"]
    return policy


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("arn", help="the IAM user or role to let past the block")
    what = ap.add_mutually_exclusive_group()
    what.add_argument("--apply", action="store_true")
    what.add_argument("--revoke", action="store_true")
    a = ap.parse_args()
    if not ARN.fullmatch(a.arn):
        sys.exit("Give one IAM user or role ARN: arn:aws:iam::<12 digits>:user/<name>")
    profile = os.environ.get("AWS_ORG_PROFILE", "gwashub-mgmt")

    def aws(*args):
        r = subprocess.run(["aws", "--profile", profile, "--output", "json", "organizations", *args], capture_output=True, text=True)
        if r.returncode:
            sys.exit(r.stderr.strip())
        return json.loads(r.stdout) if r.stdout.strip() else {}

    def read(pid: str) -> dict:
        return json.loads(aws("describe-policy", "--policy-id", pid)["Policy"]["Content"])

    found = [(p["Id"], p["Name"], read(p["Id"])) for p in aws("list-policies", "--filter", "RESOURCE_CONTROL_POLICY")["Policies"]
             if not p["AwsManaged"]]
    found = [f for f in found if any(map(blocks_outsiders, as_list(f[2]["Statement"])))]
    if not found:
        sys.exit("No resource control policy here blocks people outside the organization.")

    changed = False
    for pid, name, old in found:
        new = (without_exception if a.revoke else with_exception)(old, a.arn)
        targets = ", ".join(t["Name"] for t in aws("list-targets-for-policy", "--policy-id", pid)["Targets"])
        print(f"{name} ({pid}), applies to: {targets or 'nothing'}")
        if new == old:
            print("  no change")
            continue
        changed = True
        for before, after in zip(as_list(old["Statement"]), as_list(new["Statement"])):
            if before != after:
                print(f"  statement {after.get('Sid', '(no name)')}")
                print("    now:   " + json.dumps(before["Condition"]))
                print("    after: " + json.dumps(after["Condition"]))
        content = json.dumps(new, separators=(",", ":"))
        if len(content) > LIMIT:
            sys.exit(f"  The new policy is {len(content)} characters; AWS allows {LIMIT}. Nothing was changed in it.")
        if a.apply or a.revoke:
            folder = os.path.join(ROOT, "local", "aws")
            os.makedirs(folder, exist_ok=True)
            saved = os.path.join(folder, f"{pid}-{time.strftime('%Y%m%d-%H%M%S')}.json")
            with open(saved, "w") as f:
                json.dump(old, f, indent=2)
            print(f"  policy as it was: {saved}")
            aws("update-policy", "--policy-id", pid, "--content", content)
            if (without_exception if a.revoke else with_exception)(read(pid), a.arn) != read(pid):
                sys.exit("  AWS accepted the change, but the policy does not show it. Run this again without --apply to look.")
            print("  done")
    if changed and not (a.apply or a.revoke):
        print("\nNothing was changed. Add --apply to make this change.")
    elif a.apply:
        print(f"\n{a.arn} is no longer blocked as an outsider. It can take a few minutes. Take this away with --revoke after the copy.")


if __name__ == "__main__":
    main()
