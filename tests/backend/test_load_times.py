"""Load-time work of 2026-11-16: combat answers kept like the replay ones, the quick JSON reply, the start-up warm-up of
the Matches / Leaderboard first screens, and the files the pages now load from the site itself."""

import json
import os

import pytest
from app_helpers import app_client, make_settings

from backend import cache, combat, guard
from backend.api import overview
from backend.stats.maps import minimap_url
from test_combat import SESSION, SESSION_2, player, put, report


@pytest.fixture
def settings(tmp_path):
    return make_settings(tmp_path, combat_source_dir=tmp_path / "recorder")


def sync(client):
    state = client.app.state
    return combat.sync_once(state.sessionmaker, state.settings, combat.CombatState())


def test_combat_answers_are_kept_and_follow_new_reports(settings):
    put(settings, f"{SESSION}.json", report())
    with app_client(settings) as client:
        sync(client)
        first = client.get("/api/combat/leaderboard", params={"min_games": 1})
        again = client.get("/api/combat/leaderboard", params={"min_games": 1})
        assert (first.headers["x-echovr-cache"], again.headers["x-echovr-cache"]) == ("MISS", "HIT")
        assert first.json()["total"] == 1 and first.headers["etag"] == again.headers["etag"]
        unchanged = client.get("/api/combat/leaderboard", params={"min_games": 1}, headers={"If-None-Match": first.headers["etag"]})
        assert unchanged.status_code == 304
        # another report: the kept answers are out of date at once (tests rebuild before answering)
        put(settings, f"{SESSION_2}.json", report(session=SESSION_2, started="2026-11-05T17:54:16",
                                                   players=[player(user_id="77", name="Other", kills=9)]))
        sync(client)
        cache._stamps.clear()
        from backend.api import combat as combat_api
        combat_api._stamps.clear()  # the stamp is re-read at most every 2 s
        assert client.get("/api/combat/leaderboard", params={"min_games": 1}).json()["total"] == 2
        assert client.get("/api/combat/summary").json()["matches"] == 2
        assert client.get("/api/combat/matches/" + "0" * 8 + "-0000-0000-0000-" + "0" * 12).status_code == 404  # never kept


def test_json_reply_has_an_etag_and_answers_304():
    from starlette.requests import Request

    def ask(headers=()):
        return cache.json_reply(Request({"type": "http", "headers": list(headers)}), {"a": [1, 2], 3: "x"})

    first = ask()
    assert json.loads(first.body) == {"a": [1, 2], "3": "x"} and first.headers["etag"].startswith('W/"')
    assert ask([(b"if-none-match", first.headers["etag"].encode())]).status_code == 304


def test_warm_fills_the_first_screens(tmp_path):
    with app_client(make_settings(tmp_path)) as client:
        overview.warm(client.app)
        kept = {key[0] for key in client.app.state.response_cache.entries}
        assert {"overview", "matches", "matches-summary", "leaderboard-overview"} <= kept
        hit = client.get("/api/matches", params={"with_players": "true", "limit": 24, "offset": 0})
        assert hit.headers["x-echovr-cache"] == "HIT" and json.loads(hit.content)["total"] == 0


def test_fonts_and_pictures_come_from_the_site_itself():
    assert "googleapis" not in guard.CONTENT_SECURITY_POLICY and "gstatic" not in guard.CONTENT_SECURITY_POLICY
    assert "font-src 'self'" in guard.CONTENT_SECURITY_POLICY
    assert minimap_url("dyson") == "/minimaps/dyson.webp" and minimap_url("fission") == "/minimaps/fission.webp?v=2"


def test_response_cache_size_is_a_setting(tmp_path):
    with app_client(make_settings(tmp_path, response_cache_mb=3)) as client:
        client.get("/api/overview")
        assert client.app.state.response_cache.max_bytes == 3 * 1024 * 1024


# --- 2026.11.16.22: the first load after a restart ---------------------------------------------------------------

def test_most_asked_answers_are_built_again_after_a_restart(tmp_path):
    import threading

    from backend import popular

    settings = make_settings(tmp_path, warm_answers=10)
    with app_client(settings) as client:
        for _ in range(3):
            client.get("/api/matches", params={"limit": 5})
        client.get("/api/overview")
        client.get("/api/overview", params={"_v": "2026.1.1.1"})  # past a Cloudflare copy: the same question
        client.get("/api/auth/me")  # depends on the visitor: never remembered
        client.get("/api/matches/thumbnails", params={"ids": "1"})  # a list of ids: not worth building ahead
    saved = json.loads((settings.data_dir / "cache" / "popular.json").read_text(encoding="utf-8"))["paths"]
    assert list(saved) == ["/api/matches?limit=5", "/api/overview"] and saved["/api/overview"] == 2

    with app_client(settings) as client:  # the restart: nothing is kept yet
        assert popular.rebuild(client.app, 10, threading.Event()) == 2
        again = client.get("/api/matches", params={"limit": 5})
        assert again.headers["x-echovr-cache"] == "HIT"
        # the server asking itself is not a visitor asking: the counts only moved by the request above
        assert client.app.state.popular.scores["/api/overview"] < 2.01


def test_rebuilding_is_off_without_the_setting(tmp_path):
    with app_client(make_settings(tmp_path)) as client:
        client.get("/api/overview")
        assert getattr(client.app.state, "popular", None) is None
    assert not (tmp_path / "data" / "cache" / "popular.json").exists()


def test_page_and_scripts_are_sent_from_memory_compressed_once(tmp_path):
    from backend.main import FRONTEND_DIST

    if not (FRONTEND_DIST / "index.html").is_file():
        pytest.skip("the website is not built here")
    script = next(p for p in sorted((FRONTEND_DIST / "assets").glob("index-*.js")))
    with app_client(make_settings(tmp_path)) as client:
        home = client.get("/")
        page = client.get("/matches/12")  # a page address: the same index.html
        assert home.status_code == page.status_code == 200 and home.content == page.content == (FRONTEND_DIST / "index.html").read_bytes()
        assert home.headers["content-type"].startswith("text/html") and home.headers["cache-control"] == "no-cache"
        assert client.get("/", headers={"If-None-Match": home.headers["etag"]}).status_code == 304
        js = client.get(f"/assets/{script.name}")
        assert js.content == script.read_bytes() and js.headers["content-encoding"] == "gzip"
        assert js.headers["cache-control"] == "public, max-age=31536000, immutable"
        plain = client.get(f"/assets/{script.name}", headers={"Accept-Encoding": "identity"})
        assert plain.content == script.read_bytes() and "content-encoding" not in plain.headers
        assert client.get("/missing.txt").status_code == 404 and client.get("/assets/nope.js").status_code == 404
        assert client.get("/api/nothing-here").status_code == 404


def test_pictures_and_models_keep_their_etag_when_the_site_is_built_again(tmp_path, monkeypatch):
    """The ETag is the content's: an update of the site writes every file anew, with a new date, and visitors must not
    download the same pictures again."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend import main

    monkeypatch.setattr(main, "KEPT_CHECK_S", -1.0)  # look at the disk for every request
    (tmp_path / "index.html").write_text("<!doctype html>site")
    files = {"icon.png": b"\x89PNG" + os.urandom(3000), "map.webp": os.urandom(3000), "map.glb": b"glTF" + b"0123" * 4000}
    app = FastAPI()
    app.mount("/", main.SinglePageApp(directory=tmp_path, html=True))
    with TestClient(app) as client:
        for name, body in files.items():
            (tmp_path / name).write_bytes(body)
            first = client.get(f"/{name}")
            assert first.status_code == 200 and first.content == body
            assert ("content-encoding" in first.headers) == (name == "map.glb")  # pictures are compressed already
            os.utime(tmp_path / name, ns=(1, 1))  # the same file from another build
            assert client.get(f"/{name}", headers={"If-None-Match": first.headers["etag"]}).status_code == 304
            (tmp_path / name).write_bytes(body[:-1] + b"!")
            changed = client.get(f"/{name}", headers={"If-None-Match": first.headers["etag"]})
            assert changed.status_code == 200 and changed.content != body


def test_map_models_are_sent_with_brotli_and_addressed_by_their_content(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend import main
    from backend.api import matches

    monkeypatch.setattr(matches, "MODEL_DIRS", (tmp_path / "missing", tmp_path))
    monkeypatch.setattr(matches, "VERSION", "2099.01.01.1")  # an update of the site: the same model, the same address
    matches.model_url.cache_clear()
    model = b"glTF" + b"0123" * 4000
    (tmp_path / "surge.glb").write_bytes(model)
    (tmp_path / "surge.glb.br").write_bytes(b"made by the website build")
    url = matches.model_url("surge")
    assert url.startswith("/maps3d/surge.glb?v=") and "2099" not in url
    (tmp_path / "surge.glb").write_bytes(model + b"4")
    matches.model_url.cache_clear()
    assert matches.model_url("surge") != url
    assert matches.model_url("none") == "/maps3d/none.glb?v=2099.01.01.1"
    matches.model_url.cache_clear()
    (tmp_path / "index.html").write_text("<!doctype html>site")
    app = FastAPI()
    app.mount("/", main.SinglePageApp(directory=tmp_path, html=True))
    with TestClient(app) as client:
        for accept, expected, body in (("gzip, deflate, br, zstd", "br", b"made by the website build"), ("gzip", "gzip", None), ("identity", None, model + b"4")):
            with client.stream("GET", "/surge.glb", headers={"Accept-Encoding": accept}) as r:
                raw = b"".join(r.iter_raw())
            assert r.headers.get("content-encoding") == expected and r.headers["vary"] == "Accept-Encoding"
            assert body is None or raw == body


def test_gear_picks_use_the_by_player_index(tmp_path):
    with app_client(make_settings(tmp_path)) as client:
        with client.app.state.sessionmaker() as db:
            from sqlalchemy import text
            plan = " ".join(r[3] for r in db.execute(text(
                "EXPLAIN QUERY PLAN SELECT match_id, data FROM events WHERE type = 'loadout_change' AND player_id = 1 "
                "AND match_id IN (SELECT match_id FROM match_players WHERE player_id = 1) ORDER BY match_id, frame, id")))
    assert "ix_events_loadout_player" in plan
