"""OCS 单题的重试策略。无共享计数器，等待只占用本题的工作线程。"""
from datetime import timezone
from email.utils import parsedate_to_datetime
import errno
import http.client
import random
import socket
import ssl
import time


RETRY_STATUS = {408, 429, 500, 502, 503, 504, 529}


def transient(error):
    if isinstance(error, ssl.SSLCertVerificationError):
        return False
    if isinstance(error, ssl.SSLError):
        return (isinstance(error, (ssl.SSLEOFError, ssl.SSLZeroReturnError, ssl.SSLSyscallError))
                or getattr(error, "reason", None) in (
                    None, "UNEXPECTED_EOF_WHILE_READING", "TLSV1_ALERT_INTERNAL_ERROR"))
    if isinstance(error, socket.gaierror):
        return error.errno == socket.EAI_AGAIN
    return (isinstance(error, (ConnectionError, TimeoutError, http.client.IncompleteRead))
            or getattr(error, "errno", None) in (errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH,
                                                errno.ETIMEDOUT, 10050, 10051, 10060, 10065))


def _retry_after(value):
    if not value:
        return 0
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return int(value) if len(value) < 10 else float("inf")
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0, date.timestamp() - time.time())
    except (TypeError, ValueError, OSError, OverflowError):
        return 0


def retry_delay(number, retry_after=None):
    # 并发题目错开重连，服务商指定的最短等待时间优先。
    backoff = min(0.5 * 2 ** (number - 1), 5) + random.uniform(0, 0.2)
    return max(backoff, _retry_after(retry_after))
