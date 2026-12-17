"""Tauri-owned FastAPI sidecar with a machine-readable lifecycle protocol.

This is deliberately separate from ``server.run``: ``server.run`` keeps the
browser-mode launcher and fixed-port behaviour, while Tauri owns exactly the
process it starts.
"""
from __future__ import annotations

import os

# Cap BLAS/OpenMP worker thread pools before any third-party library imports
# (prevents OpenBLAS/OMP from spawning 16-32 threads inside the sidecar).
for _blas_var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_blas_var, "1")

import hashlib

import argparse
import asyncio
import json
import secrets
import signal
import socket
import sys
import threading
from collections.abc import Callable
from pathlib import Path


OWNER_EXIT_WATCHDOG_SECONDS = 12.0
OWNER_HARD_EXIT_CODE = 5


def _emit(event: str, **fields: object) -> None:
    print(json.dumps({"event": event, **fields}, separators=(",", ":")), flush=True)


def _diagnostic(message: str) -> None:
    """Best-effort startup diagnostic even when a windowed build has no stream."""
    stderr = getattr(sys, "stderr", None)
    if stderr is not None:
        try:
            print(message, file=stderr, flush=True)
            return
        except (AttributeError, OSError, TypeError, ValueError):
            pass
    try:
        os.write(2, f"{message}\n".encode("utf-8", errors="replace"))
    except OSError:
        pass


def _loopback(value: str) -> str:
    if value not in {"127.0.0.1", "::1"}:
        raise argparse.ArgumentTypeError("desktop sidecar only accepts a loopback host")
    return value


def _available_port(host: str) -> int:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        return int(probe.getsockname()[1])


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="GA-Hub Tauri backend sidecar")
    parser.add_argument("--host", type=_loopback, default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--instance-token", default="")
    parser.add_argument(
        "--owned-stdin",
        action="store_true",
        help="treat stdin as the owning shell's lifecycle pipe",
    )
    parser.add_argument("--admin-data", type=Path)
    parser.add_argument("--ga-root", type=Path)
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="import runtime-critical modules and exit (build-time smoke check)",
    )
    return parser.parse_args(argv)


def _owner_stdin_fd() -> int:
    """Return a validated owner-pipe descriptor or fail before startup."""
    stdin = getattr(sys, "stdin", None)
    if stdin is None:
        raise RuntimeError("stdin is unavailable")
    try:
        fd = os.dup(stdin.fileno())
    except (AttributeError, OSError, TypeError, ValueError) as exc:
        raise RuntimeError(f"stdin has no valid file descriptor: {exc}") from exc
    return fd


def _hard_exit_owned_process_group() -> None:
    """Hard-stop only the process group reserved for this owned sidecar."""
    if os.name == "posix":
        pid = os.getpid()
        try:
            group = os.getpgrp()
            if group == pid:
                os.killpg(group, signal.SIGKILL)
                return
        except OSError:
            pass
    # Windows normally reaches this only if the shell's kill-on-close Job did
    # not fire. On POSIX this is also the safe fallback when the process is not
    # an isolated group leader: never kill a group shared with the caller.
    os._exit(OWNER_HARD_EXIT_CODE)


def _start_owner_exit_watchdog(
    timeout_seconds: float = OWNER_EXIT_WATCHDOG_SECONDS,
    hard_exit: Callable[[], None] | None = None,
) -> threading.Thread:
    """Arm a daemon deadline that survives a stuck application shutdown."""
    exit_now = hard_exit or _hard_exit_owned_process_group

    def enforce_deadline() -> None:
        threading.Event().wait(max(0.0, timeout_seconds))
        exit_now()

    watchdog = threading.Thread(
        target=enforce_deadline,
        daemon=True,
        name="desktop-owner-exit-watchdog",
    )
    watchdog.start()
    return watchdog


OWNER_PIPE_FAST_POLL_SECONDS = 0.05
OWNER_PIPE_IDLE_POLL_SECONDS = 0.20
OWNER_PIPE_FAST_WINDOW_SECONDS = 3.0


def _read_owner_byte(fd: int) -> bytes:
    """Read 1 byte from the owner pipe without blocking inside synchronous I/O.

    On Windows, a blocking ``ReadFile`` / ``os.read`` on a synchronous pipe
    handle (like Tauri's ``Stdio::piped()``) holds the kernel pipe file lock.
    Loading native extensions such as ``numpy`` / OpenBLAS / ``libgfortran``
    queries standard handles (e.g. ``GetFileType`` / ``fstat`` on stdin) during
    ``DllMain``, which deadlocks forever against a pending ``ReadFile``.
    Polling ``PeekNamedPipe`` leaves the pipe handle unlocked between polls so
    startup and native imports never block.
    """
    if os.name != "nt":
        return os.read(fd, 1)

    import ctypes
    from ctypes import wintypes
    import msvcrt
    import time

    FILE_TYPE_PIPE = 0x0003
    PIPE_EOF_ERRORS = frozenset({
        38,   # ERROR_HANDLE_EOF
        109,  # ERROR_BROKEN_PIPE
        232,  # ERROR_NO_DATA
        233,  # ERROR_PIPE_NOT_CONNECTED
    })

    raw_handle = msvcrt.get_osfhandle(fd)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_file_type = kernel32.GetFileType
    get_file_type.argtypes = [wintypes.HANDLE]
    get_file_type.restype = wintypes.DWORD

    peek_named_pipe = kernel32.PeekNamedPipe
    peek_named_pipe.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    peek_named_pipe.restype = wintypes.BOOL

    pipe_handle = wintypes.HANDLE(raw_handle)
    if get_file_type(pipe_handle) != FILE_TYPE_PIPE:
        return os.read(fd, 1)

    avail = wintypes.DWORD(0)
    fast_until = time.monotonic() + OWNER_PIPE_FAST_WINDOW_SECONDS
    while True:
        ok = peek_named_pipe(
            pipe_handle,
            None,
            0,
            None,
            ctypes.byref(avail),
            None,
        )
        if not ok:
            err = ctypes.get_last_error()
            if err in PIPE_EOF_ERRORS:
                return b""
            raise ctypes.WinError(err)
        if avail.value > 0:
            return os.read(fd, 1)
        delay = (
            OWNER_PIPE_FAST_POLL_SECONDS
            if time.monotonic() < fast_until
            else OWNER_PIPE_IDLE_POLL_SECONDS
        )
        time.sleep(delay)


def _stdin_shutdown(
    server: object,
    fd: int,
    arm_hard_exit: Callable[[], object] | None = None,
) -> None:
    """Stop when the owner writes a request or closes its lifecycle pipe.

    This reader is started only for explicit ``--owned-stdin`` launches. Any
    byte is a normal shutdown request; EOF means the owning shell disappeared.
    Manual/debug launches never start this reader and therefore remain
    independent of whatever stdin their terminal or launcher provides.
    """
    # Keep this private control channel below Python's buffered stdin layer.
    # The owner deliberately holds the pipe open for the whole desktop
    # lifetime, so a blocking BufferedReader call would monopolise its lock
    # while libraries and child-process probes inspect standard I/O.
    try:
        data = _read_owner_byte(fd)
    except OSError as exc:
        setattr(server, "should_exit", True)
        if arm_hard_exit is not None:
            arm_hard_exit()
        _emit("shutdown_requested", reason="owner_stdin_error", detail=str(exc))
        return
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    setattr(server, "should_exit", True)
    if data:
        _emit("shutdown_requested", reason="owner_stdin")
        return
    if arm_hard_exit is not None:
        arm_hard_exit()
    _emit("shutdown_requested", reason="owner_eof")


def selftest_modules() -> tuple[str, ...]:
    """冻结包里最容易在启动期炸的运行时依赖。

    PyInstaller 解析 pyd 的依赖 DLL 时只打印 WARNING（``Library not found``），
    构建仍然成功，产物直到进程启动才暴露 ImportError。构建链用它做运行期自检。
    """
    from desktop.runtime_dependencies import COMMON_IMPORTS, WINDOWS_IMPORTS

    return (
        "sqlite3", "_sqlite3", "pyexpat", "xml.parsers.expat", "ctypes", "_ctypes",
        "lzma", "bz2", "ssl", "hashlib", "json", "asyncio",
        "uvicorn", "fastapi", "pydantic", "aiohttp", "websockets",
        "server.desktop_sidecar",
    ) + COMMON_IMPORTS + (WINDOWS_IMPORTS if sys.platform == "win32" else ())


def run_selftest() -> int:
    """导入运行期关键模块并退出；不绑定端口、不读写 owned stdin。"""
    import importlib

    failures: list[str] = []
    for name in selftest_modules():
        try:
            importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001 - 自检要把任何失败都报出来
            failures.append(f"{name}: {type(exc).__name__}: {exc}")
    try:
        from server.services.message_presentation import MessagePresentation

        async def check_presentation():
            presenter = MessagePresentation()
            try:
                page = await presenter.page({'items': []})
                if page.get('items') != []:
                    raise RuntimeError('Unexpected compact message result')
            finally:
                await presenter.close()

        asyncio.run(check_presentation())
    except Exception as exc:  # noqa: BLE001
        failures.append(f"message_presentation: {type(exc).__name__}: {exc}")
    if failures:
        _diagnostic("selftest failed: " + " | ".join(failures))
        return 1
    _emit("selftest", ok=True, modules=len(selftest_modules()), instance_token_env=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.selftest:
        return run_selftest()
    if not 0 <= args.port <= 65535:
        _diagnostic("port must be between 0 and 65535")
        return 2
    # Keep the token out of the environments of tools launched by the backend.
    launch_token = os.environ.pop("GA_HUB_DESKTOP_INSTANCE_TOKEN", None)
    owner_stdin_fd: int | None = None
    if args.owned_stdin:
        try:
            owner_stdin_fd = _owner_stdin_fd()
        except RuntimeError as exc:
            _diagnostic(f"owned stdin unavailable: {exc}")
            return 2
    if args.admin_data:
        os.environ["GA_ADMIN_DATA"] = str(args.admin_data.resolve())
    if args.ga_root:
        os.environ["GA_ROOT"] = str(args.ga_root.resolve())

    # Desktop builds run with their stderr routed to a null handle by the
    # Tauri shell, so INFO-level failures would otherwise be invisible.
    # Configure the same bounded backend.log that browser mode (server.run)
    # uses - the file /api/logs serves - before importing the app so
    # import-time WARNING+ records are captured too.
    import logging

    from server import _paths
    from server.process_utils import install_silent_subprocess_default

    install_silent_subprocess_default()
    from server.instance_lock import (
        AdminDataLockBusyError,
        acquire_admin_data_lock,
        release_admin_data_lock,
    )
    from server.logging_config import configure_application_logging

    try:
        admin_lock = acquire_admin_data_lock(_paths.ADMIN_DATA)
    except AdminDataLockBusyError as exc:
        _diagnostic(str(exc))
        _emit("failed", reason="admin_data_locked", detail=str(exc), holder_pid=exc.holder_pid)
        return 4

    try:
        log_path = configure_application_logging(_paths.ADMIN_DATA / "logs")
        logging.getLogger(__name__).info("backend log file: %s", log_path)

        # Resolve and publish the listener before importing the app. Services such
        # as Conductor run outside request scope and need this exact random port to
        # call back into the owning Hub instance.
        port = args.port or _available_port(args.host)
        from server.runtime_endpoint import configure_runtime_endpoint
        configure_runtime_endpoint(args.host, port)

        # Import only after isolation paths and the runtime endpoint are applied.
        import uvicorn
        from fastapi.routing import APIRoute
        from server.main import app

        token = launch_token or args.instance_token or secrets.token_urlsafe(24)
        if args.owned_stdin:
            app.state.desktop_instance_token = token

        proof = hashlib.sha256(token.encode("utf-8")).hexdigest()

        async def desktop_ready() -> dict[str, object]:
            return {"ok": True, "instance_proof": proof, "pid": os.getpid(), "port": port}

        # server.main ends with an SPA catch-all when webui/dist exists.  Insert the
        # shell identity route first so production builds cannot shadow it.
        app.router.routes.insert(
            0,
            APIRoute(
                "/api/desktop/ready",
                desktop_ready,
                methods=["GET"],
                include_in_schema=False,
            ),
        )
        config = uvicorn.Config(
            app, host=args.host, port=port, log_level="info", ws_ping_interval=20,
            ws_ping_timeout=20, access_log=False,
        )
        server = uvicorn.Server(config)
        stop_thread = (
            threading.Thread(
                target=_stdin_shutdown,
                args=(server, owner_stdin_fd, _start_owner_exit_watchdog),
                daemon=True,
                name="desktop-owner-stdin",
            )
            if owner_stdin_fd is not None
            else None
        )

        def request_stop(signum: int, _frame: object) -> None:
            server.should_exit = True
            _emit("shutdown_requested", reason=f"signal_{signum}")

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, request_stop)
            except (ValueError, OSError):
                pass

        _emit("starting", host=args.host, port=port, instance_proof=proof, pid=os.getpid())
        if stop_thread is not None:
            stop_thread.start()
        try:
            asyncio.run(server.serve())
        except OSError as exc:
            _emit("failed", reason="bind", detail=str(exc), port=port)
            return 4
        code = 0 if server.started else 4
        _emit("stopped", graceful=True, code=code, port=port)
        return code
    finally:
        release_admin_data_lock(admin_lock)


if __name__ == "__main__":
    raise SystemExit(main())
