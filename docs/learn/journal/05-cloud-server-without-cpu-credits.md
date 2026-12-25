# 05d. Cloud: a server with a predictable price

Thread: Cloud (stage 7). Follows [05c](05-cloud-no-seed-in-production.md).
**Status: not applied to AWS.** Prices and rules come from the pages linked in ADR 013.

## 1. What was built

The planned server changed from `t3.medium` to `c7i-flex.large`, and production health checks now
run every 30 seconds instead of every few seconds.

## 2. Why it was designed this way

A `t3` is cheap because it only includes part of its CPU. Ours would have used more than that
while doing nothing, so it would have cost extra or been slowed down. The new type has no such
credits and is on AWS's Free Tier list. The options are compared in
[ADR 013](../../adr/013-server-type-without-cpu-credits.md).

## 3. Concepts used

[CPU credits](../concepts.md#cpu-credits-burstable-servers),
[compose override file](../concepts.md#compose-override-file),
[budget alarm](../concepts.md#budget-alarm-aws-budgets).

## 4. Code walkthrough

1. `infra/terraform/variables.tf`: `instance_type`, used by `aws_instance.app` in `ec2.tf`.
2. `infra/docker-compose.prod.yml`: `x-slow-checks` is one block shared by every service with a
   health check. `start_interval` checks every 3 seconds during `start_period`, then `interval`
   takes over. Only the timing changes; the commands still come from the base files.

## 5. What went wrong and how it was fixed

- **The first server choice looked only at the hourly price.** It missed the CPU credits, and that
  `t3.medium` is not on the Free Tier list. The proof thread's trial run raised the first point,
  and checking it turned up the second. Both were found before anything was deployed.
- **Health checks were a large part of the idle CPU use**, according to the same trial. Each Kafka
  check starts a whole Java process. Nobody notices that on a laptop.
- **Turning T3's extra charges off would not have been enough.** The server would then have been
  slowed from its first minute, and the live load test would have measured that limit.

## 6. Check it yourself

```bash
bash infra/check_prod_stack.sh                       # boots with the slower checks; needs Docker
docker inspect -f '{{json .Config.Healthcheck}}' <container>   # Interval 30000000000 (30 s)
```

On AWS's side, `aws ec2 describe-instance-types --filters Name=free-tier-eligible,Values=true`
lists the server types the Free plan covers in your region.

## 7. Interview questions

1. **What are CPU credits?** Saved-up permission to use more CPU than a cheap server includes.
2. **What happens when they run out?** Unlimited mode bills the extra; standard mode slows you down.
3. **Why pay more per hour for the new server?** Its price does not change with load, and a load
   test on it measures our code instead of AWS's limit.
4. **Why does a health check cost anything?** It starts a process each time, all day, per service.
5. **Do slower checks notice failures later?** They can. Here fewer failures are needed (3, not
   20), so it still takes about 90 seconds. The cost is that a short glitch counts for more.
