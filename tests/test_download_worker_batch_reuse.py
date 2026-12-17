"""Tests for storage session reuse, full-batch /source_urls signing, and transport invariants."""
from __future__ import annotations

import hashlib
import http.server
import importlib.util
import json
import os
import shutil
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import requests


REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_worker_module():
    name = "_test_download_worker_batch_reuse"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, REPO_ROOT / "transfers/download/download_worker.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def _make_sources(count: int, *, payload_size: int = 4096):
    sources = []
    payloads = {}
    for i in range(1, count + 1):
        rel = f"composite/{i:04d}.png"
        key = f"job-1/output/{rel}"
        seed = f"frame-{i:04d}-bytes\n".encode("ascii")
        blob = (seed * ((payload_size // len(seed)) + 1))[:payload_size]
        sources.append({
            "key": key,
            "frame": f"{i:04d}",
            "size": len(blob),
            "last_modified": 1_700_000_000_123 + i * 1000,
        })
        payloads[key] = blob
    return sources, payloads


def _generate_loopback_cert(cert_dir: Path):
    cert_path = cert_dir / "loopback.crt"
    key_path = cert_dir / "loopback.key"
    cfg_path = cert_dir / "openssl.cnf"
    cfg_path.write_text(
        "[req]\n"
        "distinguished_name = dn\n"
        "x509_extensions = v3_ext\n"
        "prompt = no\n"
        "[dn]\n"
        "CN = 127.0.0.1\n"
        "[v3_ext]\n"
        "subjectAltName = IP:127.0.0.1,DNS:localhost\n"
        "basicConstraints = CA:TRUE\n"
        "keyUsage = critical, digitalSignature, keyEncipherment, keyCertSign\n"
        "extendedKeyUsage = serverAuth\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key_path), "-out", str(cert_path), "-days", "1",
            "-config", str(cfg_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return cert_path, key_path


class _ConcurrentHTTPSServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(self, server_address, handler_cls, ssl_ctx: ssl.SSLContext):
        self.ssl_ctx = ssl_ctx
        self.stats_lock = threading.Lock()
        self.tcp_accepts = 0
        self.tls_handshakes = 0
        super().__init__(server_address, handler_cls)

    def get_request(self):
        sock, addr = super().get_request()
        with self.stats_lock:
            self.tcp_accepts += 1
        return sock, addr

    def process_request_thread(self, request, client_address):
        try:
            tls_sock = self.ssl_ctx.wrap_socket(request, server_side=True)
            with self.stats_lock:
                self.tls_handshakes += 1
        except OSError:
            try:
                request.close()
            except OSError:
                pass
            return
        super().process_request_thread(tls_sock, client_address)


class _LoopbackServers:
    def __init__(self, sources, payloads, cert_path: Path, key_path: Path, *, drop_once_keys=None):
        self.sources = sources
        self.payloads = payloads
        self.drop_once_keys = set(drop_once_keys or ())
        self.lock = threading.Lock()
        self.source_url_batch_sizes = []
        self.storage_gets = 0
        self.active_gets = 0
        self.max_concurrent_gets = 0
        self.cookie_headers_seen = []
        self.auth_headers_seen = []
        self.api_auth_ok = True
        self.expected_sigs = {}

        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        outer = self

        class StorageHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def log_message(self, format, *args):
                return

            def do_GET(self):
                parsed = urlsplit(self.path)
                key = parsed.path.lstrip("/")
                qs = parse_qs(parsed.query)
                with outer.lock:
                    outer.storage_gets += 1
                    outer.active_gets += 1
                    outer.max_concurrent_gets = max(outer.max_concurrent_gets, outer.active_gets)
                    if self.headers.get("Cookie"):
                        outer.cookie_headers_seen.append(self.headers.get("Cookie"))
                    if self.headers.get("Authorization") or self.headers.get("Auth-Token"):
                        outer.auth_headers_seen.append(
                            (self.headers.get("Authorization"), self.headers.get("Auth-Token"))
                        )
                    should_drop = key in outer.drop_once_keys
                    if should_drop:
                        outer.drop_once_keys.remove(key)
                    expected_sig = outer.expected_sigs.get(key)
                try:
                    if should_drop:
                        # Simulate a stale/aborted keep-alive connection before any response bytes.
                        self.close_connection = True
                        return
                    sig = (qs.get("sig") or [""])[0]
                    blob = outer.payloads.get(key)
                    if blob is None:
                        self.send_response(404)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if expected_sig and sig != expected_sig:
                        self.send_response(403)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(blob)))
                    self.send_header("Connection", "keep-alive")
                    self.send_header("Set-Cookie", "sulu_probe=must_not_persist; Path=/; Secure")
                    self.end_headers()
                    self.wfile.write(blob)
                finally:
                    with outer.lock:
                        outer.active_gets -= 1

        class APIHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            disable_nagle_algorithm = True

            def log_message(self, format, *args):
                return

            def _send_json(self, code, payload):
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.headers.get("Authorization") != "session-fixture":
                    outer.api_auth_ok = False
                    self._send_json(401, {"status": "error"})
                    return
                if urlsplit(self.path).path == "/api/jobs/org-1/job-1/source_manifest":
                    self._send_json(200, {
                        "status": "success",
                        "body": {"files": outer.sources, "nextCursor": "", "truncated": False},
                    })
                    return
                self._send_json(404, {"status": "error"})

            def do_POST(self):
                if self.headers.get("Authorization") != "session-fixture":
                    outer.api_auth_ok = False
                    self._send_json(401, {"status": "error"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                req_sources = body.get("sources") or []
                if len(req_sources) > 100:
                    self._send_json(400, {"status": "error"})
                    return
                with outer.lock:
                    outer.source_url_batch_sizes.append(len(req_sources))
                    post_idx = len(outer.source_url_batch_sizes)
                    urls = []
                    for item in req_sources:
                        sig = f"sig-{post_idx}-{item['frame']}"
                        outer.expected_sigs[item["key"]] = sig
                        urls.append({
                            "frame": item["frame"],
                            "key": item["key"],
                            "url": f"https://127.0.0.1:{outer.storage_port}/{item['key']}?sig={sig}",
                        })
                self._send_json(200, {
                    "status": "success",
                    "body": {"count": len(urls), "expires_in": 600, "urls": urls},
                })

        self.storage_server = _ConcurrentHTTPSServer(("127.0.0.1", 0), StorageHandler, ssl_ctx)
        self.api_server = _ConcurrentHTTPSServer(("127.0.0.1", 0), APIHandler, ssl_ctx)
        self.storage_port = self.storage_server.server_address[1]
        self.api_port = self.api_server.server_address[1]
        self._threads = [
            threading.Thread(target=self.storage_server.serve_forever, daemon=True),
            threading.Thread(target=self.api_server.serve_forever, daemon=True),
        ]

    def __enter__(self):
        for thread in self._threads:
            thread.start()
        return self

    def __exit__(self, *args):
        self.storage_server.shutdown()
        self.storage_server.server_close()
        self.api_server.shutdown()
        self.api_server.server_close()
        for thread in self._threads:
            thread.join(timeout=5)


class _FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


class _FakeResponse:
    def __init__(self, body=None, *, status=200, content=b"frame"):
        self.status_code = status
        self._payload = {"status": "success", "body": body}
        self._content = content

    def json(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, _chunk_size):
        yield self._content


class DownloadWorkerBatchReuseTest(unittest.TestCase):
    def setUp(self):
        self.worker = _load_worker_module()
        self.worker.job_id = "job-1"
        self.worker.logger = MagicMock()
        self.worker._download_actions = None
        self.worker._SKIPPED_OUTPUTS_WARNED = False

    def test_storage_session_has_zero_transport_retries_and_blocks_cookies_and_netrc(self):
        objects = self.worker._new_storage_session()
        try:
            adapter = objects.get_adapter("https://storage.example/object")
            self.assertEqual(adapter.max_retries.total, 0)
            self.assertIs(adapter.max_retries.read, False)
            self.assertNotIn("Authorization", objects.headers)
            self.assertNotIn("Auth-Token", objects.headers)
            # Explicit no-op auth hook suppresses implicit netrc lookups.
            self.assertTrue(callable(objects.auth))
            with tempfile.TemporaryDirectory() as tmp:
                netrc_path = Path(tmp) / "netrc"
                netrc_path.write_text(
                    "machine storage.example login leaked password secret\n",
                    encoding="utf-8",
                )
                with patch.dict(os.environ, {"NETRC": str(netrc_path)}):
                    prepared = objects.prepare_request(
                        requests.Request("GET", "https://storage.example/job-1/output/0001.png", headers={})
                    )
                self.assertNotIn("Authorization", prepared.headers)
                self.assertNotIn("Cookie", prepared.headers)
        finally:
            objects.close()

    def test_expired_buffered_urls_are_never_dispatched_and_resign_in_order(self):
        sources, payloads = _make_sources(20, payload_size=64)
        clock = _FakeClock()
        sign_batches = []
        downloaded_urls = []
        dl_lock = threading.Lock()
        first_wave_started = threading.Event()
        release_first_wave = threading.Event()

        class Backend:
            def request(self, method, url, **kwargs):
                if url.endswith("/source_manifest"):
                    return _FakeResponse({"files": sources, "nextCursor": "", "truncated": False})
                if url.endswith("/source_urls"):
                    req = kwargs["json"]["sources"]
                    sign_batches.append([item["frame"] for item in req])
                    sig_round = len(sign_batches)
                    return _FakeResponse({
                        "expires_in": 600,
                        "urls": [
                            {**item, "url": f"https://storage.example/{item['key']}?sig=round-{sig_round}"}
                            for item in req
                        ],
                    })
                raise AssertionError(f"Unexpected URL: {url}")

            def get(self, url, **kwargs):
                key = urlsplit(url).path.lstrip("/")
                with dl_lock:
                    downloaded_urls.append(url)
                    count = len(downloaded_urls)
                if count <= 8:
                    if count == 8:
                        # Advance absolute clock past safe_age (600 - 120 = 480s) while wave 1 is active.
                        clock.now = 481.0
                        first_wave_started.set()
                    first_wave_started.wait(timeout=5)
                return _FakeResponse(content=payloads[key])

        backend = Backend()
        self.worker.data = {
            "pocketbase_url": "https://api.superlumin.al",
            "user_token": "session-fixture",
            "project": {"id": "project-1", "organization_id": "org-1"},
        }
        self.worker.session = backend

        real_session = requests.Session
        created_sessions = []

        def tracked_session():
            s = real_session()
            s.get = backend.get
            orig_close = s.close
            s._closed_flag = False

            def close_and_mark():
                s._closed_flag = True
                orig_close()

            s.close = close_and_mark
            created_sessions.append(s)
            return s

        with tempfile.TemporaryDirectory() as directory, \
             patch.object(self.worker.requests, "Session", side_effect=tracked_session), \
             patch.object(self.worker.time, "monotonic", side_effect=clock.monotonic):
            outcome = self.worker._run_selected_downloader(directory, "single")
            self.assertEqual(outcome, "available")
            for src in sources:
                rel = src["key"].split("job-1/output/", 1)[1]
                target = Path(directory) / rel
                self.assertEqual(target.read_bytes(), payloads[src["key"]])
                self.assertEqual(target.stat().st_mtime_ns // 1_000_000, src["last_modified"])

        # Round 1 signed all 20; after clock jumped past safe_age (480s), remaining 12 had to re-sign in order!
        self.assertEqual(len(sign_batches), 2)
        self.assertEqual(sign_batches[0], [f"{i:04d}" for i in range(1, 21)])
        self.assertEqual(sign_batches[1], [f"{i:04d}" for i in range(9, 21)])
        round2_urls = [u for u in downloaded_urls if "sig=round-2" in u]
        self.assertEqual(len(round2_urls), 12)
        self.assertLessEqual(len(created_sessions), self.worker._DOWNLOAD_WORKERS)
        self.assertTrue(all(s._closed_flag for s in created_sessions))

    def test_cancellation_cleans_temp_files_and_closes_reused_sessions(self):
        sources, payloads = _make_sources(16, payload_size=128 * 1024)
        cancel_after = threading.Event()
        created_sessions = []
        real_session = requests.Session

        class SlowChunkResponse:
            status_code = 200

            def __init__(self, blob):
                self._blob = blob

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def iter_content(self, chunk_size):
                cancel_after.set()
                for offset in range(0, len(self._blob), chunk_size):
                    yield self._blob[offset:offset + chunk_size]

        class Backend:
            def request(self, method, url, **kwargs):
                if url.endswith("/source_manifest"):
                    return _FakeResponse({"files": sources, "nextCursor": "", "truncated": False})
                if url.endswith("/source_urls"):
                    return _FakeResponse({
                        "expires_in": 600,
                        "urls": [
                            {**item, "url": f"https://storage.example/{item['key']}?sig=1"}
                            for item in kwargs["json"]["sources"]
                        ],
                    })
                raise AssertionError(url)

            def get(self, url, **kwargs):
                key = urlsplit(url).path.lstrip("/")
                return SlowChunkResponse(payloads[key])

        backend = Backend()
        self.worker.data = {
            "pocketbase_url": "https://api.superlumin.al",
            "user_token": "session-fixture",
            "project": {"id": "project-1", "organization_id": "org-1"},
        }
        self.worker.session = backend

        def tracked_session():
            s = real_session()
            s.get = backend.get
            orig_close = s.close
            s._closed_flag = False

            def close_and_mark():
                s._closed_flag = True
                orig_close()

            s.close = close_and_mark
            created_sessions.append(s)
            return s

        def poll_and_cancel():
            if cancel_after.is_set():
                raise self.worker._DownloadCancelled()

        with tempfile.TemporaryDirectory() as directory, \
             patch.object(self.worker.requests, "Session", side_effect=tracked_session), \
             patch.object(self.worker, "_poll_download_actions", side_effect=poll_and_cancel):
            with self.assertRaises(self.worker._DownloadCancelled):
                self.worker._run_selected_downloader(directory, "single")
            leftovers = [p for p in Path(directory).rglob("*") if p.name.casefold().startswith(".sulu-download-")]
            self.assertEqual(leftovers, [])

        self.assertGreater(len(created_sessions), 0)
        self.assertLessEqual(len(created_sessions), self.worker._DOWNLOAD_WORKERS)
        self.assertTrue(all(s._closed_flag for s in created_sessions))

    def test_205_frames_respect_backend_batch_limit_100(self):
        sources, payloads = _make_sources(205, payload_size=32)
        batch_sizes = []

        class Backend:
            def request(self, method, url, **kwargs):
                if url.endswith("/source_manifest"):
                    return _FakeResponse({"files": sources, "nextCursor": "", "truncated": False})
                if url.endswith("/source_urls"):
                    req = kwargs["json"]["sources"]
                    assert len(req) <= 100
                    batch_sizes.append(len(req))
                    return _FakeResponse({
                        "expires_in": 600,
                        "urls": [
                            {**item, "url": f"https://storage.example/{item['key']}?sig={len(batch_sizes)}"}
                            for item in req
                        ],
                    })
                raise AssertionError(url)

            def get(self, url, **kwargs):
                key = urlsplit(url).path.lstrip("/")
                return _FakeResponse(content=payloads[key])

        backend = Backend()
        self.worker.data = {
            "pocketbase_url": "https://api.superlumin.al",
            "user_token": "session-fixture",
            "project": {"id": "project-1", "organization_id": "org-1"},
        }
        self.worker.session = backend
        real_session = requests.Session

        def fake_session():
            s = real_session()
            s.get = backend.get
            return s

        with tempfile.TemporaryDirectory() as directory, \
             patch.object(self.worker.requests, "Session", side_effect=fake_session):
            self.worker._run_selected_downloader(directory, "single")
            self.assertEqual(len(list((Path(directory) / "composite").glob("*.png"))), 205)

        self.assertEqual(batch_sizes, [100, 100, 5])

    @unittest.skipUnless(shutil.which("openssl"), "openssl CLI required for loopback TLS test")
    def test_loopback_https_100_frames_reuses_tls_blocks_cookies_netrc_and_recovers_stale_socket(self):
        sources, payloads = _make_sources(100, payload_size=4096)
        real_session = requests.Session
        created_sessions = []

        def tracked_session():
            s = real_session()
            orig_close = s.close
            s._closed_flag = False

            def close_and_mark():
                s._closed_flag = True
                orig_close()

            s.close = close_and_mark
            created_sessions.append(s)
            return s

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cert_path, key_path = _generate_loopback_cert(tmp_path)
            dest_dir = tmp_path / "dest"
            netrc_path = tmp_path / "netrc"
            netrc_path.write_text(
                "machine 127.0.0.1 login leaked password secret\n",
                encoding="utf-8",
            )

            # Drop one frame mid-batch to prove stale keep-alive disconnects are NOT
            # retried at the transport layer and recover via fresh re-sign in caller retry.
            dropped_key = sources[49]["key"]
            with patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": str(cert_path), "NETRC": str(netrc_path)}), \
                 _LoopbackServers(sources, payloads, cert_path, key_path, drop_once_keys={dropped_key}) as servers:
                api_session = real_session()
                try:
                    self.worker.data = {
                        "pocketbase_url": f"https://localhost:{servers.api_port}",
                        "user_token": "session-fixture",
                        "project": {"id": "project-1", "organization_id": "org-1"},
                    }
                    self.worker.session = api_session
                    with patch.object(self.worker.requests, "Session", side_effect=tracked_session), \
                         patch.object(self.worker, "_wait_for_download_actions"):
                        outcome = self.worker._run_selected_downloader(str(dest_dir), "single")
                finally:
                    api_session.close()

                self.assertEqual(outcome, "available")
                self.assertTrue(servers.api_auth_ok)
                # Batch 1 signed all 100; retry signed only the 1 dropped frame.
                self.assertEqual(servers.source_url_batch_sizes, [100, 1])
                # Exactly 101 GETs total (100 frames + 1 explicit caller retry after stale disconnect -> zero urllib3 retries).
                self.assertEqual(servers.storage_gets, 101)
                # TLS handshakes stay bounded near _DOWNLOAD_WORKERS (+1 reconnect for dropped socket), far below 100.
                self.assertLessEqual(servers.storage_server.tls_handshakes, self.worker._DOWNLOAD_WORKERS + 1)
                self.assertLessEqual(servers.max_concurrent_gets, self.worker._DOWNLOAD_WORKERS)
                self.assertEqual(servers.cookie_headers_seen, [])
                self.assertEqual(servers.auth_headers_seen, [])

            self.assertLessEqual(len(created_sessions), self.worker._DOWNLOAD_WORKERS)
            self.assertTrue(all(s._closed_flag for s in created_sessions))
            self.assertTrue(all(len(s.cookies) == 0 for s in created_sessions))

            # Verify every downloaded frame's bytes and exact millisecond mtime.
            for src in sources:
                rel = src["key"].split("job-1/output/", 1)[1]
                target = dest_dir / rel
                self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(),
                                 hashlib.sha256(payloads[src["key"]]).hexdigest())
                self.assertEqual(target.stat().st_mtime_ns // 1_000_000, src["last_modified"])


if __name__ == "__main__":
    unittest.main()
