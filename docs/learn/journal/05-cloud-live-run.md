# 05f. Cloud: the first live run

Thread: Cloud (stage 7). Follows [05e](05-cloud-pre-deploy-check.md).
**Status: running.** Merging this entry is what starts the first deploy. Its results are added
here afterwards, and everything on AWS is then deleted.

## 1. What was built

The AWS environment is created with Terraform from Mukul's computer. This change documents the
sign-in that made it possible.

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

## 6. Check it yourself

```bash
aws sts get-caller-identity --profile ledgerpay-tf   # shows your account if the profile works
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
