# ADR 013: A server type without CPU credits

Status: accepted (cloud thread). Replaces the `t3.medium` in ADR 002. Not yet run on AWS.

## Context

A `t3` server pays for a fraction of its CPU and earns credits while idle to spend when busy. The
proof thread measured the idle stack in a trial and found it using more CPU than a `t3.medium`
earns. So the credits would never build up. The budget is 10 USD a month, and the project is on
AWS's Free plan.

## Options considered

| Option | Why not (or why) |
| --- | --- |
| `t3.medium`, unlimited mode (the default) | CPU above the baseline is [billed on top](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-performance-instances-unlimited-mode-concepts.html), so the cost depends on load. |
| `t3.medium`, standard mode | No extra charge, but a T3 gets [no starting credits](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-performance-instances-standard-mode-concepts.html). It would be held to its baseline from the first minute, and a load test would measure the throttle, not our code. |
| `t3.small` | Free plan eligible, but 2 GiB RAM is too small for Kafka and all the services, and it has the same credits problem. |
| **`c7i-flex.large`** | Chosen. 2 vCPU, 4 GiB, no credits to bill, and on AWS's [Free Tier eligible list](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-free-tier-usage.html), which `t3.medium` is not. |

## Decision

- Use `c7i-flex.large`. The listed price in Mumbai is
  [0.0848 USD an hour](https://aws-pricing.com/c7i-flex.large.html).
- In production, run health checks every 30 seconds instead of every 3 to 5. While a container is
  starting they still run every 3 seconds, so a deploy does not get slower.

## Consequences

- **The hourly price is higher than a `t3.medium`**, so the 10 USD budget covers fewer hours. In
  return the price of the server does not depend on load. Destroy it as soon as a demo ends.
- A flex server can use its full CPU [95% of the time](https://aws.amazon.com/blogs/aws/new-compute-optimized-c7i-flex-amazon-ec2-flex-instances/),
  not always. A long load test at full CPU could be slowed, so record the CPU next to results.
- **The database still has CPU credits.** The RDS types on the
  [Free plan](https://aws.amazon.com/rds/free/) are all of this kind, and they
  [always run in unlimited mode](https://aws.amazon.com/rds/postgresql/pricing): 0.075 USD per
  vCPU-hour when the average over 24 hours is above the baseline. A short load test is unlikely
  to reach that. Hours of it could.
- An unhealthy container is marked after 3 failed checks, about 90 seconds. Before, it took 20
  failed checks, or 60 to 100 seconds, so little changes there.
