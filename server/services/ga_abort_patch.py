"""Per-thread HTTP transport cancellation hooks for GenericAgent runs.

GA registers its in-flight socket only after ``urllib3.connection.HTTPConnection.request``
returns — missing slow DNS/TCP connects, HTTP proxy ``CONNECT`` tunnels, TLS
handshakes, and slow request body uploads. During those blind windows an upstream
or channel stall can leave a stopped GA run blocked for a full ``read_timeout``.

This module patches ``urllib3`` lazily (never at import time) when the first
session run thread starts, tracks sockets per registered GA run thread, and
rejects or wakes blocked transport calls as soon as abort is requested.
Unregistered threads hit a single dict membership check and pay zero overhead.
"""
from __future__ import annotations

import logging
import socket
import threading
from typing import Any, Callable

log = logging.getLogger(__name__)

_lock = threading.Lock()
_thread_predicates: dict[int, Callable[[], bool]] = {}
_inflight_sockets: dict[int, Any] = {}
_patched = False


def register_thread(tid: int, is_aborted: Callable[[], bool]) -> None:
    """Register a running GA worker thread and its abort predicate."""
    with _lock:
        _thread_predicates[tid] = is_aborted


def unregister_thread(tid: int) -> None:
    """Remove a finished GA worker thread and any tracked socket."""
    with _lock:
        _thread_predicates.pop(tid, None)
        _inflight_sockets.pop(tid, None)


def _close_socket(sock: Any) -> bool:
    """Force-close a blocking socket using Windows-safe wakeup semantics."""
    if sock is None:
        return False
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except Exception:
        pass
    try:
        sock._real_close()
    except AttributeError:
        try:
            sock.close()
        except Exception:
            pass
    except Exception:
        pass
    return True


def close_inflight_socket(tid: int) -> bool:
    """Close and forget any in-flight socket recorded for ``tid``."""
    with _lock:
        sock = _inflight_sockets.pop(tid, None)
    return _close_socket(sock)


def _record_socket(tid: int, sock: Any) -> None:
    if sock is None:
        return
    with _lock:
        if tid in _thread_predicates:
            _inflight_sockets[tid] = sock


def _is_thread_aborted(tid: int) -> bool:
    with _lock:
        predicate = _thread_predicates.get(tid)
    if predicate is None:
        return False
    try:
        return bool(predicate())
    except Exception:
        return False


def _raise_if_aborted(tid: int, sock: Any = None) -> None:
    if not _is_thread_aborted(tid):
        return
    with _lock:
        tracked = _inflight_sockets.pop(tid, None)
    target = sock if sock is not None else tracked
    _close_socket(target)
    if tracked is not None and tracked is not target:
        _close_socket(tracked)
    raise ConnectionAbortedError("GA request aborted by user")


def _wrap_new_conn(orig: Callable[..., Any]) -> Callable[..., Any]:
    def _wrapped_new_conn(self: Any, *args: Any, **kwargs: Any) -> Any:
        tid = threading.get_ident()
        with _lock:
            registered = tid in _thread_predicates
        if not registered:
            return orig(self, *args, **kwargs)
        _raise_if_aborted(tid)
        sock = orig(self, *args, **kwargs)
        _record_socket(tid, sock)
        _raise_if_aborted(tid, sock)
        return sock

    return _wrapped_new_conn


def _wrap_https_connect(orig: Callable[..., Any]) -> Callable[..., Any]:
    def _wrapped_https_connect(self: Any, *args: Any, **kwargs: Any) -> Any:
        tid = threading.get_ident()
        with _lock:
            registered = tid in _thread_predicates
        if not registered:
            return orig(self, *args, **kwargs)
        _raise_if_aborted(tid)
        result = orig(self, *args, **kwargs)
        sock = getattr(self, "sock", None)
        _record_socket(tid, sock)
        _raise_if_aborted(tid, sock)
        return result

    return _wrapped_https_connect


def _wrap_request(orig: Callable[..., Any]) -> Callable[..., Any]:
    def _wrapped_request(self: Any, *args: Any, **kwargs: Any) -> Any:
        tid = threading.get_ident()
        with _lock:
            registered = tid in _thread_predicates
        if not registered:
            return orig(self, *args, **kwargs)
        sock = getattr(self, "sock", None)
        _record_socket(tid, sock)
        _raise_if_aborted(tid, sock)
        result = orig(self, *args, **kwargs)
        after_sock = getattr(self, "sock", None)
        _record_socket(tid, after_sock)
        _raise_if_aborted(tid, after_sock)
        return result

    return _wrapped_request


def _wrap_getresponse(orig: Callable[..., Any]) -> Callable[..., Any]:
    def _wrapped_getresponse(self: Any, *args: Any, **kwargs: Any) -> Any:
        tid = threading.get_ident()
        with _lock:
            registered = tid in _thread_predicates
        if not registered:
            return orig(self, *args, **kwargs)
        sock = getattr(self, "sock", None)
        _record_socket(tid, sock)
        _raise_if_aborted(tid, sock)
        return orig(self, *args, **kwargs)

    return _wrapped_getresponse


def install_abort_transport_patch() -> None:
    """Install idempotent urllib3 transport hooks for registered GA run threads."""
    global _patched
    with _lock:
        if _patched:
            return
        import urllib3.connection as uc

        http_new_conn = uc.HTTPConnection._new_conn
        uc.HTTPConnection._new_conn = _wrap_new_conn(http_new_conn)  # type: ignore[method-assign]
        uc.HTTPSConnection.connect = _wrap_https_connect(uc.HTTPSConnection.connect)  # type: ignore[method-assign]
        uc.HTTPConnection.request = _wrap_request(uc.HTTPConnection.request)  # type: ignore[method-assign]
        uc.HTTPConnection.getresponse = _wrap_getresponse(uc.HTTPConnection.getresponse)  # type: ignore[method-assign]

        try:
            from urllib3.contrib import socks as usocks
        except Exception:
            usocks = None  # type: ignore[assignment]
        if usocks is not None:
            socks_cls = getattr(usocks, "SOCKSConnection", None)
            if socks_cls is not None:
                socks_new_conn = getattr(socks_cls, "_new_conn", None)
                if (
                    callable(socks_new_conn)
                    and socks_new_conn is not http_new_conn
                    and socks_new_conn is not uc.HTTPConnection._new_conn
                ):
                    socks_cls._new_conn = _wrap_new_conn(socks_new_conn)  # type: ignore[method-assign]

        _patched = True
        log.debug("installed GA abort transport hooks")
