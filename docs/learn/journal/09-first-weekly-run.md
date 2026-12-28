# 09d. Proof: the first weekly run

Thread: Proof (stage 8). Follows [09](09-load-and-chaos-tests.md), which built the workflow.

## 1. What was built

Nothing new. The weekly test ran from its schedule for the first time, and this entry records it. It closes
the last open goal in [`stage-checks.md`](../../results/stage-checks.md).

[The run](https://github.com/mucool-codes/ledgerpay/actions/runs/52292637886) tested commit `97b900e` on a GitHub Actions runner, where all services
and the load generator share one machine. All three jobs passed.

| Payments/s | Create p99 in ms | Capture p99 in ms | Errors | Target met |
| --- | --- | --- | --- | --- |
| 10 | 55 | 51 | 0.00% | yes |
| 20 | 118 | 123 | 0.00% | yes |
| 30 | 549 | 558 | 0.00% | **no** |

| Test | Result |
| --- | --- |
| Retry storm: 10,000 clients, 1,000 payments | 0 duplicate charges in 237,957 requests |
| Relay, dispatcher and API each killed 3 times | 0 of 3,616 events lost, 0 payments charged twice |
| Merchant down for 10 minutes | 0 of 1,105 events lost; the last arrived 35.2 minutes after it came back |
| Ledger check after each test | 0 mismatches |

## 2. Why it was designed this way

- **A missed rate does not fail the job.** The runner is a shared machine, and its speed varies. The load job
  measures and posts. The storm, kill and outage tests do fail the job if money or an event goes wrong.
- **30 payments/s is expected to miss here.** The weekly run records every trace. With that setting the README's
  highest rate held is also 20.

## 3. Concepts used

[Scheduled job](../concepts.md#scheduled-job-cron),
[p50, p95 and p99](../concepts.md#p50-p95-and-p99),
[chaos test](../concepts.md#chaos-test).

## 4. Code walkthrough

`.github/workflows/load-test.yml`: `schedule` starts it, and the `load`, `chaos` and `outage` jobs run side by
side. Each one writes its tables to the job summary and its full JSON to the log.

## 5. What went wrong and how it was fixed

**The run started 8 hours 44 minutes late.** It was due at 03:30 UTC and started at 12:14. The workflow was
active and its schedule was correct, so nothing was changed, and no run was started by hand, because that would
not have tested the schedule. GitHub's documentation says that scheduled runs can be delayed when load is
high; whether that was the cause here is not known. A weekly measurement can wait some hours;
a job that must run on time needs its own scheduler.

**It will also stop by itself.** GitHub switches off scheduled workflows in a public repository after 60 days
without repository activity
([documentation](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)).
It must then be enabled again on the Actions page.

## 6. Check it yourself

```bash
gh run list --workflow load-test.yml --event schedule   # when the scheduled runs really started
```

## 7. Interview questions

1. **Can you rely on GitHub's schedule?** Not for exact times. The first run here was almost nine hours late.
2. **How would you notice that a scheduled job stopped?** Alert on the age of the last success, not on failures.
   This project does not do that for the weekly test.
3. **Why not start the late run by hand?** That proves that the test works, not that the schedule does.
4. **The run is green, but 30 payments/s missed the target. Is that right?** Yes. Speed is reported, and
   correctness is enforced. A speed limit on a shared machine would fail at random.
5. **Can you compare these times with the README's?** Only roughly. The machine is different.
