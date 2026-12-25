# 09b. A bug the retry storm found: two payments for one idempotency key

Thread: Proof. The result files are [before](../../results/retry-storm-before.json) (it failed its checks),
[with only the lock fix](../../results/retry-storm-lock-fix-only.json) and
[after both fixes](../../results/retry-storm.json). The script that makes them comes with journal 09,
in the next pull request. Decision: [ADR 015](../../adr/015-idempotency-lock-as-a-fencing-token.md).

## 1. What was built

A fix for the most important promise of this project. Under heavy overload, one idempotency key could
create two payments. Now a request that has lost its lock cannot save anything. The API also says
"too busy, try again" at once when it is full, where requests used to wait 30 seconds and fail.

## 2. Why it was designed this way

- **The lock on a key has a time limit**, so that a crashed request does not block its key forever.
  But "the time is up" does not prove that the owner is dead. It may only be slow.
- **So the owner has to prove that it still owns the key when it writes**, not only when it starts. The
  proof is the lock's own end time. A takeover changes that time, so the old owner's value no
  longer matches.
- **The check is inside the money transaction.** If it fails, everything in that transaction is undone.
- **A full server turns requests away at the door.** Those it lets in finish. Letting everyone in means
  that everyone waits and nobody finishes.
- **A longer lock was rejected.** It would hide the bug until a worse day.

## 3. Concepts used

[Fencing token](../concepts.md#fencing-token),
[Load shedding](../concepts.md#load-shedding),
[Lease](../concepts.md#lease-claim-with-an-expiry),
[Connection pool](../concepts.md#connection-pool).

## 4. Code walkthrough

1. `services/payments_api/repositories/idempotency.py`: `try_insert` and `take_over` return the new
   `locked_until`. `save_marker`, `complete` and `release` only touch the row if it still has that value.
2. `services/payments_api/services/idempotency.py`: `Claim.token` carries it. `save_marker` and `complete`
   raise 409 when the row has another owner, which rolls the caller's transaction back.
3. `services/payments_api/services/payments.py`, `create`: passes its claim to each step.
4. `libs/common/db.py`, `POOL_WAIT_SECONDS`, and `services/payments_api/errors.py`, `_busy`: a full pool
   becomes a 503 with `Retry-After`.

5. `services/payments_api/admission.py`: at most 100 requests at once in each process. Health checks are
   always let in.

## 5. What went wrong and how it was fixed

- **How it showed up.** 10,000 clients sent 1,000 payments, ten copies of each. Afterwards there were
  1,078 payments. The extra 78 were authorized but never captured. No money moved twice, because the
  capture of the second payment was refused: its key already belonged to the first. But the customer's
  bank would have held the money twice.
- **Why the other tests missed it.** The test with 1,000 identical requests finishes in seconds, so no lock
  ever runs out. The crash test really does kill the owner. Nobody had tested an owner that is *slow*.
- **How it can happen, step by step** (a new test replays this). Request A claims the key and waits for a connection. After 30 seconds
  its lock ends. Request B, a retry, takes the key over, finds no payment yet, and creates one. Then A
  gets its connection and creates another. I did not trace each of the 78 payments, so some may have
  come from the deleted key described next.
- **Reading the code with that in mind showed two more.** A late partial refund would have been posted
  twice. And a late request that failed deleted the key, even though another request owned it by then,
  so a third request could start from nothing.
- **A third way, found while reviewing the fix.** If the commit of a new payment works but the
  confirmation gets lost, the request believes it failed and used to free the key. It no longer does
  when the key points to a payment.
- **The tests fail on the old code.** `test_lost_lock.py` has 11 cases: all seven writes that take a key,
  and four special moments. On the old code 9 fail. Capture and void already passed, because the state
  machine refuses a second one.

- **The first fix was right but slow.** With only the token and the 5-second wait, the storm passed every
  check and still took 11 minutes. The API answered 503 about 126,000 times, many of them after some
  of the work was done. With the limit at the door it took 2 minutes and 16 seconds.

## 6. Check it yourself

```bash
.venv/bin/pytest tests/integration/payments_api/test_lost_lock.py               # 11 passed
.venv/bin/pytest tests/integration/test_db_pool.py tests/unit/test_errors.py tests/unit/test_admission.py   # 7 passed
```

## 7. Interview questions

1. **What is the danger of a lock that expires?** The owner may still be running when someone else gets
   the lock, so two owners write. You need a check at the moment of writing.
2. **What is a fencing token?** A value that changes each time the lock changes hands. A write with an old
   value is refused.
3. **Why not simply use a longer lock?** Any fixed time can be exceeded: a slow disk, a long pause, an
   overloaded pool. The token is right however long it takes.
4. **How did you find this bug?** By load testing for correctness and not only for speed. After the
   storm I counted payments per key, and the count was wrong.
5. **Why refuse requests when the server is full?** A request that waits too long is work nobody is waiting for
   any more, and it holds a place in the queue. A quick 503 lets the client back off.
