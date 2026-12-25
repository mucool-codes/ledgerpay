# Interview preparation

Read the [learning log](README.md) first; this page only helps you say it out loud. Everything here is
built, tested and merged. It ran on AWS once, for 37 minutes on 2026-12-25, and was then deleted. Say
that it was deployed and measured there, not that it is running there.

## Resume lines, each with its proof

| Line | Proof |
| --- | --- |
| Built a payment gateway backend (Python, FastAPI, PostgreSQL, Kafka, Redis) with a double-entry ledger that the database itself keeps balanced | `migrations/versions/`, `tests/integration/test_schema.py` |
| Showed **zero duplicate charges with 10,000 concurrent clients** retrying 1,000 payments (182,969 requests) | [`retry-storm.json`](../results/retry-storm.json) |
| Found and fixed a race that let one idempotency key create two payments under overload, using a fencing token | [`retry-storm-before.json`](../results/retry-storm-before.json), [ADR 015](../adr/015-idempotency-lock-as-a-fencing-token.md), `test_lost_lock.py` |
| Delivered signed webhooks through a transactional outbox and Kafka, with **no lost event** after killing each service 3 times and after a 10-minute merchant outage | `chaos-kill-*.json` and [`merchant-outage.json`](../results/merchant-outage.json) |
| Found the bottleneck with k6 and cut capture p99 at 20 payments/s **from 413 to 116 ms** on the same 4-vCPU machine | [`load-before.json`](../results/load-before.json), [`load-after-workers.json`](../results/load-after-workers.json) |
| Same machine: from 10 to **40 payments/s held with p99 under 250 ms** (two processes, less waste, 1% of traces recorded) | `load-before.json`, [`load-after-sampling.json`](../results/load-after-sampling.json), repeated in `load-after-sampling-repeat.json` |
| Wrote a reconciler that compares the ledger with the bank's settlement file and names each mismatched payment | `tests/integration/reconciler/test_reconciler.py` |
| Traced one payment from API to webhook with OpenTelemetry, with Prometheus metrics and a Grafana dashboard | [`trace-one-payment.txt`](../results/trace-one-payment.txt), `infra/grafana/` |
| Deployed to AWS with Terraform and GitHub Actions, without stored keys (OIDC), and measured there: 20 payments/s with p99 under 250 ms on one small server, in a one-minute run from a laptop over the internet | [`live-load.json`](../results/live-load.json), [the deploy](https://github.com/mucool-codes/ledgerpay/actions/runs/51775723308) |

Say "simulated bank", "test machine" and "one-minute runs" without being asked. It is more convincing than
being caught. The 40 payments/s is from the test machine, never from AWS, where 20 was the highest rate tried.

## The 30-second pitch

> I built a payment gateway backend. Merchants create payments through an API, every rupee is recorded in
> a double-entry ledger, and merchants are told through signed webhooks. The bank is simulated. What I
> cared about is that money is never charged twice or lost, so I tested exactly that: ten thousand clients
> retrying at once, and killing services in the middle of payments. That testing found a real bug, two
> payments for one retry key, and I fixed it. After the fix there were no duplicates.

## The 2-minute pitch

> Ledgerpay is a payment gateway backend in Python with PostgreSQL, Kafka and Redis. The bank is simulated,
> so no real money is involved.
>
> A payment goes through one API, the only service that writes money. It saves the payment, the ledger
> entries and an event in one database transaction. So they exist together or not at all. The ledger is
> double-entry, and the database refuses any transaction that does not balance, even if my code has a bug.
>
> A relay takes the saved events to Kafka, and a dispatcher signs them and sends them to the merchant. If the
> merchant is down, it retries for about eight and a half hours, then keeps the event for a manual re-send.
> Delivery is at least once, so every receiver ignores repeats.
>
> The hard part is retries. Clients send an idempotency key, so the same request twice gives one payment.
> I had a test with a thousand identical requests, and it passed. Then I ran ten thousand clients at once
> and got 1,078 payments, not 1,000. A slow request had outlived its 30-second lock, and its retry did
> the work too. I fixed it with a fencing token: a request must prove that it still owns the key in the
> same transaction that writes the money. Then I made the server refuse work when it is full, and
> the same storm went from fifteen minutes to a little over two, with exactly 1,000 payments.
>
> I also killed each service while payments were running and compared our database, the bank's records and
> what the merchant received. Nothing was lost or charged twice. A separate job checks the ledger against
> the bank's file every night, and it found no mismatch after any test.
>
> I also deployed it once to AWS with Terraform and GitHub Actions, measured it and deleted it. It met my
> latency target at up to 20 payments a second. Those were one-minute runs from my laptop, so they prove that
> the deployment works, not what its limit is.

## The 25 most likely interview questions

### Money and the ledger

1. **What is double-entry bookkeeping and why use it here?**
   Every movement of money is written as at least two entries, and debits must equal credits. If
   money appears or disappears by mistake, the sum is wrong and we know. A single balance column
   would just be wrong silently. For a ₹500 capture with a 2% fee: debit customer funds receivable
   50,000 paise, credit the merchant 49,000, credit our fee revenue 1,000. (`docs/ledger.md`)

2. **How do you guarantee that the ledger balances?**
   In three places. The Python code checks before inserting, a deferred trigger in PostgreSQL checks
   again at commit, and the reconciler checks what is stored. The trigger is the one that counts: a
   bug in my code gets an error, not a wrong ledger. (`tests/integration/test_schema.py`)

3. **Why is the trigger deferred?**
   A transaction is unbalanced after its first entry and balanced after its last. A deferred
   constraint waits until commit, when all entries are there.

4. **Why whole paise and not decimals or floats?**
   A float cannot store 0.10 exactly, so sums drift. Whole paise in a `BIGINT` are exact. There is
   one rounding rule for the fee (half up), and the merchant gets the amount minus the fee, so the
   two always add up.

5. **How do you correct a wrong ledger entry?**
   Never by editing it. The table refuses updates and deletes. You post a new, opposite transaction,
   so the history shows both the mistake and the correction.

### Retries and races

6. **A client times out and sends the same payment again. What happens?**
   Both requests carry the same `Idempotency-Key`. The first one to insert the key's row does the
   work. The other gets 409 while the work is running, and afterwards the stored answer with
   `Idempotent-Replayed: true`. One payment, one charge.

7. **What if the server crashes halfway through that request?**
   The key stays locked for 30 seconds. After that a retry takes it over, finds a note of which
   payment was being made, and finishes that payment instead of making a second one. If the first
   request was only slow, not dead, its old lock value no longer matches and it cannot save anything.
   (ADR 004, ADR 015)

8. **Why not make the bank call inside the database transaction?**
   It would hold a connection and row locks while waiting on a network. Worse, if we crashed after
   the bank said yes and before our commit, we would have no record of it. So: save first, call the
   bank with no transaction open, then save the answer.

9. **The bank times out. Did the payment go through?**
   Nobody knows yet, and the code says so: the payment stays `created` with the reason
   `acquirer_timeout`. A background job asks the bank later with the same request id, so a late yes
   is found and never doubled.

10. **Two refunds arrive at the same moment. How do you stop refunding too much?**
    Each refund locks the payment row with `SELECT ... FOR UPDATE`. The second waits, then reads the
    new total and is refused if it is too much. A test sends 100 at once.
    (`tests/integration/payments_api/test_concurrency.py`)

11. **Why READ COMMITTED with locks and not SERIALIZABLE?**
    SERIALIZABLE is also correct, but it aborts transactions that collide, and every caller must
    retry. With a row lock the second request waits a few milliseconds and gets a clear answer. One
    test runs the same logic without the lock to show the bug it prevents. (ADR 003)

### Events and webhooks

12. **What is the transactional outbox, and what problem does it solve?**
    Saving to the database and sending to Kafka are two systems, so a crash between them loses an
    event or invents one. Instead the event is a row saved in the same transaction as the payment. A
    separate relay reads the rows and publishes them.

13. **Is delivery exactly once?**
    No. It is at least once. The relay can crash after publishing and before marking the row, and
    then it publishes again. Every consumer ignores an event id it has seen, so the *effect* happens
    once. Claiming exactly-once delivery over HTTP would be wrong.

14. **Are events in order?**
    One payment's events share a Kafka partition and normally arrive in order. If one fails and is
    waiting for a retry, later ones are not held back, so a merchant can see them out of order.
    `occurred_at` is in every event for that reason. (ADR 006)

15. **Two relays with `SKIP LOCKED`: what goes wrong?**
    The second relay skips the locked first event and publishes the second one first. My test caught
    it. The fix: a row can only be taken when no earlier row of the same payment is unpublished.
    (ADR 005)

16. **How does a merchant know that a webhook is from you?**
    We sign the time and the body with a secret only the two of us have (HMAC-SHA256). The merchant
    computes the same signature, compares in constant time, and refuses anything older than five
    minutes, so a recorded request cannot be replayed.

17. **A merchant's server is down for an hour. What happens?**
    Attempts are spread out: about 10 seconds, 1 minute, 5 minutes, 30 minutes, 2 hours, 6 hours.
    After 7 failures the event goes to a dead-letter topic, and the merchant can ask for it again
    through the API. The random extra wait stops every retry landing at the same second.

18. **What is SSRF, and how do you prevent it here?**
    The merchant picks the webhook address, so a bad one could point our server at an internal
    address, such as the cloud metadata service. We refuse private addresses when the address is
    saved and again when sending, and connect to exactly the address that was checked, because DNS
    can change in between.

### Reliability and performance

19. **How do you know that nothing is lost in a crash?**
    I kill it and count. The chaos tests send `SIGKILL` to the relay, the dispatcher and the API
    while payments are being made, then compare the database, the bank's records and what the
    merchant received. (`tests/chaos`, results in `docs/results/chaos-kill-*.json`)

20. **What was the bottleneck, and how did you find it?**
    The API process. It used one full processor core while the database was mostly idle, and one Python
    process cannot use more than one core. I found it by measuring processor time for each container.
    Before that I had two theories, tested each alone, and neither explained it. I removed wasted work from each
    request and let the API run as two processes. Capture p99 at 30 payments per second went from
    14.9 s to 270 ms. With the
    production setting of recording 1% of traces, the system holds 40 per second at 141 ms, about four
    times what it held before. Part of that is a trade, not a fix, and I say so. (journal 09)

21. **Why report p99 and not the average?**
    The average hides the slow requests. p99 means 1 in 100 is slower than this. Under load the
    average can look fine while p99 is seconds. The load test also starts requests at a fixed rate
    whether or not the API keeps up. Clients that wait for each answer would slow down with the
    server and hide the problem.

22. **What happens when Redis goes down?**
    Payments continue. Rate limiting is off and API-key lookups go to the database until it returns.
    Redis holds nothing that decides about money, so failing open is the right trade here. (ADR 007)

23. **What does the reconciler do that the tests do not?**
    Tests check the code. The reconciler checks the real data every night: ledger against payments,
    and ledger against the bank's settlement file. It reports each difference with its payment id and
    never repairs anything by itself.

### Cloud, and judgement

24. **How does GitHub deploy to AWS without stored keys?**
    With OIDC. GitHub gives the job a signed token saying which repository and branch it is. AWS
    checks it and gives a short-lived role. There is no long-lived key to leak. The first deploy
    used it and took about a minute and a half from merge to a passed smoke test.
    *If they ask how it performed there:* p99 was at most 247 ms at 5, 10 and 20 payments per second,
    with no errors, in one-minute runs from a laptop over the internet. The highest p99 was at 10 per
    second, not at 20. With 600 requests, p99 is decided by the slowest 6, so one bad moment moves it.
    I did not look for the cause, and I would need longer runs from inside the same region to say more.

25. **What would you change for real production traffic?**
    Managed Kafka and Redis, several API servers behind a load balancer, and a database with a
    standby. In the code: fewer SQL statements per capture, a separate database user for each
    service, and a limit per merchant so that a slow webhook cannot delay others. I left these out
    because of cost and scope, and the ADRs say so.

## Stories to have ready

Interviewers often ask for a bug, a wrong decision or a surprise. The best ones here:

- **Two payments for one key**, found by a storm test: [journal 09b](journal/09-idempotency-under-overload.md).
- **Two wrong guesses about the bottleneck** before measuring it: [journal 09](journal/09-load-and-chaos-tests.md).
- **Two correct requirements that broke each other**, `SKIP LOCKED` and event order: [journal 04](journal/04-events-outbox-kafka-webhooks.md).
- **A safety check that would have been off in production**, because of how Compose merges files: [journal 04b](journal/04-send-time-ssrf-check.md).
