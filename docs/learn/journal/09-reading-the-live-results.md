# 09c. Proof: reading the AWS numbers

Thread: Proof (stage 8). Follows [09](09-load-and-chaos-tests.md) and [05f](05-cloud-live-run.md), which
tells how the live run was made.

## 1. What was built

- The AWS table in the [README](../../../README.md) is now generated from the three `live-*.json` files, like
  the other tables. CI fails if the table and the files differ.
- The README, [`stage-checks.md`](../../results/stage-checks.md) and [`interview-prep.md`](../interview-prep.md)
  now say plainly what kind of run it was: one minute for each rate, from a laptop, over the internet.

## 2. Why it was designed this way

- **Generated, not typed.** A typed number can be wrong, or stay after the file changes.
- **The limits stand next to the numbers.** A reader sees the table first, and may not open the journal.
- **The AWS table is separate from the local one.** The machine, the distance and the rates differ, so a
  row from one says nothing about a row from the other.

What the run proves, and what it does not:

| Proven | Not proven |
| --- | --- |
| The deployed system takes payments and meets the target at 5, 10 and 20 payments/s for a minute | That it does so for hours |
| 0 errors, and 0 mismatches in 2,457 payments | How many payments/s it can take: 20 was the highest rate tried |
| The server had capacity left: its processor use reached 45% at most | How much of each time was the network |

## 3. Concepts used

[p50, p95 and p99](../concepts.md#p50-p95-and-p99),
[open-model load test](../concepts.md#open-model-load-test).

## 4. Code walkthrough

1. `live_block()` in `load/readme_block.py` reads the three files and builds the table.
2. `replace_block()` in `load/summary.py` now takes the pair of markers to fill, because the README has two blocks.
3. `make results` rewrites both blocks. The lint job runs the same code with `--check`.

## 5. What went wrong and how it was fixed

Nothing broke, but one number looks odd. The slowest p99 for create was at 10 payments/s (246.9 ms), not at 20
(169.3 ms). At 10 there were 601 create requests, so only about 6 were slower than p99. A few slow requests are
enough to move it. The cause was not investigated, and the servers are deleted, so the documents say "narrowly"
and give no explanation as fact.

## 6. Check it yourself

```bash
.venv/bin/python -m load.summary docs/results/live-load.json   # the table, from the file
.venv/bin/python -m load.summary --check README.md             # no output means that they agree
```

## 7. Interview questions

1. **Your p99 is worse at 10 payments a second than at 20. Why?** I don't know the cause. With 601 requests, p99
   rests on about six of them, so one short disturbance is enough. I would repeat the run for longer.
2. **What is the limit of your AWS setup?** Not measured. It met the target at 20, with the server at 45% at most.
3. **Why does running the load from a laptop matter?** Every time includes the internet connection, and its bad
   moments look like the server's.
4. **How would you measure it properly?** From a separate machine in the same region, for longer, several times,
   and raising the rate until the target is missed.
5. **Your test machine held 40 and AWS 20. Is AWS slower?** The data can't say. 40 was never tried on AWS.
