# 09. Proof: load tests, a retry storm, and killing services on purpose

Thread: Proof. The code changes this led to are in [09a](09-api-worker-and-pool-fixes.md). Every
number here comes from a file in [`docs/results/`](../../results/).

## 1. What was built

- **A load test at fixed rates** that measures how long creating and capturing a payment takes.
- **A retry storm**: 10,000 clients at once, all repeating requests until they get an answer.
- **Chaos tests** that kill the relay, the dispatcher and the API while payments are being made, and
  one that switches the merchant's server off for ten minutes.
- **A weekly run** of all of it on GitHub, and a script for the same measurements on AWS.

After every run, the money is counted: database, bank and merchant must agree.

## 2. Why it was designed this way

- **Fixed rates, not a fixed number of users.** Users who wait for an answer slow down together with
  the server, so an overloaded server still looks fine. Here a new payment starts every 1/20 second
  whether or not the last one is done, as in real life.
- **The target came first.** p99 under 250 ms, errors under 0.1%, every payment started on time. It
  was written in `load/run.py` before the first measurement, so the result could not choose it.
- **Before and after use the same script, rates and machine.** The "before" file was saved from
  unchanged code, before any fix was merged.
- **Trace sampling is measured apart.** Recording fewer traces is cheaper, but you lose something for
  it. Calling that a fix would make the real fixes look better than they are.
- **The rate limiter stays on.** The tests use many merchants instead, as real traffic would.
- **`SIGKILL`, not a polite stop.** A polite stop lets the service finish its work. A crash does not.
- **Every chaos test checks that the kill hurt**: events piled up, or clients got no answer. A chaos
  test that passes because nothing broke proves nothing.
- **The README's tables are generated.** `load/readme_block.py` reads the result files and CI fails if
  the README says anything else.

Rejected: testing only on GitHub's machines (their speed varies between runs), and turning the
limiter off for a nicer number.

## 3. Concepts used

[Open-model load test](../concepts.md#open-model-load-test),
[p50, p95 and p99](../concepts.md#p50-p95-and-p99),
[Bottleneck](../concepts.md#bottleneck),
[Chaos test](../concepts.md#chaos-test),
[Worker process and the GIL](../concepts.md#worker-process-and-the-gil),
[Connection pool](../concepts.md#connection-pool).

## 4. Code walkthrough

1. `load/stack.py`: starts the Compose stack, kills and restarts services, waits until no event is
   left to deliver, runs the reconciler, and writes the result file with date, commit, machine and
   settings. `CpuMeter` reads how much processor time each container used.
2. `load/payments.js`: the k6 script. Each step creates one payment and captures it.
3. `load/run.py`, `rates`: runs it at each rate, decides whether the target was met, then reconciles.
4. `load/storm.js` and `storm` in `run.py`: 1,000 payments, ten clients for each, all released in the
   same moment. Then it counts payments, ledger captures and bank authorizations.
5. `tests/chaos/traffic.py`: a careful merchant. It repeats a request with the same idempotency key
   until it gets a final answer, which is what the API asks of its clients.
6. `tests/chaos/test_kills.py`: three kills of each service, then the checks.
7. `tests/chaos/test_outage.py`: ten minutes without the merchant's server, with the real waits.
8. `load/summary.py` and `load/readme_block.py`: result files to Markdown.
9. `load/live.py`: the same for the deployed system, with the processor use of the server and database.
10. `.github/workflows/load-test.yml`: every Monday, and on changes to these files.

## 5. What went wrong and how it was fixed

- **My first two theories did not explain the bottleneck.** The API slowed down sharply between 20 and
  30 payments per second. I blamed the trace log lines, then the check on every database connection.
  I switched each off alone, in quick trial runs, and the limit did not move. Then I looked at
  processor time: the API's one process used 0.95 of a core at 30/s while PostgreSQL used 0.37.
  Sampling the process showed many small costs and no big one.
- **What the fixes did**, for capture p99 at 20 and 30 payments per second:
  - before: 413 ms and 14.9 s
  - less work per request: 158 ms and 2.5 s. Processor time per request at 20/s went from
    19.5 to 16.0 ms.
  - the same, with two processes: 116 ms and 270 ms
- **30/s still misses the target.** At 40/s with two processes the whole test machine was
  95% busy, load generator included. The limit had moved from one process to the machine, so
  more processes would not help there. The remaining cost is about 17 ms of Python per request, much of it
  one SQL statement after another.
- **One of the wrong theories was partly right.** With two processes, recording only 1% of traces made a
  large difference: 122 ms at 30/s, and even 40/s met the target. Alone, with one process, it had not moved
  the limit. Production uses that setting, because every trace is a log line that costs money. It is listed
  apart because it is a trade: fewer traces to look at when something goes wrong.
- **I ran the best result again**, because 40/s was close to the limit. It held a second time (141 ms, then
  97 ms). 50/s missed the target with 276 ms. The difference between two equal runs shows how much
  these numbers move, so read them as "about 40".
- **I spoiled my own benchmark twice.** I ran linters and type checks on the same machine during an early
  "before" run, and again during the first run with two processes. Both were measured again with
  nothing else running. Lesson: a benchmark needs a quiet machine, and you are part of the noise.
- **The first processor sampler crashed**, because `docker stats` prints `--` for a container that has just
  started. It now reads the kernel's counters at the start and the end, which also costs nothing in between.
- **The duplicate counter counted too much.** The chaos test first reported all duplicates the merchant had
  ever ignored, not those of this run. Caught by reading the first result file before trusting it.
- **The retry storm found a real bug**: two payments for one idempotency key. It has its own entry,
  [09b](09-idempotency-under-overload.md).
- **The first run on GitHub failed** because the script used Compose before the `.env` file existed. On my
  machine the file was always there. The script now makes it first.

- **On GitHub's machine the reconciler reported 4,203 mismatches** after the storm, and it was right. The
  two load tests rebuilt the containers in between, and the pretend bank keeps its records only in
  memory. So the ledger held payments that the bank had forgotten. Each test now starts with empty data. It
  was my test's fault, but a real bank losing records would look exactly like this.
- **The live script would have failed on the day.** It was a shell script tested on Linux, and it had to run
  on Windows. It also sent the admin key over plain HTTP. The cloud thread caught both by reading it. It is
  Python now, creates its merchants on the server, and has been rehearsed: the production setup on my
  machine, with a pretend `aws` command. What only a real deploy can test is AWS itself.
- **An idle system was not idle.** In early trials the local setup used most of a core with no traffic, a
  third of it for Kafka's health check, which starts a Java process each time. The cloud thread made
  those checks slower in production. With that setting the idle system uses 0.15 of a core
  ([`idle-production.json`](../../results/idle-production.json)).

## 6. Check it yourself

```bash
make load           # about 10 minutes; prints one line for each rate, then six "ok" lines
make chaos          # about 4 minutes; expect "3 passed"
make chaos-outage   # about 50 minutes; expect "1 passed"
.venv/bin/python -m load.summary docs/results/*.json   # any result file as a readable table
```

`make load` writes `load-local.json` and `storm-local.json`, so it does not replace the saved results.
Your latencies will differ from the README's, because your machine does. The money checks must not.

## 7. Interview questions

1. **How do you load test an API properly?** Fix the rate, warm up first, choose the target before
   measuring, report p99 with the machine and settings, and check that the answers were right, not
   only fast.
2. **How did you find the bottleneck?** I measured which part was full. One API process used a whole
   core while the database was mostly idle. Two guesses before that were wrong, and testing them one at a
   time showed it.
3. **Your chaos test passes. How do you know that it tests anything?** It also checks that the kill was
   felt. And the counts come from three separate places: our database, the bank and the merchant.
4. **What is the difference between "no duplicate events" and "no duplicate effects"?** Events can be
   delivered twice after a crash. The merchant recognises the event id and applies it once.
5. **Why are the load numbers from one machine not a promise?** The load generator, database and Kafka
   shared that machine with the API. On other hardware the numbers change. What carries over is which
   part fills up first, and that the money stayed right.
