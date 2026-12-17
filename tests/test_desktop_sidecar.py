"""Black-box lifecycle tests for the Tauri-owned Python sidecar."""
from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event, Thread
from unittest.mock import Mock, patch
from urllib.request import urlopen

from server import desktop_sidecar
from server.runtime_endpoint import (
    RUNTIME_HOST_ENV,
    RUNTIME_PORT_ENV,
    configure_runtime_endpoint,
    runtime_http_origin,
)

ROOT = Path(__file__).resolve().parents[1]
SIDECAR_SOURCE = ROOT / "server" / "desktop_sidecar.py"
PACKAGED_SIDECAR = (
    ROOT / "src-tauri" / "binaries" / "ga-hub-sidecar-x86_64-pc-windows-msvc.exe"
)


def _current_packaged_sidecar_is_staged() -> bool:
    try:
        return (
            PACKAGED_SIDECAR.is_file()
            and PACKAGED_SIDECAR.stat().st_mtime_ns >= SIDECAR_SOURCE.stat().st_mtime_ns
        )
    except OSError:
        return False


class OwnerStdinReaderTests(unittest.TestCase):
    def test_runtime_endpoint_tracks_random_listener_and_formats_ipv6(self) -> None:
        with patch.dict(
            os.environ,
            {RUNTIME_HOST_ENV: "stale-host", RUNTIME_PORT_ENV: "8765"},
        ):
            configure_runtime_endpoint("::1", 35204)
            self.assertEqual(os.environ[RUNTIME_HOST_ENV], "::1")
            self.assertEqual(os.environ[RUNTIME_PORT_ENV], "35204")
            self.assertEqual(
                runtime_http_origin("127.0.0.1", 8765),
                "http://[::1]:35204",
            )

    def test_runtime_endpoint_falls_back_from_invalid_inherited_port(self) -> None:
        with patch.dict(
            os.environ,
            {RUNTIME_HOST_ENV: "127.0.0.1", RUNTIME_PORT_ENV: "not-a-port"},
        ):
            self.assertEqual(
                runtime_http_origin("127.0.0.1", 9123),
                "http://127.0.0.1:9123",
            )

    def test_waiting_for_owner_does_not_lock_buffered_stdin(self) -> None:
        read_fd, write_fd = os.pipe()
        raw = os.fdopen(read_fd, "rb", buffering=0)
        buffered = io.BufferedReader(raw)
        stdin = io.TextIOWrapper(buffered, encoding="utf-8")
        server = type("Server", (), {"should_exit": False})()
        fileno_called = Event()
        probe_done = Event()

        class ObservedStdin:
            buffer = stdin.buffer

            def fileno(self) -> int:
                fileno_called.set()
                return stdin.fileno()

        try:
            with (
                patch.object(desktop_sidecar.sys, "stdin", ObservedStdin()),
                patch.object(desktop_sidecar, "_emit"),
            ):
                fd = desktop_sidecar._owner_stdin_fd()
                reader = Thread(
                    target=desktop_sidecar._stdin_shutdown,
                    args=(server, fd),
                    daemon=True,
                )
                reader.start()
                self.assertTrue(fileno_called.wait(1))

                def probe_buffer() -> None:
                    stdin.buffer.read(0)
                    probe_done.set()

                probe = Thread(target=probe_buffer, daemon=True)
                probe.start()
                self.assertTrue(
                    probe_done.wait(1),
                    "owner-pipe wait must not monopolise BufferedReader's lock",
                )
                os.write(write_fd, b"\n")
                reader.join(1)
                probe.join(1)
        finally:
            os.close(write_fd)
            stdin.close()

        self.assertFalse(reader.is_alive())
        self.assertTrue(server.should_exit)

    def test_owner_pipe_eof_requests_shutdown(self) -> None:
        read_fd, write_fd = os.pipe()
        reader_fd = os.dup(read_fd)
        server = type("Server", (), {"should_exit": False})()
        arm_hard_exit = Mock()
        reader = Thread(
            target=desktop_sidecar._stdin_shutdown,
            args=(server, reader_fd, arm_hard_exit),
            daemon=True,
        )
        try:
            with patch.object(desktop_sidecar, "_emit") as emit:
                reader.start()
                os.close(write_fd)
                write_fd = -1
                reader.join(1)
            self.assertFalse(reader.is_alive())
            self.assertTrue(server.should_exit)
            arm_hard_exit.assert_called_once_with()
            emit.assert_called_once_with("shutdown_requested", reason="owner_eof")
        finally:
            if write_fd >= 0:
                os.close(write_fd)
            os.close(read_fd)

    def test_owner_pipe_read_error_arms_hard_exit(self) -> None:
        read_fd, write_fd = os.pipe()
        server = type("Server", (), {"should_exit": False})()
        arm_hard_exit = Mock()
        os.close(read_fd)

        try:
            with patch.object(desktop_sidecar, "_emit") as emit:
                desktop_sidecar._stdin_shutdown(server, read_fd, arm_hard_exit)
        finally:
            os.close(write_fd)

        self.assertTrue(server.should_exit)
        arm_hard_exit.assert_called_once_with()
        emit.assert_called_once()
        self.assertEqual(emit.call_args.args, ("shutdown_requested",))
        self.assertEqual(emit.call_args.kwargs["reason"], "owner_stdin_error")
        self.assertTrue(emit.call_args.kwargs["detail"])

    def test_owner_shutdown_byte_does_not_arm_hard_exit(self) -> None:
        read_fd, write_fd = os.pipe()
        reader_fd = os.dup(read_fd)
        server = type("Server", (), {"should_exit": False})()
        arm_hard_exit = Mock()

        try:
            os.write(write_fd, b"x")
            with patch.object(desktop_sidecar, "_emit") as emit:
                desktop_sidecar._stdin_shutdown(server, reader_fd, arm_hard_exit)
        finally:
            os.close(write_fd)
            os.close(read_fd)

        self.assertTrue(server.should_exit)
        arm_hard_exit.assert_not_called()
        emit.assert_called_once_with("shutdown_requested", reason="owner_stdin")

    def test_owner_pipe_wait_does_not_deadlock_native_module_import(self) -> None:
        # Regression: blocking UCRT os.read(dup(0), 1) on Windows deadlocks
        # `import numpy` (OpenBLAS/CRT init) in another thread during startup.
        script = (
            "import os, sys, threading, time\n"
            "from server import desktop_sidecar\n"
            "fd = desktop_sidecar._owner_stdin_fd()\n"
            "server = type('S', (), {'should_exit': False})()\n"
            "t = threading.Thread(target=desktop_sidecar._stdin_shutdown, args=(server, fd), daemon=True)\n"
            "t.start()\n"
            "time.sleep(0.05)\n"
            "import numpy\n"
            "print('OK', numpy.__name__, flush=True)\n"
        )
        try:
            import numpy  # noqa: F401
        except ImportError:
            self.skipTest("numpy not installed in test interpreter")

        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            proc.stdin.flush()
            deadline = time.monotonic() + 10
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            if proc.poll() is None:
                proc.kill()
                self.fail("owner stdin wait deadlocked native module import")
            out, err = proc.communicate(timeout=2)
            self.assertEqual(proc.returncode, 0, err)
            self.assertIn("OK numpy", out)
        finally:
            if proc.stdin is not None:
                proc.stdin.close()

    @unittest.skipUnless(os.name == "nt", "Windows pipe error codes and PeekNamedPipe backoff")
    def test_owner_pipe_disconnected_error_codes_and_adaptive_backoff(self) -> None:
        import ctypes

        sleeps: list[float] = []
        clock = [100.0]

        def fake_monotonic() -> float:
            return clock[0]

        def fake_sleep(dt: float) -> None:
            sleeps.append(dt)
            clock[0] += 2.0

        calls = [0]

        class _FakeFunc:
            def __init__(self, fn):
                self._fn = fn
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self._fn(*args)

        def fake_peek(_handle, _buf, _size, _read, avail_ptr, _left):
            calls[0] += 1
            if calls[0] <= 3:
                return 1
            # Simulate ERROR_PIPE_NOT_CONNECTED (233) on pipe teardown race.
            ctypes.set_last_error(233)
            return 0

        fake_kernel32 = type(
            "FakeKernel32",
            (),
            {
                "GetFileType": _FakeFunc(lambda _h: 0x0003),
                "PeekNamedPipe": _FakeFunc(fake_peek),
            },
        )()

        read_fd, write_fd = os.pipe()
        try:
            with (
                patch("ctypes.WinDLL", return_value=fake_kernel32),
                patch("time.monotonic", side_effect=fake_monotonic),
                patch("time.sleep", side_effect=fake_sleep),
            ):
                data = desktop_sidecar._read_owner_byte(read_fd)
            self.assertEqual(data, b"")
            self.assertIsNotNone(fake_kernel32.GetFileType.argtypes)
            self.assertIsNotNone(fake_kernel32.PeekNamedPipe.argtypes)
            self.assertEqual(
                sleeps,
                [
                    desktop_sidecar.OWNER_PIPE_FAST_POLL_SECONDS,
                    desktop_sidecar.OWNER_PIPE_FAST_POLL_SECONDS,
                    desktop_sidecar.OWNER_PIPE_IDLE_POLL_SECONDS,
                ],
            )
        finally:
            os.close(write_fd)
            os.close(read_fd)

    def test_owner_exit_watchdog_enforces_deadline(self) -> None:
        hard_exit_called = Event()

        watchdog = desktop_sidecar._start_owner_exit_watchdog(
            timeout_seconds=0.01,
            hard_exit=hard_exit_called.set,
        )

        self.assertTrue(hard_exit_called.wait(1))
        watchdog.join(1)
        self.assertFalse(watchdog.is_alive())

    @unittest.skipUnless(os.name == "nt", "Windows hard-exit fallback only")
    def test_windows_watchdog_falls_back_to_process_exit(self) -> None:
        with patch.object(desktop_sidecar.os, "_exit") as hard_exit:
            desktop_sidecar._hard_exit_owned_process_group()

        hard_exit.assert_called_once_with(desktop_sidecar.OWNER_HARD_EXIT_CODE)

    @unittest.skipUnless(os.name == "posix", "POSIX process-group behavior only")
    def test_posix_watchdog_kills_only_an_isolated_process_group(self) -> None:
        with (
            patch.object(desktop_sidecar.os, "getpid", return_value=1234),
            patch.object(desktop_sidecar.os, "getpgrp", return_value=1234),
            patch.object(desktop_sidecar.os, "killpg") as kill_group,
            patch.object(desktop_sidecar.os, "_exit") as hard_exit,
        ):
            desktop_sidecar._hard_exit_owned_process_group()

        kill_group.assert_called_once_with(1234, desktop_sidecar.signal.SIGKILL)
        hard_exit.assert_not_called()

    def test_owned_mode_rejects_missing_stdin_before_startup(self) -> None:
        stderr = io.StringIO()
        with (
            patch.object(desktop_sidecar.sys, "stdin", None),
            patch.object(desktop_sidecar.sys, "stderr", stderr),
        ):
            code = desktop_sidecar.main(["--owned-stdin"])

        self.assertEqual(code, 2)
        self.assertIn("owned stdin unavailable", stderr.getvalue())

    def test_owned_mode_rejects_invalid_stdin_fd_before_startup(self) -> None:
        stderr = io.StringIO()

        class InvalidStdin:
            def fileno(self) -> int:
                return -1

        with (
            patch.object(desktop_sidecar.sys, "stdin", InvalidStdin()),
            patch.object(desktop_sidecar.sys, "stderr", stderr),
        ):
            code = desktop_sidecar.main(["--owned-stdin"])

        self.assertEqual(code, 2)
        self.assertIn("valid file descriptor", stderr.getvalue())


class DesktopSidecarTests(unittest.TestCase):
    def _spawn(
        self,
        *,
        owned_stdin: bool = True,
        strip_pythonpath: bool = False,
        instance_token: str = "test-token",
    ) -> None:
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        ga = base / "invalid-ga"
        ga.mkdir()
        env = os.environ.copy()
        env.update({"GA_ROOT": str(ga), "GA_ADMIN_DATA": str(base / "admin-data"), "PYTHONUNBUFFERED": "1"})
        if strip_pythonpath:
            env.pop("PYTHONPATH", None)
            probe = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import importlib.util; print(importlib.util.find_spec('frontends') is None)",
                ],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(
                probe.stdout.strip(),
                "True",
                "regression needs GA sources to be unreachable; fix the test environment",
            )
        command = [
            sys.executable,
            "-m",
            "server.desktop_sidecar",
            "--port",
            "0",
            "--instance-token",
            instance_token,
        ]
        if owned_stdin:
            command.append("--owned-stdin")
        self.proc = subprocess.Popen(
            command,
            cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
            start_new_session=os.name == "posix",
        )
        line = self.proc.stdout.readline()
        if not line:
            _, stderr = self.proc.communicate(timeout=10)
            self.fail(
                "sidecar exited before emitting its lifecycle event "
                f"(code={self.proc.returncode}, executable={sys.executable!r}, stderr={stderr!r})"
            )
        self.event = json.loads(line)

    def _wait_ready(self) -> dict[str, object]:
        deadline = time.monotonic() + 20
        while True:
            try:
                with urlopen(
                    f"http://127.0.0.1:{self.event['port']}/api/desktop/ready",
                    timeout=1,
                ) as response:
                    return json.load(response)
            except Exception:
                if self.proc.poll() is not None:
                    self.fail(f"sidecar exited before readiness: {self.proc.returncode}")
                if time.monotonic() >= deadline:
                    self.fail("sidecar did not become ready")
                time.sleep(0.1)

    def tearDown(self) -> None:
        proc = getattr(self, "proc", None)
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=10)
        temp = getattr(self, "temp", None)
        if temp is not None:
            temp.cleanup()

    def test_ready_identity_and_graceful_stdin_shutdown(self) -> None:
        self._spawn()
        self.assertEqual(self.event["event"], "starting")
        self.assertNotIn("instance_token", self.event)
        self.assertEqual(self.event["instance_proof"], hashlib.sha256("test-token".encode()).hexdigest())
        self.assertGreater(self.event["port"], 0)
        ready = self._wait_ready()
        self.assertNotIn("instance_token", ready)
        self.assertEqual(ready["instance_proof"], hashlib.sha256("test-token".encode()).hexdigest())
        self.proc.stdin.write("\n")
        self.proc.stdin.flush()
        self.assertEqual(self.proc.wait(timeout=10), 0)
        remaining = [json.loads(line) for line in self.proc.stdout if line.startswith("{")]
        self.assertTrue(any(item.get("reason") == "owner_stdin" for item in remaining))
        self.assertTrue(any(item.get("event") == "stopped" and item.get("graceful") for item in remaining))

    def test_owner_pipe_eof_stops_sidecar_without_leaving_a_process(self) -> None:
        self._spawn()
        ready = self._wait_ready()
        self.assertNotIn("instance_token", ready)
        self.assertEqual(ready["instance_proof"], hashlib.sha256("test-token".encode()).hexdigest())

        self.proc.stdin.close()
        self.proc.stdin = None
        self.assertEqual(self.proc.wait(timeout=10), 0)
        remaining = [json.loads(line) for line in self.proc.stdout if line.startswith("{")]
        self.assertTrue(any(item.get("reason") == "owner_eof" for item in remaining))
        self.assertIsNotNone(self.proc.poll())

    def test_manual_mode_does_not_depend_on_stdin(self) -> None:
        self._spawn(owned_stdin=False)
        self._wait_ready()

        self.proc.stdin.close()
        self.proc.stdin = None
        time.sleep(0.5)
        self.assertIsNone(self.proc.poll())
        self.proc.terminate()
        self.proc.wait(timeout=10)

    def test_invalid_non_loopback_bind_is_rejected(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "server.desktop_sidecar", "--host", "0.0.0.0"],
            cwd=ROOT, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("loopback", result.stderr)

    def test_admin_data_mutex_blocks_concurrent_sidecar_and_cli_launcher(self) -> None:
        from server import run as server_run
        from server.instance_lock import acquire_admin_data_lock, release_admin_data_lock

        with tempfile.TemporaryDirectory() as td:
            admin_dir = Path(td) / "shared-admin"
            held = acquire_admin_data_lock(admin_dir)
            try:
                # 1. CLI launcher (server.run) refuses to share the locked ADMIN_DATA.
                with self.assertRaises(SystemExit) as exited:
                    server_run._ensure_single_instance(admin_dir)
                self.assertEqual(exited.exception.code, 1)

                # 2. Desktop sidecar refuses to share the locked ADMIN_DATA and emits structured failure.
                res = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "server.desktop_sidecar",
                        "--port",
                        "0",
                        "--admin-data",
                        str(admin_dir),
                    ],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(res.returncode, 4)
                events = [json.loads(line) for line in res.stdout.splitlines() if line.startswith("{")]
                self.assertTrue(
                    any(e.get("event") == "failed" and e.get("reason") == "admin_data_locked" and e.get("holder_pid") == os.getpid() for e in events),
                    f"expected admin_data_locked event with holder_pid, got {events!r}",
                )
            finally:
                release_admin_data_lock(held)

            # Once released, acquiring again succeeds immediately.
            reacquired = acquire_admin_data_lock(admin_dir)
            release_admin_data_lock(reacquired)

    def test_setup_mode_boot_without_ga_sources_on_pythonpath(self) -> None:
        """W3.4 regression: setup-mode boot must not need the optional GA checkout.

        The packaged sidecar starts with no GA sources importable at all — the
        user picks a GA root afterwards.  Importing the app must tolerate that,
        and the sidecar must reach readiness and shut down gracefully.
        """
        self._spawn(strip_pythonpath=True, instance_token="setup-boot-token")
        self.assertEqual(self.event["event"], "starting")
        ready = self._wait_ready()
        self.assertNotIn("instance_token", ready)
        self.assertEqual(ready["instance_proof"], hashlib.sha256("setup-boot-token".encode()).hexdigest())
        self.proc.stdin.write("\n")
        self.proc.stdin.flush()
        self.assertEqual(self.proc.wait(timeout=10), 0)

    def _spawn_packaged_sidecar(self) -> dict[str, object]:
        if not _current_packaged_sidecar_is_staged():
            self.skipTest("packaged Windows sidecar is absent or predates the owned-stdin source")
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        ga = base / "invalid-ga"
        ga.mkdir()
        env = os.environ.copy()
        env.update({"GA_ROOT": str(ga), "GA_ADMIN_DATA": str(base / "admin-data")})
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = int(probe.getsockname()[1])
        self.proc = subprocess.Popen(
            [
                str(PACKAGED_SIDECAR),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--instance-token",
                "packaged-test-token",
                "--owned-stdin",
            ],
            cwd=PACKAGED_SIDECAR.parent,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 45
        while True:
            if self.proc.poll() is not None:
                self.fail(f"packaged sidecar exited before readiness: {self.proc.returncode}")
            try:
                with urlopen(f"http://127.0.0.1:{port}/api/desktop/ready", timeout=1) as response:
                    ready = json.load(response)
                break
            except Exception:
                if time.monotonic() >= deadline:
                    self.fail("packaged sidecar did not become ready")
                time.sleep(0.1)
        return ready

    def test_packaged_sidecar_preserves_owner_stdin_shutdown(self) -> None:
        ready = self._spawn_packaged_sidecar()
        self.assertNotIn("instance_token", ready)
        self.assertEqual(ready["instance_proof"], hashlib.sha256("packaged-test-token".encode()).hexdigest())
        self.proc.stdin.write(b"\n")
        self.proc.stdin.flush()
        self.assertEqual(self.proc.wait(timeout=15), 0)

    def test_packaged_sidecar_exits_when_owner_pipe_closes(self) -> None:
        ready = self._spawn_packaged_sidecar()
        self.assertNotIn("instance_token", ready)
        self.assertEqual(ready["instance_proof"], hashlib.sha256("packaged-test-token".encode()).hexdigest())
        self.proc.stdin.close()
        self.proc.stdin = None
        self.assertEqual(self.proc.wait(timeout=15), 0)

    def test_desktop_update_mutating_routes_require_instance_token_when_bound(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from server.routes import updates

        app = FastAPI()
        app.include_router(updates.router)
        app.state.desktop_instance_token = "desktop-secret-token"
        client = TestClient(app)

        # Read-only status remains readable while mutating calls require X-GA-Hub-Instance.
        assert client.get("/api/updates").status_code == 200
        rejected = client.post("/api/updates/cancel", json={"id": "a" * 32})
        assert rejected.status_code == 403
        wrong = client.post(
            "/api/updates/cancel",
            json={"id": "a" * 32},
            headers={"X-GA-Hub-Instance": "wrong-token"},
        )
        assert wrong.status_code == 403
        allowed = client.post(
            "/api/updates/cancel",
            json={"id": "a" * 32},
            headers={"X-GA-Hub-Instance": "desktop-secret-token"},
        )
        assert allowed.status_code != 403


if __name__ == "__main__":
    unittest.main()
