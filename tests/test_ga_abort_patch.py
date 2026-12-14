"""Regression tests for server.services.ga_abort_patch."""
from __future__ import annotations

import datetime
import socket
import ssl
import threading
import time
from pathlib import Path

import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from server.services import ga_abort_patch


def _write_self_signed_cert(tmp_path: Path) -> tuple[Path, Path]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


def _server_ssl_context(tmp_path: Path) -> ssl.SSLContext:
    cert_path, key_path = _write_self_signed_cert(tmp_path)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert_path), str(key_path))
    return ctx


def test_close_inflight_socket_aborts_slow_https_body_upload_and_leaves_unregistered_alone(
    tmp_path: Path,
) -> None:
    ga_abort_patch.install_abort_transport_patch()
    ctx = _server_ssl_context(tmp_path)

    stalled_srv = socket.socket()
    stalled_srv.bind(("127.0.0.1", 0))
    stalled_port = stalled_srv.getsockname()[1]
    stalled_srv.listen(1)
    accepted_gate = threading.Event()
    stop_srv = threading.Event()

    def serve_stalled_upload() -> None:
        raw = None
        conn = None
        try:
            raw, _ = stalled_srv.accept()
            conn = ctx.wrap_socket(raw, server_side=True)
            accepted_gate.set()
            stop_srv.wait(timeout=10.0)
        except Exception:
            pass
        finally:
            for item in (conn, raw):
                if item is not None:
                    try:
                        item.close()
                    except Exception:
                        pass

    normal_srv = socket.socket()
    normal_srv.bind(("127.0.0.1", 0))
    normal_port = normal_srv.getsockname()[1]
    normal_srv.listen(1)

    def serve_normal() -> None:
        raw = None
        try:
            raw, _ = normal_srv.accept()
            raw.settimeout(2.0)
            while b"\r\n\r\n" not in raw.recv(4096):
                pass
            raw.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        except Exception:
            pass
        finally:
            if raw is not None:
                try:
                    raw.close()
                except Exception:
                    pass

    stalled_thread = threading.Thread(target=serve_stalled_upload, daemon=True)
    normal_thread = threading.Thread(target=serve_normal, daemon=True)
    stalled_thread.start()
    normal_thread.start()

    tid_ready = threading.Event()
    tid_box: list[int] = []
    aborted_flag = threading.Event()
    worker_errors: list[Exception] = []
    worker_done = threading.Event()
    payload = "X" * (4 * 1024 * 1024)

    def registered_worker() -> None:
        tid = threading.get_ident()
        tid_box.append(tid)
        ga_abort_patch.register_thread(tid, aborted_flag.is_set)
        tid_ready.set()
        try:
            requests.post(
                f"https://127.0.0.1:{stalled_port}/upload",
                data=payload,
                timeout=(5, 10),
                verify=False,
            )
        except Exception as exc:
            worker_errors.append(exc)
        finally:
            ga_abort_patch.unregister_thread(tid)
            worker_done.set()

    normal_resps: list[tuple[int, str]] = []
    unregistered_tid: list[int] = []

    def unregistered_worker() -> None:
        unregistered_tid.append(threading.get_ident())
        resp = requests.post(
            f"http://127.0.0.1:{normal_port}/ok",
            data="ping",
            timeout=(3, 5),
        )
        normal_resps.append((resp.status_code, resp.text))
        resp.close()

    try:
        worker = threading.Thread(target=registered_worker, daemon=True)
        other = threading.Thread(target=unregistered_worker, daemon=True)
        t0 = time.monotonic()
        worker.start()
        other.start()

        other.join(timeout=3.0)
        assert normal_resps == [(200, "ok")]
        assert not ga_abort_patch.close_inflight_socket(unregistered_tid[0])

        assert tid_ready.wait(timeout=2.0)
        assert accepted_gate.wait(timeout=3.0)
        # Let the worker enter blocking TLS send on the 4 MiB body.
        time.sleep(0.15)
        aborted_flag.set()
        assert ga_abort_patch.close_inflight_socket(tid_box[0]) is True

        assert worker_done.wait(timeout=1.5), "slow upload should abort in < 1.5s"
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5
        assert worker_errors
    finally:
        stop_srv.set()
        for srv in (stalled_srv, normal_srv):
            try:
                srv.close()
            except Exception:
                pass
        if tid_box:
            ga_abort_patch.unregister_thread(tid_box[0])
        stalled_thread.join(timeout=2.0)
        normal_thread.join(timeout=2.0)


def test_post_tls_handshake_abort_skips_body_and_read_timeout(tmp_path: Path) -> None:
    ga_abort_patch.install_abort_transport_patch()
    ctx = _server_ssl_context(tmp_path)

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(1)
    stop_srv = threading.Event()
    saw_http_bytes = threading.Event()

    def serve_slow_tls() -> None:
        raw = None
        conn = None
        try:
            raw, _ = srv.accept()
            time.sleep(0.6)
            conn = ctx.wrap_socket(raw, server_side=True)
            conn.settimeout(0.5)
            try:
                if conn.recv(4096):
                    saw_http_bytes.set()
            except Exception:
                pass
            stop_srv.wait(timeout=10.0)
        except Exception:
            pass
        finally:
            for item in (conn, raw):
                if item is not None:
                    try:
                        item.close()
                    except Exception:
                        pass

    server_thread = threading.Thread(target=serve_slow_tls, daemon=True)
    server_thread.start()

    aborted_flag = threading.Event()
    tid_box: list[int] = []
    worker_errors: list[Exception] = []
    worker_done = threading.Event()

    def worker_fn() -> None:
        tid = threading.get_ident()
        tid_box.append(tid)
        ga_abort_patch.register_thread(tid, aborted_flag.is_set)
        try:
            requests.post(
                f"https://127.0.0.1:{port}/slow-tls",
                json={"hello": "world"},
                timeout=(5, 10),
                verify=False,
            )
        except Exception as exc:
            worker_errors.append(exc)
        finally:
            ga_abort_patch.unregister_thread(tid)
            worker_done.set()

    try:
        t0 = time.monotonic()
        worker = threading.Thread(target=worker_fn, daemon=True)
        worker.start()
        time.sleep(0.15)
        aborted_flag.set()

        assert worker_done.wait(timeout=2.0), "should exit immediately once TLS handshake completes"
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0
        assert worker_errors and isinstance(worker_errors[0], requests.ConnectionError)
        assert not saw_http_bytes.is_set()
    finally:
        stop_srv.set()
        try:
            srv.close()
        except Exception:
            pass
        if tid_box:
            ga_abort_patch.unregister_thread(tid_box[0])
        server_thread.join(timeout=2.0)


def test_close_inflight_socket_aborts_slow_http_proxy_connect_tunnel() -> None:
    ga_abort_patch.install_abort_transport_patch()

    proxy_srv = socket.socket()
    proxy_srv.bind(("127.0.0.1", 0))
    px_port = proxy_srv.getsockname()[1]
    proxy_srv.listen(1)
    saw_connect = threading.Event()
    stop_proxy = threading.Event()

    def serve_stalled_proxy() -> None:
        cli = None
        try:
            cli, _ = proxy_srv.accept()
            cli.settimeout(2.0)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = cli.recv(4096)
                if not chunk:
                    break
                buf += chunk
            saw_connect.set()
            stop_proxy.wait(timeout=10.0)
        except Exception:
            pass
        finally:
            if cli is not None:
                try:
                    cli.close()
                except Exception:
                    pass

    px_thread = threading.Thread(target=serve_stalled_proxy, daemon=True)
    px_thread.start()

    aborted_flag = threading.Event()
    tid_box: list[int] = []
    worker_errors: list[Exception] = []
    worker_done = threading.Event()

    def worker_fn() -> None:
        tid = threading.get_ident()
        tid_box.append(tid)
        ga_abort_patch.register_thread(tid, aborted_flag.is_set)
        try:
            requests.post(
                "https://127.0.0.1:65530/tunnel",
                json={"ping": 1},
                proxies={"https": f"http://127.0.0.1:{px_port}"},
                timeout=(10, 10),
                verify=False,
            )
        except Exception as exc:
            worker_errors.append(exc)
        finally:
            ga_abort_patch.unregister_thread(tid)
            worker_done.set()

    try:
        t0 = time.monotonic()
        worker = threading.Thread(target=worker_fn, daemon=True)
        worker.start()
        assert saw_connect.wait(timeout=2.0)
        aborted_flag.set()
        assert ga_abort_patch.close_inflight_socket(tid_box[0]) is True

        assert worker_done.wait(timeout=1.5), "stalled CONNECT tunnel should break in < 1.5s"
        assert time.monotonic() - t0 < 1.5
        assert worker_errors and isinstance(worker_errors[0], requests.ConnectionError)
    finally:
        stop_proxy.set()
        try:
            proxy_srv.close()
        except Exception:
            pass
        if tid_box:
            ga_abort_patch.unregister_thread(tid_box[0])
        px_thread.join(timeout=2.0)


def test_pre_aborted_thread_fails_immediately_without_connecting() -> None:
    ga_abort_patch.install_abort_transport_patch()

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(1)
    srv.settimeout(0.3)
    accepted = threading.Event()

    def try_accept() -> None:
        try:
            conn, _ = srv.accept()
            accepted.set()
            conn.close()
        except Exception:
            pass

    acceptor = threading.Thread(target=try_accept, daemon=True)
    acceptor.start()

    tid = threading.get_ident()
    ga_abort_patch.register_thread(tid, lambda: True)
    try:
        t0 = time.monotonic()
        try:
            requests.get(f"http://127.0.0.1:{port}/never", timeout=(5, 5))
            raise AssertionError("expected requests.ConnectionError")
        except requests.ConnectionError:
            pass
        assert time.monotonic() - t0 < 0.5
        acceptor.join(timeout=1.0)
        assert not accepted.is_set()
    finally:
        ga_abort_patch.unregister_thread(tid)
        try:
            srv.close()
        except Exception:
            pass
