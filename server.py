#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""translate-proxy：把 Google 翻译网页接口做成可自托管的中转服务（仅标准库）。

两种用法：
1) 原样透传 /translate_a/*（GET/POST，保留查询串与表单体），
   插件只需把接口域名 translate.googleapis.com 换成服务地址。
2) 便捷接口 POST /api/translate {"q":"...", "to":"zh-CN", "from":"auto"}
   -> {"translated":"...", "source":"en", "target":"zh-CN"}

环境变量见 README.md。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict, defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.0.0"
START_TS = time.time()


def _int_env(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _cfg():
    up = os.environ.get("UPSTREAMS", "https://translate.googleapis.com,https://translate.google.com")
    return {
        "host": os.environ.get("HOST", "0.0.0.0"),
        "port": _int_env("PORT", 8080),
        "upstreams": [x.strip().rstrip("/") for x in up.split(",") if x.strip()]
        or ["https://translate.googleapis.com"],
        "token": os.environ.get("ACCESS_TOKEN", "").strip(),
        "rate": _int_env("RATE_LIMIT_PER_MIN", 120),
        "cache_ttl": _int_env("CACHE_TTL", 21600),
        "cache_max": _int_env("CACHE_MAX", 2000),
        "max_body": _int_env("MAX_BODY", 65536),
        "max_upstream": _int_env("MAX_UPSTREAM_BODY", 4 * 1024 * 1024),
        "timeout": float(os.environ.get("UPSTREAM_TIMEOUT", "12") or 12),
        "retries": max(1, _int_env("RETRIES_PER_UPSTREAM", 2)),
        "origins": os.environ.get("ALLOW_ORIGINS", "*").strip() or "*",
        "proxy": os.environ.get("PROXY_URL", "").strip(),
        "ua": os.environ.get(
            "UPSTREAM_UA",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        ),
        "trust_fwd": os.environ.get("TRUST_X_FORWARDED_FOR", "1").strip().lower()
        not in ("0", "false", "no"),
        "client_param": os.environ.get("UPSTREAM_CLIENT", "dict-chrome-ex").strip(),
    }


CFG = _cfg()

if CFG["proxy"]:
    OPENER = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": CFG["proxy"], "https": CFG["proxy"]})
    )
else:
    OPENER = urllib.request.build_opener()

_LOCK = threading.Lock()
STATS = defaultdict(int)
STATS.update({
    "requests": 0, "cache_hits": 0, "rate_limited": 0, "upstream_errors": 0,
    "upstream_429": 0, "auth_fail": 0, "translated_chars": 0,
})


class Cache:
    def __init__(self, ttl, maxn):
        self.ttl, self.maxn = ttl, maxn
        self.d = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key):
        with self.lock:
            item = self.d.get(key)
            if not item:
                return None
            exp, payload = item
            if exp < time.time():
                self.d.pop(key, None)
                return None
            self.d.move_to_end(key)
            return payload

    def set(self, key, payload):
        with self.lock:
            self.d[key] = (time.time() + self.ttl, payload)
            self.d.move_to_end(key)
            while len(self.d) > self.maxn:
                self.d.popitem(last=False)

    def size(self):
        with self.lock:
            return len(self.d)


class RateLimiter:
    def __init__(self, per_min):
        self.per_min = per_min
        self.hits = defaultdict(deque)
        self.lock = threading.Lock()
        self.last_clean = time.time()

    def allow(self, key):
        if self.per_min <= 0:
            return True
        now = time.time()
        with self.lock:
            q = self.hits[key]
            while q and q[0] < now - 60:
                q.popleft()
            if len(q) >= self.per_min:
                return False
            q.append(now)
            if now - self.last_clean > 300:
                for k in [k for k, v in self.hits.items() if not v]:
                    self.hits.pop(k, None)
                self.last_clean = now
            return True


CACHE = Cache(CFG["cache_ttl"], CFG["cache_max"])
LIMITER = RateLimiter(CFG["rate"])


def strip_auth_params(query):
    if not query:
        return ""
    pairs = [p for p in query.split("&")
             if p.split("=", 1)[0] not in ("key", "token")]
    return "&".join(pairs)


def rewrite_client(query):
    """把 client 参数统一改成可用值（默认 dict-chrome-ex），避免 gtx 被谷歌 429。"""
    cp = CFG.get("client_param", "")
    if not cp:
        return query
    pairs = [x for x in query.split("&") if x]
    out, found = [], False
    for x in pairs:
        if x.split("=", 1)[0] == "client":
            out.append("client=" + cp)
            found = True
        else:
            out.append(x)
    if not found:
        out.append("client=" + cp)
    return "&".join(out)


def upstream_fetch(method, path_qs, body, content_type):
    headers = {"User-Agent": CFG["ua"], "Accept": "*/*",
               "Accept-Encoding": "identity"}
    if content_type:
        headers["Content-Type"] = content_type
    last = (502, "application/json; charset=utf-8",
            json.dumps({"error": "upstream_unreachable"}).encode())
    for base in CFG["upstreams"]:
        for attempt in range(CFG["retries"]):
            req = urllib.request.Request(
                base + path_qs,
                data=body if method == "POST" else None,
                headers=headers, method=method)
            try:
                with OPENER.open(req, timeout=CFG["timeout"]) as resp:
                    data = resp.read(CFG["max_upstream"])
                    ctype = resp.headers.get("Content-Type",
                                             "application/json; charset=utf-8")
                    return resp.status, ctype, data
            except urllib.error.HTTPError as exc:
                status = exc.code
                try:
                    err = exc.read(CFG["max_upstream"])
                except Exception:
                    err = b""
                ctype = (exc.headers.get("Content-Type", "application/json")
                         if exc.headers else "application/json")
                if status == 429:
                    with _LOCK:
                        STATS["upstream_429"] += 1
                if status == 429 or status >= 500:
                    last = (status, ctype, err or b'{"error":"upstream_error"}')
                    if attempt + 1 < CFG["retries"]:
                        time.sleep(0.6 * (attempt + 1))
                        continue
                    break
                with _LOCK:
                    STATS["upstream_errors"] += 1
                return status, ctype, err
            except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
                last = (502, "application/json; charset=utf-8",
                        json.dumps({"error": "upstream_unreachable",
                                    "detail": type(exc).__name__}).encode())
                if attempt + 1 < CFG["retries"]:
                    time.sleep(0.6 * (attempt + 1))
                    continue
                break
    with _LOCK:
        STATS["upstream_errors"] += 1
    return last


def proxy_cached(method, path_qs, body, content_type):
    key = hashlib.sha1(
        (method + " " + path_qs + "\n").encode() + (body or b"")
    ).hexdigest()
    hit = CACHE.get(key)
    if hit:
        with _LOCK:
            STATS["cache_hits"] += 1
        return hit[0], hit[1], hit[2], True
    status, ctype, data = upstream_fetch(method, path_qs, body, content_type)
    if status == 200 and len(data) <= CFG["max_upstream"]:
        CACHE.set(key, (status, ctype, data))
    return status, ctype, data, False


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "translate-proxy/" + VERSION

    def log_message(self, fmt, *args):
        return

    def _client_ip(self):
        if CFG["trust_fwd"]:
            h = self.headers.get("X-Forwarded-For", "")
            if h:
                return h.split(",")[0].strip()
        return self.client_address[0]

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", CFG["origins"])
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, X-API-Key, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Max-Age", "86400")

    def _send(self, status, ctype, body, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Proxy", "translate-proxy/" + VERSION)
        self._cors()
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, obj, extra=None):
        self._send(status, "application/json; charset=utf-8",
                   json.dumps(obj, ensure_ascii=False).encode("utf-8"), extra)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self._cors()
        self.end_headers()

    def do_HEAD(self):
        self._handle("GET")

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _token_ok(self, path):
        tok = CFG["token"]
        if not tok:
            return path
        if path.startswith("/t/"):
            parts = path.split("/", 3)
            if len(parts) == 4 and hmac.compare_digest(parts[2], tok):
                return "/" + parts[3]
            return None
        got = self.headers.get("X-API-Key") or ""
        if not got:
            auth = self.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                got = auth[7:].strip()
        if not got:
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            got = (qs.get("key") or qs.get("token") or [""])[0]
        return path if got and hmac.compare_digest(got, tok) else None

    def _handle(self, method):
        parts = urllib.parse.urlsplit(self.path)
        raw_path, query = parts.path, parts.query
        with _LOCK:
            STATS["requests"] += 1
        ip = self._client_ip()

        if raw_path == "/healthz":
            return self._json(200, {"ok": True, "version": VERSION})

        if not LIMITER.allow(ip):
            with _LOCK:
                STATS["rate_limited"] += 1
            return self._json(429, {"error": "rate_limited", "retry_after": 60},
                              {"Retry-After": "60"})

        path = self._token_ok(raw_path)
        if path is None:
            with _LOCK:
                STATS["auth_fail"] += 1
            return self._json(401, {"error": "unauthorized"})

        if path == "/" and method == "GET":
            return self._json(200, {
                "name": "translate-proxy", "version": VERSION,
                "auth": bool(CFG["token"]),
                "endpoints": ["/translate_a/single (透传)", "/translate_a/t (透传)",
                              "/api/translate (POST JSON)", "/healthz", "/stats"],
            })

        if path == "/stats" and method == "GET":
            with _LOCK:
                snap = dict(STATS)
            snap.update({"uptime_s": int(time.time() - START_TS),
                         "cache_size": CACHE.size(), "version": VERSION,
                         "auth": bool(CFG["token"])})
            return self._json(200, snap)

        body = b""
        ctype = self.headers.get("Content-Type", "")
        if method == "POST":
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n > CFG["max_body"]:
                return self._json(413, {"error": "body_too_large",
                                        "limit": CFG["max_body"]})
            body = self.rfile.read(n) if n else b""

        if path == "/api/translate":
            try:
                if "json" in ctype.lower():
                    payload = json.loads(body.decode("utf-8") or "{}")
                else:
                    payload = {k: v[0] for k, v in
                               urllib.parse.parse_qs(body.decode("utf-8")).items()}
            except Exception:
                return self._json(400, {"error": "bad_request"})
            q = (payload.get("q") or payload.get("text") or "").strip()
            if not q:
                return self._json(400, {"error": "missing_q"})
            to = payload.get("to") or payload.get("target") or "zh-CN"
            src = payload.get("from") or payload.get("source") or "auto"
            up_qs = ("/translate_a/single?client=" + urllib.parse.quote(CFG["client_param"]) + "&sl=" + urllib.parse.quote(src)
                     + "&tl=" + urllib.parse.quote(to)
                     + "&dt=t&q=" + urllib.parse.quote(q))
            status, resp_ctype, data, cached = proxy_cached("GET", up_qs, None, None)
            if status != 200:
                return self._send(status, resp_ctype, data,
                                  {"X-Cache": "HIT" if cached else "MISS"})
            try:
                j = json.loads(data.decode("utf-8"))
                segs = j[0] or []
                text = "".join(seg[0] for seg in segs if seg and seg[0])
                source = j[2] if len(j) > 2 and isinstance(j[2], str) else src
                with _LOCK:
                    STATS["translated_chars"] += len(q)
                return self._json(200, {"translated": text, "source": source,
                                        "target": to},
                                  {"X-Cache": "HIT" if cached else "MISS"})
            except Exception as exc:
                return self._json(502, {"error": "bad_upstream_payload",
                                        "detail": type(exc).__name__})

        if path.startswith("/translate_a/") or path.startswith("/translate_"):
            clean = rewrite_client(strip_auth_params(query))
            up_qs = path + ("?" + clean if clean else "")
            if method == "GET":
                st, ct, data, cached = proxy_cached("GET", up_qs, None, None)
            else:
                st, ct, data, cached = proxy_cached("POST", up_qs, body, ctype)
            return self._send(st, ct, data,
                              {"X-Cache": "HIT" if cached else "MISS"})

        return self._json(404, {"error": "not_found",
                                "hint": "try /translate_a/single or /api/translate"})


def main():
    ThreadingHTTPServer.allow_reuse_address = True
    srv = ThreadingHTTPServer((CFG["host"], CFG["port"]), Handler)
    srv.daemon_threads = True
    print("[translate-proxy] v%s listening on http://%s:%s upstreams=%s auth=%s "
          "rate=%s/min cache_ttl=%ss" % (
              VERSION, CFG["host"], CFG["port"], ",".join(CFG["upstreams"]),
              "on" if CFG["token"] else "off", CFG["rate"], CFG["cache_ttl"]),
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
