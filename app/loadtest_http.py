"""Thread-safe HTTP Keep-Alive connection pool for load testing."""

from __future__ import annotations

import http.client
import socket
import threading
from typing import Any
from urllib.parse import urlparse


class KeepAlivePool:
    """Reuse HTTP/1.1 connections across worker threads."""

    def __init__(self, *, max_idle_per_host: int = 32, timeout: float = 5.0) -> None:
        self._max_idle = max(1, int(max_idle_per_host))
        self._timeout = float(timeout)
        self._lock = threading.Lock()
        self._idle: dict[tuple[str, int, bool], list[http.client.HTTPConnection]] = {}

    def close(self) -> None:
        with self._lock:
            for conns in self._idle.values():
                for conn in conns:
                    try:
                        conn.close()
                    except Exception:
                        pass
            self._idle.clear()

    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float | None = None,
    ) -> tuple[int, bytes, dict[str, str]]:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError(f"unsupported scheme: {parsed.scheme}")
        host = parsed.hostname or ""
        if not host:
            raise ValueError("url missing host")
        secure = parsed.scheme == "https"
        port = parsed.port or (443 if secure else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        key = (host, int(port), secure)
        wait = self._timeout if timeout is None else float(timeout)
        hdrs = {
            "Host": host if not parsed.port else f"{host}:{parsed.port}",
            "Connection": "keep-alive",
            "Accept": "*/*",
            "User-Agent": "mini-supervisor-loadtest/2.0",
        }
        if headers:
            hdrs.update(headers)
        if body is not None:
            hdrs.setdefault("Content-Length", str(len(body)))

        conn = self._acquire(key, wait)
        try:
            conn.request(method.upper(), path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            # Drain trailers / ensure connection reusable.
            status = int(resp.status)
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            connection_hdr = (resp_headers.get("connection") or "").lower()
            reuse = "close" not in connection_hdr and status != 0
            if reuse:
                self._release(key, conn)
            else:
                try:
                    conn.close()
                except Exception:
                    pass
            return status, data, resp_headers
        except (http.client.HTTPException, OSError, socket.timeout, TimeoutError):
            try:
                conn.close()
            except Exception:
                pass
            raise

    def _acquire(
        self, key: tuple[str, int, bool], timeout: float
    ) -> http.client.HTTPConnection:
        with self._lock:
            bucket = self._idle.get(key) or []
            while bucket:
                conn = bucket.pop()
                self._idle[key] = bucket
                return conn
        host, port, secure = key
        if secure:
            conn = http.client.HTTPSConnection(host, port=port, timeout=timeout)
        else:
            conn = http.client.HTTPConnection(host, port=port, timeout=timeout)
        return conn

    def _release(self, key: tuple[str, int, bool], conn: http.client.HTTPConnection) -> None:
        with self._lock:
            bucket = self._idle.setdefault(key, [])
            if len(bucket) >= self._max_idle:
                try:
                    conn.close()
                except Exception:
                    pass
                return
            bucket.append(conn)
