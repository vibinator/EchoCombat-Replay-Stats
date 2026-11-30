"""The server's own requests to other sites share one TLS setup and, for the pollers, one kept connection (outbound.py)."""

import threading

import httpx

from backend import outbound


def test_the_tls_setup_is_built_once_and_a_poller_keeps_its_client(monkeypatch):
    monkeypatch.setattr(outbound, "_kept", {})
    got = []
    # in a thread: taking the lock twice once hung every poller for good (2026-11-30, caught before release)
    worker = threading.Thread(target=lambda: got.append((outbound._kept_client("t"), outbound._kept_client("t"))), daemon=True)
    worker.start()
    worker.join(timeout=30)
    assert got and got[0][0] is got[0][1]
    assert outbound.tls() is outbound.tls()
    with outbound.client(timeout=5) as c:
        assert isinstance(c, httpx.Client)
    got[0][0].close()


def test_a_closed_kept_connection_is_tried_once_more(monkeypatch):
    calls = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if len(calls) == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(outbound, "_kept", {"t": httpx.Client(transport=httpx.MockTransport(handle))})
    assert outbound.get("t", "https://example.invalid/list").json() == {"ok": True}
    assert calls == ["/list", "/list"]
