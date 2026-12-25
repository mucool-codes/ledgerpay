# 05c. Cloud: no development keys in production

Thread: Cloud (stage 7). Follows [05](05-cloud-terraform-oidc-deploy.md).
**Status: nothing has been deployed to AWS**, so no live system was ever exposed.

## 1. What was built

The deploy no longer loads the development merchants. It proves itself with a merchant of its
own, whose key exists only while the check runs. CI now boots the production configuration and
takes a payment through it before anything reaches AWS.

## 2. Why it was designed this way

- **Three layers against the seed.** It is off by default in the production config, it refuses to
  run if someone starts it by hand, and CI fails if either stops being true.
- **A throwaway key instead of a stored one.** The smoke test creates a key through the admin API,
  keeps it in memory and revokes it. A stored key would be one more secret to protect.
- **It prints statuses, never response bodies.** The deploy output appears in the GitHub Actions
  log, and this repository is public.
- **It runs inside the API container**, which already has the admin key. The key never goes to
  GitHub or onto a command line.
- **One start script for the server and for CI** (`start_stack.sh`). Separate scripts would let CI
  test something the server never runs.

## 3. Concepts used

[Seed data](../concepts.md#seed-data), [smoke test](../concepts.md#smoke-test),
[compose override file](../concepts.md#compose-override-file).

## 4. Code walkthrough

1. `infra/scripts/deploy.sh` fetches the bundle, secrets and image, then calls the next script.
2. `infra/scripts/start_stack.sh` starts Redis and Kafka, creates topics, runs the migrations,
   starts the services, waits for their health checks, then runs the payment check.
3. `scripts/smoke_payment.py` first checks that the published keys get a 401. Then it creates a
   merchant and a key, creates and captures a payment, and revokes the key.
4. `scripts/check_prod_compose.py` inspects the merged production config and the deploy scripts.
5. `infra/check_prod_stack.sh` is the `prod-stack` CI job: steps 2 and 3 with a Postgres container
   in place of RDS, plus an attempt to run the seed that must fail.

## 5. What went wrong and how it was fixed

- **The first deploy script ran `scripts/seed.py` on the production database.** The seed's own
  comment said production never runs it. Anyone reading the repository could have called the live
  API with those keys. The events thread spotted it.
- **The first deploy would not have started anyway.** The production config turned the local
  Postgres off, but other services still waited for it, and Compose rejected the whole project:
  `depends on undefined service "postgres"`. The earlier check missed this because it rendered
  the config with every optional service switched on.
- **Lesson:** a config that parses is not a config that boots. That is why `prod-stack` exists.

## 6. Check it yourself

```bash
python3 scripts/check_prod_compose.py   # two "ok" lines; needs the docker compose command
bash infra/check_prod_stack.sh          # needs Docker running; ends with "refuses the seed"
```

## 7. Interview questions

1. **What was the risk?** Working API keys for the live system, published in a public repository.
2. **Why not just delete the seed step?** Someone could add it back. A CI check cannot forget.
3. **Where is the smoke test's key stored?** Nowhere. It is created, used and revoked in one run.
4. **Why test the merged config, not each file?** Compose merges the files, so a value from the
   local file stays in force unless the production file overrides it.
5. **What does `prod-stack` not cover?** RDS, IAM permissions, CloudWatch logging and the network.
   Only a real deploy tests those.
