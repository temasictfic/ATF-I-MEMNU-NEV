"""Per-domain request pacing, sliding-window quotas and 429 parking."""

import asyncio
import collections
from contextlib import asynccontextmanager
import time


class SlidingWindowQuota:
    """Cap requests within a rolling time window.

    Pacing alone (the token bucket below) cannot enforce hour-window or
    multi-minute caps — a 1.0 s gap technically permits 3,600 req/hr, which
    blows past OpenAIRE's anonymous 60/hr budget 60× over. This class
    tracks request timestamps in a deque and refuses to admit a new one
    when the deque is at capacity within the window. Used preventively
    (before the request is sent), in contrast with the reactive 429-park
    path which only kicks in after the server has already counted us.
    """

    def __init__(self, max_requests: int, window_seconds: float):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.timestamps: collections.deque[float] = collections.deque()

    def consume(self) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        while self.timestamps and self.timestamps[0] < cutoff:
            self.timestamps.popleft()
        if len(self.timestamps) >= self.max_requests:
            return False
        self.timestamps.append(now)
        return True

    def seconds_until_slot(self) -> float:
        if not self.timestamps:
            return 0.0
        return max(0.0, self.timestamps[0] + self.window_seconds - time.monotonic())


class RateLimiter:
    # After this many consecutive timeouts on a host with no intervening
    # success, enter degraded fast-fail mode so hung APIs cap at 5 s probes
    # and skip retry passes until a request succeeds or the TTL expires.
    _TIMEOUT_DEGRADE_THRESHOLD = 2
    _DEGRADED_TTL_SECONDS = 60.0

    def __init__(self):
        self._last_request: dict[str, float] = {}
        self._domain_locks: dict[str, asyncio.Lock] = {}
        self._domain_semaphores: dict[str, tuple[int, asyncio.Semaphore]] = {}
        self._parked_until: dict[str, float] = {}
        self._backoff_until: dict[str, float] = {}
        self._timeout_streaks: dict[str, int] = {}
        self._degraded_until: dict[str, float] = {}
        self._windows: dict[str, SlidingWindowQuota] = {}

        # Maximum simultaneous in-flight HTTP requests per host.
        # - Crossref's public pool advertises ``x-concurrency-limit: 1`` and its
        #   edge proxies also 429 overlapping polite-pool requests.
        # - arXiv Terms of Use mandate a single connection at a time alongside
        #   the 1 req / 3 s delay.
        # - Semantic Scholar (shared anon pool / strict 1 req/s keyed) and BASE
        #   (strict 1 req/s spec) avoid cold-TLS overlap and post-park pileups
        #   when serialized to 1 in-flight request.
        # - Open Library (single-IP Internet Archive edge) frequently drops
        #   overlapping cold-TLS connects with Windows ERROR_NETNAME_DELETED
        #   (64) or connect timeouts; serializing to 1 in-flight request reuses
        #   a single warm keep-alive socket and prevents burst resets.
        self._concurrency_limits: dict[str, int] = {
            "api.crossref.org": 1,
            "export.arxiv.org": 1,
            "api.semanticscholar.org": 1,
            "api.base-search.net": 1,
            "openlibrary.org": 1,
        }

        # Default rates: seconds between requests per host.
        # Tuned to stay under each API's documented unauthenticated limit
        # with 3 concurrent sources making sequential requests. Users with
        # API keys get higher effective throughput because the keyed call
        # path on S2 / PubMed is already well under the paced rate.
        self._rates = {
            # arXiv API User's Manual explicitly asks for ≤1 req / 3 s.
            # Earlier we used 1.5 s to minimize pacing latency, but under
            # sustained 3-way source concurrency Fastly still fingerprints
            # and 429s us — 3.0 s is the only rate that actually respects
            # the documented cap.
            "export.arxiv.org": 3.0,
            # Semantic Scholar anonymous pool is a *globally shared* bucket
            # across all unauthenticated users, so per-IP pacing mostly
            # shapes burst spikes rather than avoiding 429s. 1.0 s matches
            # the keyed per-user cap and lifts effective throughput ~2×
            # over the previous blanket 2.0 s default, which was tuned
            # against three-way concurrent bursts that the rotation
            # upgrade has since cut to at most two.
            "api.semanticscholar.org": 1.0,
            # NCBI E-utilities: 3 req/s unauthenticated. 0.45 s ≈ 2.22/s leaves
            # headroom for cold-TLS + keep-alive jitter under 3-way concurrency
            # (0.4 s still tripped NCBI's 3/s window on back-to-back batches).
            "eutils.ncbi.nlm.nih.gov": 0.45,
            # Crossref (Dec 2025 rate-limit regime): list/query endpoints
            # are capped at 1 req/s anonymous or 3 req/s polite. Our
            # Crossref verifier uses list/query for every search, so this
            # host-level default targets the anonymous ceiling (1.0 s).
            # Verifiers that know the user is in the polite pool pass a
            # faster `rate=` override to `acquire()`.
            "api.crossref.org": 1.0,
            # OpenAlex: 10 req/s anonymous ($0.10/day budget) or 30 req/s with
            # free API key ($1/day budget). 0.15 s ≈ 6.6/s stays comfortably
            # under both per-second caps with headroom for burst shaping.
            "api.openalex.org": 0.15,
            # OpenAIRE Graph API: no published per-IP cap. The anonymous
            # ceiling is 60 req/hour (sliding), which simple inter-request
            # pacing can't enforce; we keep a 1.0 s default as the fastest
            # safe cadence for short bursts and rely on 429-park cycles to
            # keep us under the hour cap. Authenticated users pass a
            # faster 0.5 s override (7,200 req/hr → 2 req/s) from the
            # verifier via `acquire(rate=...)`.
            "api.openaire.eu": 1.0,
            # Europe PMC publishes no hard per-IP limit and asks only that
            # clients identify themselves and avoid "abusive" patterns.
            # 0.5 s ≈ 2 req/s from a single polite client is well inside
            # that envelope, and the new two-way rotation burst (down from
            # three) means this no longer needs the conservative 2.0 s
            # blanket default.
            "www.ebi.ac.uk": 0.5,
            # Open Library documents ~100 req/min. 0.6 s ≈ 1.6 req/s keeps
            # us under that with headroom for bursts.
            "openlibrary.org": 0.6,
            # TRDizin (TÜBİTAK ULAKBİM): pace polite requests to 2 req/s to
            # avoid unpaced concurrent bursts against search.trdizin.gov.tr.
            "search.trdizin.gov.tr": 0.5,
            # BASE HTTP Interface v1.29 documents a 1 req/s ceiling.
            # Previously fell through to _default_rate (2.0 s), doubling
            # multi-variant latency under concurrent verification.
            "api.base-search.net": 1.0,
            # Web of Science Starter Free Trial allows 1 req/s (50 req/day).
            # Institutional keys override this to 0.21 s (~4.76 req/s) via
            # acquire(rate=_wos_pace_seconds()).
            "api.clarivate.com": 1.0,
        }
        self._default_rate = 2.0

    def park(self, domain: str, seconds: float) -> None:
        """Park a domain for ``seconds``, blocking new acquires until expiry.

        Called when a verifier observes a 429 response; honors the server's
        Retry-After so subsequent requests back off instead of pounding the
        same rate limit. Re-parking with a longer window extends; a shorter
        window is ignored so an earlier 429 can't be shortened by a later
        polite response.
        """
        if seconds <= 0:
            return
        expiry = time.monotonic() + seconds
        current = self._parked_until.get(domain, 0.0)
        if expiry > current:
            self._parked_until[domain] = expiry

    def backoff(self, domain: str, seconds: float) -> None:
        """Delay the next ``acquire()`` for ``domain`` without fail-fast parking.

        Unlike :meth:`park`, callers wait out the short cooldown inside
        :meth:`acquire` rather than failing immediately with
        ``RateLimitedError``. Used for short transient 429 windows (such as
        Crossref's 1 s bucket) so queued sibling sources wait politely and
        succeed instead of cascading into ``rate_limited``.
        """
        if seconds <= 0:
            return
        until = time.monotonic() + seconds
        if until > self._backoff_until.get(domain, 0.0):
            self._backoff_until[domain] = until

    def unpark(self, domain: str) -> None:
        """Clear any active park, backoff, or degraded timeout state for ``domain``."""
        self._parked_until.pop(domain, None)
        self._backoff_until.pop(domain, None)
        self._timeout_streaks.pop(domain, None)
        self._degraded_until.pop(domain, None)

    def record_timeout(self, domain: str) -> bool:
        """Record a timeout for ``domain``; return True if now in fast-fail mode.

        Two consecutive timeouts without an intervening success mark the host
        degraded for ``_DEGRADED_TTL_SECONDS`` so subsequent sources probe it
        with a tighter fast-fail timeout and skip retry passes.
        """
        now = time.monotonic()
        expiry = self._degraded_until.get(domain)
        if expiry is not None and now >= expiry:
            self._degraded_until.pop(domain, None)
            self._timeout_streaks.pop(domain, None)
        streak = self._timeout_streaks.get(domain, 0) + 1
        self._timeout_streaks[domain] = streak
        if streak >= self._TIMEOUT_DEGRADE_THRESHOLD:
            self._degraded_until[domain] = now + self._DEGRADED_TTL_SECONDS
            return True
        return False

    def record_success(self, domain: str) -> None:
        """Clear any consecutive-timeout streak / degraded fast-fail state."""
        self._timeout_streaks.pop(domain, None)
        self._degraded_until.pop(domain, None)

    def is_degraded(self, domain: str) -> bool:
        """Return True while ``domain`` is in fast-fail mode after consecutive timeouts."""
        expiry = self._degraded_until.get(domain)
        if expiry is None:
            return False
        if time.monotonic() >= expiry:
            self._degraded_until.pop(domain, None)
            self._timeout_streaks.pop(domain, None)
            return False
        return True

    def concurrency_limit_for(self, domain: str) -> int | None:
        """Return the configured max simultaneous in-flight requests for ``domain``."""
        return self._concurrency_limits.get(domain)

    @asynccontextmanager
    async def concurrency_slot(
        self, domain: str, *, max_concurrent: int | None = None
    ):
        """Bound simultaneous in-flight requests to ``domain``.

        Composes with :meth:`acquire`: callers wrap the full HTTP round-trip in
        this context manager so slow upstream responses cannot overlap past the
        server's concurrency ceiling. A waiter cancelled while queued releases
        without consuming capacity.
        """
        limit = (
            max_concurrent
            if max_concurrent is not None
            else self._concurrency_limits.get(domain)
        )
        if limit is None or limit <= 0:
            yield
            return
        cached = self._domain_semaphores.get(domain)
        if cached is None or cached[0] != limit:
            sem = asyncio.Semaphore(limit)
            self._domain_semaphores[domain] = (limit, sem)
        else:
            sem = cached[1]
        async with sem:
            yield

    def rate_for(self, domain: str) -> float:
        """Return the configured inter-request gap (seconds) for a domain.

        Used by the orchestrator to decide whether a timed-out DB is even
        worth retrying inside the short retry window — if pacing alone is
        wider than the retry timeout, the retry is guaranteed to time out
        again before its first packet leaves the box.
        """
        return self._rates.get(domain, self._default_rate)

    def parked_remaining(self, domain: str) -> float:
        """Return seconds remaining on a park window (0.0 if not parked)."""
        expiry = self._parked_until.get(domain)
        if expiry is None:
            return 0.0
        remaining = expiry - time.monotonic()
        if remaining <= 0:
            self._parked_until.pop(domain, None)
            return 0.0
        return remaining

    def register_window(
        self, domain: str, max_requests: int, window_seconds: float
    ) -> None:
        """Register or replace a sliding-window quota for ``domain``.

        Idempotent and safe to call repeatedly — used by OpenAIRE to swap
        the anonymous (60/hr) cap for the authenticated (7,200/hr) cap when
        the user adds or rotates a refresh token, without restarting the
        process. The replacement preserves no history; it starts a fresh
        window so a previously full anon-bucket doesn't strand an authed
        user behind 60 dead timestamps.

        Re-registering the *same* cap is a no-op. OpenAIRE's token manager
        re-asserts the anonymous cap on every anonymous request, and when
        that reset the history every time, the 60/hour cap never took effect.
        """
        existing = self._windows.get(domain)
        if (
            existing is not None
            and existing.max_requests == max_requests
            and existing.window_seconds == window_seconds
        ):
            return
        self._windows[domain] = SlidingWindowQuota(max_requests, window_seconds)

    def consume_window(self, domain: str) -> bool:
        """Consume one slot from the window quota; True if no window registered.

        Default-allow keeps verifiers without window caps (most of them)
        completely unaffected. The window composes with ``acquire()`` —
        both gates must pass before a request fires.
        """
        window = self._windows.get(domain)
        if window is None:
            return True
        return window.consume()

    def window_seconds_until_slot(self, domain: str) -> float:
        """Seconds until the next slot frees up (0.0 if no window or empty)."""
        window = self._windows.get(domain)
        if window is None:
            return 0.0
        return window.seconds_until_slot()

    async def acquire(self, domain: str, *, rate: float | None = None):
        """Wait for the inter-request pacing window for this domain.

        ``rate`` overrides the default per-domain pacing when the caller
        has context the limiter doesn't — e.g. Crossref's polite pool
        allows a 3× faster cadence than the anonymous pool, so the
        Crossref verifier passes ``rate=0.35`` only when it has detected
        a configured contact email.

        Note: parks (from 429 / Retry-After) are *not* waited out here.
        Sleeping through a multi-second park would push the verifier past
        its per-DB search timeout and turn a transient rate limit into a
        hard failure. Parks are instead enforced by ``check_parked_url``
        at each request site, which fails fast so the source is marked
        ``rate_limited`` immediately and the next DB can proceed.

        Waiters for one domain queue on a per-domain lock and each sleeps
        only while holding it. A waiter that is cancelled (per-DB
        ``wait_for`` timeout, user Stop, strong-match early exit) therefore
        gives up its place without consuming a slot. The previous
        implementation reserved ``last_request`` in the future *before*
        sleeping and never released it on cancellation, so for slow-paced
        hosts like arXiv every timed-out attempt pushed the queue a further
        3 s out and the backlog fed itself.
        """
        if rate is None:
            rate = self._rates.get(domain, self._default_rate)

        lock = self._domain_locks.get(domain)
        if lock is None:
            lock = self._domain_locks[domain] = asyncio.Lock()

        async with lock:
            now = time.monotonic()
            last = self._last_request.get(domain)
            wait_until = (last + rate) if last is not None else 0.0
            backoff_until = self._backoff_until.get(domain, 0.0)
            wait_time = max(wait_until, backoff_until) - now
            if wait_time > 0:
                await asyncio.sleep(wait_time)
            finished = time.monotonic()
            if backoff_until and finished >= backoff_until:
                self._backoff_until.pop(domain, None)
            self._last_request[domain] = finished


rate_limiter = RateLimiter()
