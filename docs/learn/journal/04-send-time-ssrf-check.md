# 04b. Checking the webhook address at send time

Thread: Events, follow-up to [entry 04](04-events-outbox-kafka-webhooks.md) and
[entry 06](06-redis-and-hardening.md). The threat is described in
[`../../security.md`](../../security.md), section 4.

## 1. What was built

Merchants choose the URL we send webhooks to, so a hostile one could point us at our own
network. Entry 06 added a check when the URL is registered; this change repeats it right before
every send, and connects only to an address that passed. It also turns off a "local only"
exception that would have been live in production, and adds a CI step that keeps it off.

## 2. Why it was designed this way

- **Check at send time too.** DNS can change: a hostname that was public at registration can point
  at `169.254.169.254` a day later.
- **Connect to the checked address, not the hostname.** Check, then give the hostname to the HTTP
  client, and DNS is looked up twice; a hostile DNS server can answer differently the second
  time. So the request goes to the approved IP, with the original name in the `Host` header and in
  TLS. Rejected: check then send normally (leaves that gap).
- **One connection per webhook.** The HTTP client reuses connections by address. Two merchants
  behind one shared address could then share a TLS connection whose certificate was checked for
  only one of them, so each request sends `Connection: close`. Cost: a new handshake per webhook.
- **An unsafe URL is an ordinary failed attempt.** It is logged, retried and dead-lettered like any
  other, so a merchant who fixes their DNS recovers without help.
- **Up to three approved addresses, IPv4 first.** Moving to the next one happens only if the
  connection failed, before anything was sent, so it cannot cause a duplicate.
- **5 seconds for the whole attempt.** httpx applies its timeout to each phase separately, so a
  merchant that trickled its answer could hold a partition for longer. DNS is now included too.
- **The safe choice is the default.** `Deliverer` uses the real check unless given another; tests
  must opt out.
- **Check the merged production config, not the files.** Each Compose file looked fine alone.

## 3. Concepts used

[SSRF](../concepts.md#ssrf-server-side-request-forgery) ·
[DNS rebinding](../concepts.md#dns-rebinding) ·
[IP pinning with SNI](../concepts.md#ip-pinning-with-sni) ·
[Merged configuration](../concepts.md#merged-configuration-overlays)

## 4. Code walkthrough

1. `services/webhook_dispatcher/deliver.py`, `_post`: signs the body, then calls
   `post_to_checked_address` inside `asyncio.timeout`. Refused, malformed and unresolvable URLs
   become a failed attempt with no response code.
2. `services/webhook_dispatcher/safe_http.py`: runs the check, swaps the hostname for an approved
   IP, and sets `Host` and `sni_hostname`.
3. `libs/common/netguard.py` (entry 06): decides which addresses are public.
4. `services/webhook_dispatcher/__main__.py`: passes the `allow_private_webhook_urls` setting in,
   and ignores proxy settings from the environment.
5. `services/webhook_dispatcher/runner.py`, `run_until_stopped`: see the last bug below.
6. `infra/docker-compose.prod.yml` and `scripts/check_prod_compose.py`: the production override
   and the check on it.

## 5. What went wrong and how it was fixed

- **The SSRF guard would have been off in production.** `infra/compose/payments-api.yml` sets
  `LEDGERPAY_ALLOW_PRIVATE_WEBHOOK_URLS: "true"` for the local test merchant, with a comment that
  production must leave it unset. But production layers `docker-compose.prod.yml` over those same
  files, and Compose merges environment maps, so the value carried through. It was found while
  adding the same line for the dispatcher, before anything was deployed. The overlay now sets it
  to `"false"`. `scripts/check_prod_compose.py` was run without that line first and named
  `payments-api` and `webhook-dispatcher`; with the line it passes. Lesson: a comment is not a
  control.
- **A malformed hostname would have crashed the dispatcher.** A name part longer than 63 characters
  makes Python's DNS call raise `UnicodeError`, not the guard's own error. The dispatcher treats
  any `ValueError` from the check as a failed attempt, and a test covers it.
- **A dead consumer left a process that looked alive.** This bug was in entry 04's code, found while
  rereading `__main__.py`. The process waited only for the stop signal, so if a consumer loop died
  (say the database was briefly down), it stayed up and delivered nothing, and Docker had no reason
  to restart it. `run_until_stopped` now exits with the error, Docker restarts the process, and
  uncommitted messages are read again. A message that can never be processed now shows up as a
  restart loop instead of silence.
- **The seeded merchants' webhooks went nowhere.** `scripts/seed.py` registered
  `http://merchant-server:9001` and `:9002`, but the Compose service is `test-merchant` on port
  8091, so every local webhook failed. Nothing caught it because the CI job only checked that
  containers were healthy. The two merchants also have different signing secrets while there was
  one receiver, so fixing the address alone would have left merchant B failing signature checks;
  there is now one receiver per merchant. `infra/check_compose_health.sh` now also creates and
  captures a payment for each merchant and waits for the webhooks
  (`scripts/check_webhook_delivery.py`). Lesson: healthy is not the same as connected.
- **Not verified here:** no real merchant on the public internet was called, and nothing ran on AWS.
  The connection and certificate tests use real sockets and real TLS on localhost with a
  self-signed certificate. IPv6 delivery has no test.

## 6. Check it yourself

```bash
make install
.venv/bin/pytest tests/unit/test_webhook_safe_http.py tests/unit/test_check_prod_compose.py
python3 scripts/check_prod_compose.py     # needs the docker compose command, not a running Docker
```

Expected: the tests pass and the script prints `ok: ... is off in all ... production services`.
Delete the `LEDGERPAY_ALLOW_PRIVATE_WEBHOOK_URLS` line from `infra/docker-compose.prod.yml` and run
the script again: it names the services and exits with 1.

With the stack running (`make up`), `python3 scripts/check_webhook_delivery.py` sends one payment
per seeded merchant through the real API, Kafka and dispatcher, and prints what each received.

## 7. Interview questions

1. **Why is checking a webhook URL at registration not enough?** The hostname's DNS record belongs
   to the merchant and can be changed to an internal address afterwards.
2. **You check right before sending. What gap is left?** A second DNS lookup when the client
   connects. Connecting to the exact address that was checked removes it.
3. **If you connect to an IP, how does HTTPS still work?** The hostname is sent in SNI and the
   certificate is verified against it, so a certificate for another name is refused.
4. **Why not follow redirects?** The redirect target has not been checked and could be internal.
5. **How did a local-only setting nearly reach production, and what stops it now?** Overlay files
   only change the keys they mention. CI renders the merged production config and fails if the
   setting is on.
