# Moving a project to another GWASHub

Copies one project from this GWASHub (the old site) to another one (the new site): its files, bucket to bucket, and its
database records. The old site's copy is left as it is. The example moves `hcm` from `dev` to `broad`.

## What moves

| Moves | Doesn't move |
|---|---|
| The project's settings, cohorts, metadata, pipelines and their versions | Other projects |
| Every dataset's upload, QC runs, reports, reviews and edit history | Uploads that never finished |
| Meta-analyses | Jobs: the export refuses while any are running |
| The project's members, with their roles, and anyone else who uploaded to it or ran something in it (name, email, institution) | Passwords and authenticator apps, platform admin rights, upload tokens |

Dataset, run and meta-analysis numbers change. Text inside reports and result files made earlier keeps the old ones.

**People.** Accounts are matched by email. Someone already on the new site keeps the account they have; the rest get one, with
no email sent. `invite-project` then emails an invitation to each member who hasn't signed in there: they choose a new password and
set up their authenticator app again. Anyone using the upload script makes a new token.

## Before you start

- The cohorts' agreements must allow the new site's country and the people who run it. The Broad's is in the US (us-east-1).
- Both sites must run the same version of GWASHub, and one that has these commands. The import refuses if their tables differ.
- The new site needs the shared reference files (`devtools/aws_upload_resources.py`). A pipeline version that pins a file the
  new site doesn't have with the same content uses the new site's latest; the import warns about each.
- Confirm the other person's ARN with them by a second route (a call, Slack), not only the email it came in.

## Steps

1. **Old site: stop changes.** Ask the project's members to stop uploading, and let running jobs finish.
2. **Old site: export.** It prints the number of datasets and files, the total size, and where the records were written.

   ```bash
   ./devtools/aws_admin.sh dev export-project hcm
   ```

3. **Old site: let them read the files.** Without `--apply` it only shows the changes. The access is read-only, and only to this
   project's folders. It prints the copy commands to send.

   ```bash
   .venv/bin/python devtools/aws_share_project.py dev hcm arn:aws:iam::ACCOUNT:user/NAME --apply
   ```

   If the old site's AWS organization has a resource control policy that blocks outsiders (AWS sets one up in some new
   organizations), the copy fails with `AccessDenied` whatever the bucket policies say. This adds an exception for that one person.
   Without `--apply` it only shows the change. It gives no access by itself, but it does loosen a protection that covers every
   account, so take it away after the copy (step 8).

   ```bash
   .venv/bin/python devtools/aws_org_exception.py arn:aws:iam::ACCOUNT:user/NAME --apply
   ```

4. **New site: copy.** Run those commands with the new site's bucket names. The person's own AWS account must also allow them to read the
   old buckets, decrypt with the old key, and write to the new buckets and their key.
5. **New site: check, then import.** `--dry-run` writes nothing. Both check that every file arrived with the right size.

   ```bash
   ./devtools/shared_host_admin.sh broad import-project s3://NEW_RESULTS_BUCKET/transfer/hcm/TIME.json --dry-run
   ```

   ```bash
   ./devtools/shared_host_admin.sh broad import-project s3://NEW_RESULTS_BUCKET/transfer/hcm/TIME.json
   ```

6. **Both: check it** as a reviewer who is a member: the dataset count, some QC reports, the meta-analyses, and one QC re-run.
7. **New site: invite everyone.** Cognito's own sender allows about 50 emails a day: run it again the next day if anyone is listed as NOT invited.

   ```bash
   ./devtools/shared_host_admin.sh broad invite-project hcm
   ```

8. **Old site: take the access away.**

   ```bash
   .venv/bin/python devtools/aws_share_project.py dev hcm arn:aws:iam::ACCOUNT:user/NAME --revoke
   ```

   And the exception, if you made one:

   ```bash
   .venv/bin/python devtools/aws_org_exception.py arn:aws:iam::ACCOUNT:user/NAME --revoke
   ```

The export holds people's names and emails. Delete `transfer/hcm/` from both results buckets when the move is finished.

To import again (for example after a late upload), delete the project on the new site first (that deletes its files too), then repeat
from step 2.

## Shutting the old site down

Hibernate it first (`docs/AWS_FULL.md`): it costs little and keeps everything. Delete it only when the new site has been in use for a while and
nothing else on the old one is needed: **every project goes, not only the one that moved**. Delete the encryption key last, since nothing
encrypted with it can be read afterwards, database snapshots included.
