"""
services/groq_retry.py
────────────────────────
Reusable retry-with-backoff + proactive rate limiting for Groq API calls.

Two independent pieces, meant to be used together:

  GroqRateLimiter    — proactive throttle. Call wait_for_budget() BEFORE each
                       request to sleep if issuing it would exceed the
                       account's tokens-per-minute (TPM) limit. Call
                       record_usage() AFTER a successful call with the real
                       token count so the rolling window stays accurate.

  call_groq_with_retry — reactive retry. Wraps a single Groq SDK call and
                       retries on 429 (rate limit) and transient server/
                       connection errors, honoring the `Retry-After` header
                       when present, falling back to exponential backoff
                       with jitter otherwise. Raises GroqRetryExhausted if
                       every attempt fails — callers must NOT swallow that
                       silently (see indexing_service.py for how it's
                       handled: logged clearly and persisted to the
                       failed_parses table instead of being dropped).

Not Groq-specific in structure — the same pattern works for any provider's
SDK; only the caught exception types are Groq's.
"""

import random
import re
import threading
import time
from typing import Callable, Optional, TypeVar

import groq

T = TypeVar("T")


# ─────────────────────────────────────────────────────────────
# Exception raised when all retries are exhausted
# ─────────────────────────────────────────────────────────────
class GroqRetryExhausted(Exception):
    """
    Raised by call_groq_with_retry() when every retry attempt failed.
    Carries enough context (label, attempt count, last error) for the
    caller to log clearly and/or persist to a failed-parses table —
    never swallow this silently.
    """

    def __init__(self, label: str, attempts: int, last_error: BaseException):
        self.label       = label
        self.attempts    = attempts
        self.last_error  = last_error
        super().__init__(
            f"Groq call '{label or 'unlabeled'}' failed after {attempts} attempt(s): "
            f"{type(last_error).__name__}: {last_error}"
        )


class GroqQuotaExhausted(GroqRetryExhausted):
    """
    Raised on a 429 that won't clear within a sensible wait — Groq's daily
    token/request quota (TPD/RPD), or any Retry-After longer than
    `max_wait_secs`. Retrying in-request would just block for minutes or
    hours, so this fails fast. `stop_batch = True` tells batch callers
    (indexing_service._parse_sequential) to stop the whole run rather than
    burn through every remaining resume hitting the same wall.
    """
    stop_batch = True


# ─────────────────────────────────────────────────────────────
# Retry wrapper
# ─────────────────────────────────────────────────────────────
def _retry_after_seconds(e: groq.RateLimitError) -> Optional[float]:
    """Read the Retry-After header from a 429 response, if Groq sent one."""
    try:
        header = e.response.headers.get("retry-after")
        if header:
            return float(header)
    except Exception:
        pass
    return None


def _is_daily_quota(e: groq.RateLimitError) -> bool:
    """Groq's 429 message names the exhausted limit, e.g. 'tokens per day (TPD)'."""
    msg = str(e).lower()
    return "per day" in msg or "(tpd)" in msg or "(rpd)" in msg


def _backoff_seconds(attempt: int, base_delay: float, max_delay: float) -> float:
    """Exponential backoff (base_delay * 2**(attempt-1)), capped at max_delay,
    with +/-25% random jitter so multiple concurrent callers that all failed
    at once don't retry in lockstep (thundering herd)."""
    delay  = min(base_delay * (2 ** (attempt - 1)), max_delay)
    jitter = delay * 0.25
    return max(0.1, delay + random.uniform(-jitter, jitter))


def call_groq_with_retry(
    fn:          Callable[[], T],
    *,
    label:       str = "",
    max_retries: int = 5,
    base_delay:  float = 1.0,
    max_delay:   float = 60.0,
    max_wait_secs: float = 120.0,
) -> T:
    """
    Call `fn()` — a zero-arg callable that performs ONE Groq SDK request —
    with automatic retry on rate limiting and transient errors.

      - groq.RateLimitError (429): honors the `Retry-After` header if Groq
        sent one; otherwise exponential backoff starting at `base_delay`
        seconds, doubling each retry, capped at `max_delay`.
      - groq.APIConnectionError / groq.InternalServerError (5xx): also
        retried with the same exponential backoff (no Retry-After header
        exists for these, so backoff is always used).
      - Any other exception is NOT retried — it propagates immediately,
        since retrying e.g. an AuthenticationError or BadRequestError would
        just fail identically every time.

    Raises GroqRetryExhausted after `max_retries` failed attempts, or
    GroqQuotaExhausted immediately on a daily-quota 429 / a Retry-After
    longer than `max_wait_secs`. The caller is responsible for handling
    that — do not catch-and-ignore it.
    """
    last_error: Optional[BaseException] = None

    for attempt in range(1, max_retries + 1):
        try:
            return fn()
        except groq.RateLimitError as e:
            last_error = e
            wait = _retry_after_seconds(e)
            if _is_daily_quota(e) or (wait is not None and wait > max_wait_secs):
                print(f"[GroqRetry] {label or 'call'}: quota exhausted "
                      f"(retry-after={wait}) — not retrying: {e}")
                raise GroqQuotaExhausted(label, attempt, e)
            source = "Retry-After header"
            if wait is None:
                wait   = _backoff_seconds(attempt, base_delay, max_delay)
                source = "exponential backoff"
            print(
                f"[GroqRetry] {label or 'call'}: 429 rate limit "
                f"(attempt {attempt}/{max_retries}) — waiting {wait:.1f}s ({source})"
            )
        except (groq.APIConnectionError, groq.APITimeoutError, groq.InternalServerError) as e:
            last_error = e
            wait = _backoff_seconds(attempt, base_delay, max_delay)
            print(
                f"[GroqRetry] {label or 'call'}: transient error "
                f"({type(e).__name__}: {e}) (attempt {attempt}/{max_retries}) "
                f"— waiting {wait:.1f}s (exponential backoff)"
            )

        if attempt < max_retries:
            time.sleep(wait)

    raise GroqRetryExhausted(label, max_retries, last_error)


# ─────────────────────────────────────────────────────────────
# Proactive TPM (tokens-per-minute) throttle
# ─────────────────────────────────────────────────────────────
class GroqRateLimiter:
    """
    Sliding-window throttle for tokens/minute AND requests/minute.
    Thread-safe — safe to share one instance across a ThreadPoolExecutor.

    Usage per call:
        token = limiter.wait_for_budget(estimated_tokens, label="...")   # before
        completion = call_groq_with_retry(lambda: client.chat...(...))
        limiter.record_usage(token, completion.usage.total_tokens)       # after
        limiter.sync_from_headers(response_headers)                       # optional

    The local window only sees calls made by THIS process. sync_from_headers()
    feeds in Groq's own x-ratelimit-* response headers, which reflect usage
    across every process/worker sharing the API key — so the throttle stays
    accurate with multiple uvicorn workers or concurrent users.
    """

    def __init__(self, tpm_limit: int, rpm_limit: int = 0, window_secs: float = 60.0):
        self.tpm_limit   = tpm_limit
        self.rpm_limit   = rpm_limit          # 0 = no request-count limit
        self.window_secs = window_secs
        # [[reservation_token, timestamp, token_count], ...] — a plain list,
        # not a deque, because record_usage() needs to find and update ITS
        # OWN entry (by token), not just "whatever's newest". Pruning still
        # only ever removes from the front (oldest first).
        self._events: list = []
        self._lock = threading.Lock()
        # Server-reported state (from response headers): tokens left in the
        # current window and when that window resets.
        self._server_remaining: Optional[int] = None
        self._server_reset_at:  float = 0.0

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_secs
        while self._events and self._events[0][1] < cutoff:
            self._events.pop(0)

    def _current_usage(self, now: float) -> int:
        self._prune(now)
        return sum(tokens for _, _, tokens in self._events)

    def wait_for_budget(self, estimated_tokens: int, label: str = "") -> object:
        """
        Block until issuing a call of `estimated_tokens` would NOT push the
        rolling window over the TPM/RPM limits. Reserves the estimate
        immediately on return and hands back a reservation token — pass that
        to record_usage() afterwards to correct it to the real token count.

        A single request larger than the whole TPM budget can never "fit";
        it's clamped so it goes out once the window is empty (previously
        this case raised IndexError on the empty window and the resume
        failed without ever reaching Groq).
        """
        while True:
            token, sleep_for, status = self._try_reserve(estimated_tokens)
            if token is not None:
                return token
            print(f"[GroqLimiter] {label or 'call'}: {status} — sleeping {sleep_for:.1f}s")
            # Sleep OUTSIDE the lock so other threads can still record_usage()
            # (which frees budget) while this one waits.
            time.sleep(sleep_for)

    def try_reserve(self, estimated_tokens: int) -> Optional[object]:
        """Non-blocking wait_for_budget(): a reservation token if budget is free now, else None."""
        return self._try_reserve(estimated_tokens)[0]

    def _try_reserve(self, estimated_tokens: int):
        """Returns (token, 0, "") on success, else (None, seconds_to_wait, status_text)."""
        estimated_tokens = min(estimated_tokens, self.tpm_limit)
        with self._lock:
            now  = time.time()
            used = self._current_usage(now)

            server_wait = 0.0
            if (self._server_remaining is not None and now < self._server_reset_at
                    and self._server_remaining < estimated_tokens):
                server_wait = self._server_reset_at - now

            tokens_ok = used + estimated_tokens <= self.tpm_limit
            rpm_ok    = not self.rpm_limit or len(self._events) < self.rpm_limit

            if tokens_ok and rpm_ok and server_wait <= 0:
                token = object()
                self._events.append([token, now, estimated_tokens])
                if self._server_remaining is not None:
                    self._server_remaining -= estimated_tokens
                return token, 0.0, ""

            local_wait = 0.0
            if self._events and not (tokens_ok and rpm_ok):
                local_wait = (self._events[0][1] + self.window_secs) - now + 0.05
            status = (f"window={used}+{estimated_tokens}/{self.tpm_limit} TPM, "
                      f"{len(self._events)}/{self.rpm_limit or '-'} RPM, "
                      f"server_remaining={self._server_remaining}")
            return None, max(0.1, local_wait, server_wait), status

    def record_usage(self, token: object, actual_tokens: int) -> None:
        """
        Replace THIS call's reservation (identified by the token
        wait_for_budget() returned) with the real usage Groq reported.
        If the reservation already aged out of the window it's a no-op.
        """
        with self._lock:
            for entry in self._events:
                if entry[0] is token:
                    entry[2] = actual_tokens
                    return

    def sync_from_headers(self, headers) -> None:
        """Adopt Groq's x-ratelimit-remaining-tokens / -reset-tokens headers."""
        try:
            remaining = headers.get("x-ratelimit-remaining-tokens")
            reset     = headers.get("x-ratelimit-reset-tokens")
            if remaining is None:
                return
            with self._lock:
                self._server_remaining = int(float(remaining))
                self._server_reset_at  = time.time() + _parse_duration(reset or "0s")
        except Exception:
            pass   # headers are an optimisation — never fail a call over them


def _parse_duration(value: str) -> float:
    """Parse Groq's reset durations like '7.66s', '2m59.56s', '1h2m3s', '120ms'."""
    total = 0.0
    for amount, unit in re.findall(r"([\d.]+)(ms|h|m|s)", value):
        amount = float(amount)
        total += {"h": 3600, "m": 60, "s": 1, "ms": 0.001}[unit] * amount
    return total
