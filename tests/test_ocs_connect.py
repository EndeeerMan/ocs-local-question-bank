"""模拟 DNS、TCP 和 TLS，不打开真实套接字。"""
from concurrent.futures import Future
from contextlib import closing
import http.client
import socket
import ssl
import threading
import time
import unittest
from unittest.mock import Mock, patch

from ocs_proxy import transport as ocs_connect
from ocs_proxy.transport import connect_before, response_before


class ConnectBefore(unittest.TestCase):
    def test_timer_interrupt_is_a_timeout_even_when_clock_has_not_ticked(self):
        # Windows 的 monotonic 可能尚未进入下一个时钟刻度，连接已被定时关闭。
        def fake_timer(interval, callback, args=()):
            def interrupt():
                callback(*args)
                if failure:
                    raise failure
                return closing(Mock())

            conn.getresponse.side_effect = interrupt
            return Mock()

        with patch.object(ocs_connect, "connect_before"), patch.object(ocs_connect.threading, "Timer", fake_timer):
            for failure in (ConnectionResetError(), None):
                with self.subTest(failure=failure):
                    conn = Mock(timeout=10)
                    with self.assertRaises(TimeoutError):
                        with response_before(conn, "GET", "/", {}, time.monotonic() + 1):
                            self.fail("截止时间已到，不应再交付响应")
                    conn.close.assert_called_once()

    def test_success_hands_back_open_connection_without_sending(self):
        conn = http.client.HTTPConnection("example.test", timeout=10)
        self.addCleanup(conn.close)
        sock = Mock()
        conn._create_connection = Mock(return_value=sock)
        self.assertIsNone(connect_before(conn, time.monotonic() + 2))
        self.assertIs(conn.sock, sock)
        self.assertTrue(0 < conn.timeout <= 2)
        sock.sendall.assert_not_called()
        sock.close.assert_not_called()

    def test_expired_deadline_does_not_start(self):
        conn = Mock(timeout=10)
        with self.assertRaises(TimeoutError):
            connect_before(conn, time.monotonic() - 1)
        conn.connect.assert_not_called()

    def test_original_exception_is_preserved(self):
        for exc in (socket.gaierror(socket.EAI_AGAIN, "dns"), ConnectionResetError("tcp"),
                    ssl.SSLCertVerificationError(1, "certificate"), ssl.SSLEOFError("tls"),
                    TimeoutError("connect")):
            with self.subTest(error=type(exc)):
                conn = Mock(timeout=1)
                conn.connect.side_effect = exc
                with self.assertRaises(type(exc)) as caught:
                    connect_before(conn, time.monotonic() + 1)
                self.assertIs(caught.exception, exc)
                conn.request.assert_not_called()

    def test_blocked_dns_keeps_slot_and_late_socket_is_closed(self):
        release, closed = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        daemon = []
        conn = http.client.HTTPConnection("example.test", timeout=0.2)
        sock = Mock()
        sock.close.side_effect = closed.set

        def create(*args):
            daemon.append(threading.current_thread().daemon)
            release.wait(3)
            return sock

        conn._create_connection = create
        slots = threading.BoundedSemaphore(1)
        with patch.object(ocs_connect, "_SLOTS", slots):
            start = time.monotonic()
            with self.assertRaises(TimeoutError):
                try:
                    connect_before(conn, start + 8)
                finally:
                    conn.close()  # 此时 socket 尚未返回。
            self.assertLess(time.monotonic() - start, 1.5)
            self.assertEqual(daemon, [True])
            second = Mock(timeout=0.05)
            with self.assertRaises(TimeoutError):
                connect_before(second, time.monotonic() + 1)
            second.connect.assert_not_called()
            release.set()
            self.assertTrue(closed.wait(1))
            self.assertTrue(slots.acquire(timeout=1))
            slots.release()
        self.assertIsNone(conn.sock)
        sock.sendall.assert_not_called()

    def test_slow_handshake_uses_earlier_request_deadline(self):
        release, closed = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        raw, wrapped, context = Mock(), Mock(), Mock()
        wrapped.close.side_effect = closed.set

        def handshake(*args, **kwargs):
            release.wait(3)
            return wrapped

        context.wrap_socket.side_effect = handshake
        conn = http.client.HTTPSConnection("example.test", timeout=10, context=context)
        conn._create_connection = Mock(return_value=raw)
        start = time.monotonic()
        with self.assertRaises(TimeoutError):
            try:
                connect_before(conn, start + 0.2)
            finally:
                conn.close()
        self.assertLess(time.monotonic() - start, 1.5)
        raw.close.assert_called_once()
        release.set()
        self.assertTrue(closed.wait(1))
        self.assertIsNone(conn.sock)
        raw.sendall.assert_not_called()
        wrapped.sendall.assert_not_called()

    def test_serial_tcp_addresses_share_one_budget(self):
        release, closed = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        first, second = Mock(), Mock()
        first.connect.side_effect = ConnectionRefusedError()
        second.connect.side_effect = lambda *_: release.wait(3)
        second.close.side_effect = closed.set
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 80))
                     for ip in ("192.0.2.1", "192.0.2.2")]
        conn = http.client.HTTPConnection("example.test", timeout=0.2)
        with (patch("socket.getaddrinfo", return_value=addresses),
              patch("socket.socket", side_effect=[first, second])):
            start = time.monotonic()
            with self.assertRaises(TimeoutError):
                try:
                    connect_before(conn, start + 5)
                finally:
                    conn.close()
            self.assertLess(time.monotonic() - start, 1.5)
            first.close.assert_called_once()
            second.connect.assert_called_once()
            release.set()
            self.assertTrue(closed.wait(1))
        second.sendall.assert_not_called()

    def test_finish_during_cancellation_closes_socket(self):
        class LateReturn(Future):
            def result(self, timeout=None):
                super().result(timeout)
                raise TimeoutError

        conn = Mock(timeout=2)
        with patch.object(ocs_connect, "Future", LateReturn), self.assertRaises(TimeoutError):
            connect_before(conn, time.monotonic() + 1)
        conn.close.assert_called_once()
        conn.request.assert_not_called()

    def test_failed_thread_start_releases_slot(self):
        slots = threading.BoundedSemaphore(1)
        with (patch.object(ocs_connect, "_SLOTS", slots),
              patch.object(threading.Thread, "start", side_effect=RuntimeError("full"))):
            with self.assertRaises(RuntimeError):
                connect_before(Mock(timeout=1), time.monotonic() + 1)
        self.assertTrue(slots.acquire(blocking=False))
        slots.release()
