"""Bounded retries for provider calls that explicitly permit another attempt."""

import errno
import socket
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

BACKOFF_SECONDS = (2, 8, 30)


class RetryableProviderError(Exception):
    def __init__(self, error, retry_after=None):
        super().__init__(str(error))
        self.error = error
        self.retry_after = retry_after


def is_transient_connection_error(error):
    if isinstance(error, socket.gaierror):
        return error.errno == socket.EAI_AGAIN
    return isinstance(error, (ConnectionError, TimeoutError)) or (
        isinstance(error, OSError) and error.errno in {
            errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH,
        })


def _retry_after_seconds(header):
    if not header:
        return None
    value = header.strip()
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        target = parsedate_to_datetime(value)
    except (ValueError, OverflowError):
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return max(0, (target - datetime.now(timezone.utc)).total_seconds())


def call_with_retry(call, timeout):
    """Pass remaining request time to each retry and preserve the original error."""
    deadline = time.monotonic() + timeout
    for fallback in (*BACKOFF_SECONDS, None):
        try:
            return call(timeout)
        except RetryableProviderError as failure:
            if fallback is None:
                raise failure.error from None
            delay = _retry_after_seconds(failure.retry_after)
            if delay is None:
                delay = fallback
            # Retry-After is a minimum wait. If it exceeds either limit, give up.
            if delay > BACKOFF_SECONDS[-1] or delay >= deadline - time.monotonic():
                raise failure.error from None
            if delay:
                time.sleep(delay)
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise failure.error from None
