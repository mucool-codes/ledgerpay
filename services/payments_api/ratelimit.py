"""Per-API-key token-bucket rate limiting in Redis.

A bucket holds up to ``burst`` tokens and refills at ``rps`` tokens per second. Each request
takes one token; with none left the request is refused with 429 and a ``Retry-After``.

The read-refill-take-write cycle is one Lua script. Redis runs a script start to finish without
interleaving any other command, so 1,000 concurrent requests cannot both see "one token left".
The script reads the clock with Redis ``TIME`` rather than taking it from the caller, so API
instances with slightly different clocks still share one consistent bucket.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from redis.asyncio import Redis

_BUCKET_SCRIPT = """
local rate  = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local t     = redis.call('TIME')
local now   = t[1] * 1000 + math.floor(t[2] / 1000)
local d      = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(d[1])
local ts     = tonumber(d[2])
if tokens == nil then tokens = burst; ts = now end
tokens = math.min(burst, tokens + math.max(0, now - ts) * rate / 1000)
local allowed, retry_ms = 0, 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
else
  retry_ms = math.ceil((1 - tokens) * 1000 / rate)
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', now)
-- Idle for burst/rate seconds means full again, so the key can be forgotten.
redis.call('PEXPIRE', KEYS[1], math.ceil(burst * 1000 / rate) + 1000)
return {allowed, retry_ms}
"""


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after_seconds: int  # whole seconds, at least 1 when refused


class RateLimiter:
    def __init__(self, redis: Redis) -> None:
        self._script = redis.register_script(_BUCKET_SCRIPT)

    async def take(self, bucket: str, rps: float, burst: int) -> Decision:
        allowed, retry_ms = await self._script(keys=[f"lp:rl:{bucket}"], args=[rps, burst])
        if allowed:
            return Decision(True, 0)
        return Decision(False, max(1, math.ceil(int(retry_ms) / 1000)))
