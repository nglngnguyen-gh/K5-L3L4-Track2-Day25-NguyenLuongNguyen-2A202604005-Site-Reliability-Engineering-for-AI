"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # degraded answer beats no answer when main-large is down
    "max_attempts": 4,               # total tries per model (1 = no retry)
    "request_timeout_s": 10.0,       # per provider call
    "max_inflight": 12,              # Little: ~16 req/s x 0.41 s = 6.6 busy + short queue (C)
    "tenant_rate_per_s": 10.0,       # > a normal tenant's 8 req/s, << noisy's 30 req/s (C)
    "tenant_burst": 20,              # absorbs Poisson spikes of a normal tenant (C)
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 2.0,          # how long the breaker stays open (B)
}


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    `retry_after_s` is the provider's `retry-after` header when it sent a 429,
    else None. TODO: exponential backoff with full jitter, honour retry-after,
    and cap the delay so a retry never blows the TTFT SLO on its own.
    """
    # Exponential ceiling: BASE, 2*BASE, 4*BASE, ... but never above CAP.
    ceiling = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** (attempt - 1)))
    if retry_after_s is not None:
        # The provider told us when it will accept us again: waiting less just
        # earns another 429. Still cap it so one retry cannot eat the SLO.
        return min(max(retry_after_s, 0.0), BACKOFF_CAP_S)
    # Full jitter: uniform in [0, ceiling] so clients do not retry in lockstep.
    return rng.uniform(0.0, ceiling)


# Backoff knobs (seconds). Starting points only: measure and justify in REPORT.md.
BACKOFF_BASE_S = 0.1
BACKOFF_CAP_S = 1.0


def is_retryable(status: int) -> bool:
    """Which provider statuses are worth retrying? TODO: decide and justify."""
    # 429 = rate limited (transient), 5xx = server-side failure (often transient),
    # 504 = the gateway's own timeout. Other 4xx mean the request itself is
    # wrong, so sending it again gives the same answer and only adds load.
    return status == 429 or 500 <= status < 600


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """TODO: closed -> open after N consecutive failures -> half-open after
    `reset_s` (let one probe through) -> closed on success / open on failure.
    The starter never opens, so every request keeps hammering a dead model."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self.failures = 0            # consecutive failures while closed
        self.opened_at = 0.0         # when we last moved to "open"
        self.probe_started = None    # when the half-open probe was let through
        self.lock = threading.Lock() # the gateway calls us from many threads

    def allow(self) -> bool:
        with self.lock:
            t = now()
            if self.state == "closed":
                return True
            if self.state == "open":
                if t - self.opened_at < self.reset_s:
                    return False     # fail fast: do not hammer a dead model
                self.state = "half_open"
                self.probe_started = t
                return True          # this request is the single probe
            # half_open: one probe at a time. If the probe never reported back
            # (e.g. crashed), let a new one through after reset_s so we never
            # get stuck half-open forever.
            if self.probe_started is None or t - self.probe_started >= self.reset_s:
                self.probe_started = t
                return True
            return False

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.state = "closed"
                self.failures = 0
                self.probe_started = None
                return
            if self.state == "half_open":
                # Probe failed: the model is still down, back to open.
                self._open()
                return
            self.failures += 1
            if self.state == "closed" and self.failures >= self.failure_threshold:
                self._open()

    def _open(self) -> None:
        self.state = "open"
        self.opened_at = now()
        self.failures = 0
        self.probe_started = None


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant. The starter allows everything.
    TODO: refill `rate_per_s` tokens per second up to `burst`; take one per
    request; must be thread-safe (the gateway is multi-threaded)."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.lock = threading.Lock()
        self.tokens = float(burst)   # start full so a quiet tenant can burst
        self.last = now()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            # Lazy refill: add the tokens earned since the last call, capped.
            self.tokens = min(float(self.burst), self.tokens + (t - self.last) * self.rate_per_s)
            self.last = t
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False             # gateway answers 429 tenant_rate_limit


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Called before a request is admitted. Return True to answer 503 now
    (fast failure) instead of queueing a request that will miss the SLO anyway.
    `inflight` = requests currently inside the gateway; `recent_p95_ttft_ms` =
    p95 TTFT of the last ~50 completed requests (None until enough data).
    TODO: shed on CONFIG["max_inflight"] and/or on latency."""
    # Hard cap from Little's law: past it, a new request only queues behind
    # the others and will miss the TTFT SLO anyway, so fail it fast.
    if inflight >= CONFIG["max_inflight"]:
        return True
    # Latency guard: if recent TTFT is already near the SLO, stop adding to the
    # queue. Only above a floor of inflight requests, so that the window keeps
    # getting fresh completions and we never shed everything forever.
    if (recent_p95_ttft_ms is not None and recent_p95_ttft_ms > SHED_P95_TTFT_MS
            and inflight >= SHED_MIN_INFLIGHT):
        return True
    return False


# Shedding knobs: justify in REPORT.md.
SHED_P95_TTFT_MS = 700.0   # below the 800 ms SLO, leaves headroom
SHED_MIN_INFLIGHT = 6      # = main-large decode slots


def now() -> float:
    return time.monotonic()
