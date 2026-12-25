# 05f. Cloud: the first live run

Thread: Cloud (stage 7). Follows [05e](05-cloud-pre-deploy-check.md).
**Status: done and deleted.** AWS was up for 37 minutes on 2026-12-25.

## 1. What was built

The whole system ran on AWS once. Terraform created it from Mukul's computer, a merge deployed it,
`load/live.py` measured it, and Terraform deleted it.

| Step (UTC) | Time | Result |
| --- | --- | --- |
| Create | 10:51:33 to 10:59:54 | 44 resources, no errors |
| [Deploy](https://github.com/mucool-codes/ledgerpay/actions/runs/51775723308) | 11:10:48 to 11:12:21 | Image built, migrations run, a payment captured by the smoke test |
| Measure | 11:18:10 to 11:25:23 | All three rates met the target, 0 mismatches in 2,457 payments |
| Destroy | 11:26:55 to 11:28:54 | 44 resources, no errors |

The numbers are in [`live-load.json`](../../results/live-load.json),
[`live-cpu.json`](../../results/live-cpu.json) and
[`live-reconciliation.json`](../../results/live-reconciliation.json). How far to trust them:

- Each rate ran once for 60 seconds, from a laptop, so the times include the internet connection.
- Create at 10 payments a second had a p99 of 246.9 ms against a target of 250. Another run could miss.
- 20 payments a second was the highest rate tried. The server's processor peaked at 45.4%, so the
  limit was not found.
- The cost could not be read. AWS shows it later, and the credit balance rose that day, probably from
  AWS's bonus credits. The estimate for a server and database like these is $0.11 an hour.

## 2. Why it was designed this way

- **Terraform gets credentials by asking for them.** The computer is signed in with `aws login`,
  which gives credentials that last minutes. `credential_process` lets Terraform fetch new ones as
  it goes. The alternative was a permanent access key, which can leak.
- **The first deploy is an ordinary merge.** The project has to deploy when a change reaches
  `main`, so the first deploy uses that path and not a manual one.

## 3. Concepts used

[credential_process](../concepts.md#credential_process-sign-in-that-renews-itself),
[infrastructure as code](../concepts.md#infrastructure-as-code-and-terraform-state),
[GitHub OIDC](../concepts.md#github-oidc-keyless-login-to-aws),
[smoke test](../concepts.md#smoke-test).

## 4. Code walkthrough

`infra/terraform/README.md`, "What Mukul does": step 2 has the sign-in profile, and the later steps
create the environment, switch the deploy on, and delete it all.

## 5. What went wrong and how it was fixed

- **Terraform could not use the AWS sign-in.** It failed with `No valid credential sources found`.
- **Exported credentials would have run out.** They worked for the preview but had about 7 minutes
  left, and creating the database can take longer. The profile above solved both, and renewal was
  tested before anything was created.
- **The deploy itself worked the first time.** The four faults in [05e](05-cloud-pre-deploy-check.md)
  had been fixed before it.
- **One manual step remains around a destroy.** GitHub still has the variable that switches the deploy
  on, so it must be deleted, or the next merge tries to deploy to nothing.

## 6. Check it yourself

```bash
aws sts get-caller-identity --profile ledgerpay-tf   # shows your account if the profile works
.venv/bin/python -m load.summary docs/results/live-load.json
```

## 7. Interview questions

1. **Why not create an access key for Terraform?** It never expires, so a leak lasts until someone
   notices.
2. **What happens if credentials expire during `terraform apply`?** It stops partway. The state file
   records what was created, so running it again continues from there.
3. **How does the merge reach the server without a stored key?** GitHub signs a short-lived token,
   and AWS trusts it only for this repository's `main` branch.
4. **Why keep Terraform's state in S3 with a lock?** So that it survives the computer, and two runs
   can't change the same resources at once.
5. **Why delete everything afterwards?** The run exists to measure. An idle server still uses credit.
