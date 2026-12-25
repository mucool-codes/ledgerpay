# 05e. Cloud: checking the deploy before paying for it

Thread: Cloud (stage 7). Follows [05d](05-cloud-server-without-cpu-credits.md).
**Status: not applied to AWS.** These faults were found by reading and local checks.

## 1. What was built

The parts of the deploy that CI cannot run were checked against the documentation. Four faults
were fixed, and the GitHub setup shrank from five variables to one.

## 2. Why it was designed this way

- **GitHub stores one variable, the role to log in as.** The workflow reads the server id, bucket
  and URL from AWS after logging in. Those change with every rebuild, and copying five values by
  hand is an easy way to get one wrong.
- **CI installs the same Compose version as the server.** Both read it from one file, so an upgrade
  is tested before the server gets it. The download is checked against its published checksum.

## 3. Concepts used

[GitHub OIDC](../concepts.md#github-oidc-keyless-login-to-aws),
[SSM Run Command and Parameter Store](../concepts.md#ssm-run-command-and-parameter-store),
[smoke test](../concepts.md#smoke-test).

## 4. Code walkthrough

1. `infra/terraform/github_oidc.tf`: who may log in, and `deploy_target`, the parameter that says
   where to deploy.
2. `.github/workflows/deploy.yml`: logs in, reads `deploy_target`, builds and pushes the image,
   then runs the deploy on the server and checks every 10 seconds until it ends.
3. `infra/terraform/user_data.sh.tftpl`: the server's first boot, with the Compose version.
4. The `prod-stack` job in `.github/workflows/ci.yml` reads that version and tests with it.

## 5. What went wrong and how it was fixed

- **GitHub could not have logged in to AWS.** Repositories created after 15 July 2026 identify
  themselves [with their ids](https://blog.github.com/changelog/2026-04-23-immutable-subject-claims-for-github-actions-oidc-tokens/)
  as well as their name. The rule only accepted the older form.
- **A working deploy would have been reported as failed.** `aws ssm wait` gives up after 100
  seconds, and the script then read "in progress" as an error. A first deploy downloads several
  images, so it would probably have hit this.
- **The deploy could have started before Docker was installed** on a new server. It now waits for
  the first boot to finish.
- **The server would have used an older Compose than the one tested.** Older versions ignore part
  of our production file and keep the instructions to build images there. The start script now
  says never to build, and CI uses the server's version.
- **Two smaller risks were removed.** The first boot asked for an AWS CLI package the image already
  has, and the server's permission to list its secrets did not cover the folder itself.

## 6. Check it yourself

```bash
bash infra/check_prod_stack.sh    # needs Docker; CI runs it with the server's Compose version
curl -s https://api.github.com/repos/mucool-codes/ledgerpay | grep -m2 '"id"'
```

The second command shows the repository and owner ids that `variables.tf` trusts.

## 7. Interview questions

1. **Why trust a repository's id and not just its name?** Names can be given up and taken by
   someone else. Ids are never reused.
2. **How do you test a deploy you have not run?** Run what you can in CI with the same versions and
   scripts. Read the documentation for the rest, and expect the first run to find something.
3. **Why poll instead of using the built-in wait?** Its limit is shorter than our deploy.
4. **What is a first-boot race?** The server accepts commands before its setup has finished.
5. **Why keep the deploy target in AWS?** It is created there, so it is always right after a rebuild.
