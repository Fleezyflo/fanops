# tests/test_hashtag_page.py — Hashtags page: the names of each video and their numbers on Instagram.
# GET is network-inert. Ban list deleted (MOL-515). Mirrors test_studio_app.py's client fixture.
import json

import pytest
from fakes import FakeHost

pytest.importorskip("flask")  # the Studio web UI is an optional extra ([studio]); skip cleanly when Flask is absent

from fanops import hashtags as hashtags_mod
from fanops import persona_directives, persona_store
from fanops import personas as core
from fanops.config import Config
from fanops.hashtags import LIKES
from fanops.ledger import Ledger
from fanops.models import Source
from fanops.studio import views_hashtags


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


# ── ban list gone (MOL-515) ─────────────────────────────────────────────────────────────────────


def test_ban_api_and_config_paths_are_gone(tmp_path):
    for name in ("load_bans", "_strip_banned", "add_ban", "remove_ban"):
        assert not hasattr(hashtags_mod, name)
    cfg = Config(root=tmp_path)
    assert not hasattr(cfg, "hashtag_bans_path")
    assert not hasattr(cfg, "hashtag_bans_lock")


def test_ban_routes_and_studio_module_are_gone(tmp_path):
    cfg = Config(root=tmp_path)
    app = _client(cfg).application
    rules = {r.rule for r in app.url_map.iter_rules()}
    assert "/hashtags/ban/add" not in rules
    assert "/hashtags/ban/remove" not in rules
    import importlib.util

    assert importlib.util.find_spec("fanops.studio.hashtags") is None


AT = "2026-07-20T00:00:00+00:00"


def _store(path, table):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(table if isinstance(table, str) else json.dumps(table))


def test_the_page_lists_each_video_with_its_names_and_asks_nobody(tmp_path):
    cfg = Config(tmp_path, env={}, host=FakeHost())  # any request or program would end the test
    led = Ledger.load(cfg)
    for sid, title in (("s1", "ready vid"), ("s2", "silent vid"), ("s3", None)):
        led.add_source(Source(id=sid, source_path=f"/{sid}.mp4", title=title))
    led.save()
    names = [f"#t{i:02d}" for i in range(12)]
    rows = {"s1": {"catalog": names, "catalog_at": AT}, "s2": {"catalog": [], "catalog_at": AT}}
    _store(cfg.control / "tag_catalogue.json", {**rows, "s3": {"catalog_failed_at": AT}})
    page = views_hashtags.hashtags_page(cfg, led=led)
    assert [(v.title, v.at, v.tags) for v in page.videos] == [
        ("ready vid", AT, names),
        ("silent vid", AT, []),
        ("s3", None, []),
    ]
    r = _client(cfg).get("/hashtags")
    html = r.data.decode()
    assert r.status_code == 200 and "2 of 3 videos have their names" in html and "not yet" in html
    assert all(name in html for name in names)


def test_the_page_shows_the_most_liked_name_first(tmp_path):
    cfg = Config(root=tmp_path)
    known = {
        "#quiet": {"measured_at": AT},
        "#some": {"measured_at": AT, LIKES: 10.0},
        "#hot": {"measured_at": AT, LIKES: 900.0},
    }
    _store(cfg.hashtags_path, known)
    page = views_hashtags.hashtags_page(cfg, led=Ledger.load(cfg))
    assert [(n["tag"], n["likes"]) for n in page.numbers] == [("#hot", 900.0), ("#some", 10.0), ("#quiet", None)]
    html = _client(cfg).get("/hashtags").data.decode()
    assert "900 likes" in html and "no recent Reel" in html and "3 names measured" in html


@pytest.mark.parametrize("name", ["hashtags.json", "tag_catalogue.json"])
def test_a_torn_file_is_named_on_the_page(tmp_path, name):
    cfg = Config(root=tmp_path)
    _store(cfg.control / name, "NOT JSON {")
    r = _client(cfg).get("/hashtags")
    assert r.status_code == 200 and f"{name} invalid" in r.data.decode()
    assert "store_unreadable" in cfg.log_path.read_text()


def test_an_empty_root_has_an_empty_page(tmp_path):
    html = _client(Config(root=tmp_path)).get("/hashtags").data.decode()
    assert "No videos yet" in html and "no measurements yet" in html


def test_persona_facts_lead_tags_are_empty(tmp_path):
    """Caption hashtags are each post's tag_line three — persona_facts must not present corpus leads as the menu."""
    cfg = Config(root=tmp_path)
    pid = persona_store.add_persona(cfg, name="Hip", voice="va", niche=["hiphop"], id="pa")
    _store(cfg.hashtags_path, {"#globalwinner": {"measured_at": AT, LIKES: 9999.0}})
    per = core.Personas.load(cfg).get(pid)
    facts = persona_directives.persona_facts(cfg, per)
    assert facts["lead_tags"] == []
    html = _client(cfg).get("/personas").data.decode()
    assert "Lead:" not in html
    assert "corpus leads" not in html
    assert "Hashtags (" not in html
