"""업로드 프로토콜·속도 제한기·상태판의 기본 동작을 검사한다."""

from __future__ import annotations

import hashlib
import io
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from src.common.contracts import FileState, PeerView, StoreIOError
from src.common.transport import Conn
from src.storage.store import FileStore
from src.upload.limiter import RateLimiter
from src.upload.screen import StatusScreen
from src.upload.server import UploadServer


def free_port() -> int:
    """운영체제에서 사용 가능한 임시 포트를 구한다."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class UploadTests(unittest.TestCase):
    """한 연결에서 BITMAP과 GET을 연속 처리하는 서버를 확인한다."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="hw6-upload-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.payload = b"abcdefghijk"
        (self.root / "p1").mkdir()
        (self.root / "p1" / "sample.bin").write_bytes(self.payload)
        self.port = free_port()
        self.env = {
            "chunk_size": 8,
            "peers": [{"id": "P1", "dir": "p1", "host": "127.0.0.1", "port": self.port, "up_kbps": 10000, "down_kbps": 10000}],
            "files": [
                {"name": "sample.bin", "size": 11, "origin": "P1", "sha256": hashlib.sha256(self.payload).hexdigest()},
                {"name": "empty.bin", "size": 11, "origin": "P2", "sha256": hashlib.sha256(self.payload).hexdigest()},
            ],
        }
        self.store = FileStore(env=self.env, peer_id="P1", root=self.root, emit=lambda *_args, **_kwargs: None)
        self.store.initialize()
        self.stopping = threading.Event()
        self.server = UploadServer(env=self.env, peer_id="P1", store=self.store, stopping=self.stopping, emit=lambda *_args, **_kwargs: None)
        self.addCleanup(self.store.finalize)
        self.server.start()
        self.addCleanup(self.server.stop, 0.0)

    def test_persistent_bitmap_get_and_errors(self) -> None:
        """응답 헤더와 짧은 마지막 본문을 읽고 오류 뒤에도 연결을 재사용한다."""
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=2)
        sock.settimeout(2)
        conn = Conn(sock)
        self.addCleanup(conn.close)

        conn.send_line("BITMAP sample.bin")
        self.assertEqual(conn.read_line(), "BITMAP 2 11")
        conn.send_line("GET sample.bin 1")
        header = conn.read_line().split()
        self.assertEqual(header, ["DATA", "1", "3"])
        self.assertEqual(conn.read_exact(3), b"ijk")

        conn.send_line("GET empty.bin 0")
        self.assertEqual(conn.read_line(), "ERR NOCHUNK")
        conn.send_line("BITMAP missing.bin")
        self.assertEqual(conn.read_line(), "ERR NOFILE")
        conn.send_line("GET sample.bin nope")
        self.assertEqual(conn.read_line(), "ERR BADCMD")
        self.assertEqual(self.store.snapshot().sent_bytes, 3)

    def test_stop_grace_allows_active_upload_request_to_finish(self) -> None:
        """stop은 새 연결을 닫되 유예 중 이미 처리 중인 GET 응답은 끝내게 한다."""
        self._check_stop_grace(peer_stopping=False)

    def test_peer_stopping_preserves_active_upload_grace(self) -> None:
        """Peer가 stopping을 먼저 설정해도 진행 응답은 완료하고 다음 GET은 막는다."""
        self._check_stop_grace(peer_stopping=True)

    def _check_stop_grace(self, *, peer_stopping: bool) -> None:
        limiter_entered = threading.Event()
        allow_response = threading.Event()

        class WaitingLimiter:
            def take(self, _size: int, _cancelled=None) -> bool:
                limiter_entered.set()
                if not allow_response.wait(2):
                    raise TimeoutError("테스트 응답 허용 시간 초과")
                return True

        self.server._limiter = WaitingLimiter()
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=2)
        sock.settimeout(2)
        conn = Conn(sock)
        conn.send_line("GET sample.bin 1")
        self.assertTrue(limiter_entered.wait(2))

        if peer_stopping:
            self.stopping.set()
        stop_thread = threading.Thread(target=self.server.stop, kwargs={"grace_sec": 1.0})
        stop_thread.start()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with self.server._lock:
                listener_closed = self.server._stopped and self.server._listener is None
            if listener_closed:
                break
            time.sleep(0.01)
        self.assertTrue(listener_closed)

        allow_response.set()
        header = conn.read_line().split()
        self.assertEqual(header, ["DATA", "1", "3"])
        self.assertEqual(conn.read_exact(3), b"ijk")
        with self.assertRaises(ConnectionError):
            conn.send_line("GET sample.bin 0")
            conn.read_line()
        conn.close()
        stop_thread.join(2)
        self.assertFalse(stop_thread.is_alive())
        self.assertEqual(self.store.snapshot().sent_bytes, 3)

    def test_shared_limiter_and_stalled_bar(self) -> None:
        """같은 제한기 객체를 쓰고 정지 상태의 빈 구간을 x로 표시한다."""
        limiter = RateLimiter(1024)
        self.assertEqual(limiter.rate, 1024)
        self.assertEqual(StatusScreen._bar("1000", 4, stalled=True), "#xxx")
        self.assertEqual(StatusScreen._bar("10110000", 4, stalled=True), "x#xx")
        self.assertEqual(StatusScreen._bar("10110000", 4), "+#..")

    def test_stop_cancels_slow_upload_wait(self) -> None:
        """장시간 제한기 대기 중에도 stop이 handler를 즉시 정리한다."""
        self.server._limiter = RateLimiter(1)
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=2)
        self.addCleanup(sock.close)
        conn = Conn(sock)
        conn.send_line("GET sample.bin 0")
        deadline = time.monotonic() + 2
        while self.server._limiter._next_at == 0 and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertGreater(self.server._limiter._next_at, 0)
        started = time.monotonic()
        self.server.stop(0)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertFalse(any(t.is_alive() for t in self.server._all_handlers))

    def test_invalid_utf8_keeps_connection_usable(self) -> None:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=2)
        self.addCleanup(sock.close)
        conn = Conn(sock)
        conn.send_all(b"\xff\nBITMAP sample.bin\n")
        self.assertEqual(conn.read_line(), "ERR BADCMD")
        self.assertEqual(conn.read_line(), "BITMAP 2 11")

    def test_upload_io_failure_notifies_peer(self) -> None:
        def fail(*_args):
            raise StoreIOError("읽기 실패", operation="read", file="sample.bin")
        self.store.read_chunk = fail
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=2)
        self.addCleanup(sock.close)
        Conn(sock).send_line("GET sample.bin 0")
        self.assertTrue(self.stopping.wait(1))
        self.assertIsInstance(self.server.failure, StoreIOError)

    def test_status_screen_renders_verifying_as_down(self) -> None:
        """상태 화면에 파일 진행 상태와 최근 이벤트를 표시한다."""
        file = self.store.snapshot().files[0]
        # VERIFYING 표시 규칙은 렌더 결과에서 DOWN으로 확인한다.
        from dataclasses import replace
        view = PeerView(
            peer_id="P1", elapsed_sec=1.0, online=False, policy="random", up_kbps=10000,
            down_kbps=10000, actual_up_kbps=0.0, actual_down_kbps=0.0,
            files=(replace(file, state=FileState.VERIFYING),),
        )
        class TerminalBuffer(io.StringIO):
            def isatty(self):
                return True

        stream = TerminalBuffer()
        screen = StatusScreen(stopping=threading.Event(), period_sec=1.0, stream=stream)
        screen.start(lambda: view, lambda _n: ("START",))
        time.sleep(0.05)
        screen.stop()
        self.assertIn("DOWN", stream.getvalue())
        self.assertIn("START", stream.getvalue())
        self.assertIn("CRASHED", stream.getvalue())
        self.assertIn("2/2", stream.getvalue())

    def test_redirected_screen_does_not_render_or_start_thread(self) -> None:
        """출력이 파일·파이프일 때 ANSI 화면과 공급 함수 호출을 생략한다."""
        stream = io.StringIO()
        screen = StatusScreen(stopping=threading.Event(), period_sec=.1, stream=stream)

        def unexpected(*_args):
            self.fail("redirected screen requested data")

        screen.start(unexpected, unexpected)
        self.assertIsNone(screen._thread)
        screen.stop()
        self.assertEqual(stream.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
