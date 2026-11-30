"""The server's own requests to other sites (the Nakama match list, Twitch, the league, Discord, VirusTotal), made
cheaply (2026-11-30).

`httpx.get(...)` and `httpx.Client()` each build a new TLS setup: the whole certificate list is read and parsed again,
0.42 s of CPU on the development PC every time (measured; the NAS is 5-12x slower), and the connection is thrown away
after one answer. The Arena counter alone asked every 10 s, so the web server spent a large part of one core on this
around the clock, and pages waited behind it.

- `tls()`: the certificate list, read once per process and shared by every client.
- `client(**kw)`: a new `httpx.Client` using it (for the few requests made now and then, and the tests' hooks).
- `get(name, url, **kw)`: for the pollers. One kept client per `name`, so the connection stays open between polls (no
  new handshake). A kept connection the other side closed meanwhile is tried once more on a new one."""

import ssl
import threading

import httpx

_lock = threading.Lock()
_tls: ssl.SSLContext | None = None
_kept: dict[str, httpx.Client] = {}


def tls() -> ssl.SSLContext:
    global _tls
    if _tls is None:
        with _lock:
            if _tls is None:
                _tls = httpx.create_ssl_context()
    return _tls


def client(**kw) -> httpx.Client:
    return httpx.Client(verify=tls(), **kw)


def _kept_client(name: str) -> httpx.Client:
    kept = _kept.get(name)
    if kept is None:
        context = tls()  # before the lock: tls() takes it too
        with _lock:
            kept = _kept.get(name)
            if kept is None:
                # one connection per poller is all it ever uses; kept open up to 5 minutes between two requests
                kept = _kept[name] = httpx.Client(verify=context, limits=httpx.Limits(max_connections=2, max_keepalive_connections=1,
                                                                                   keepalive_expiry=300))
    return kept


def get(name: str, url: str, **kw) -> httpx.Response:
    kept = _kept_client(name)
    try:
        return kept.get(url, **kw)
    except (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError, httpx.CloseError):
        return kept.get(url, **kw)  # the kept connection was closed by the other side: once more, on a new one
