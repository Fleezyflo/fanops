# tests/test_ig_graph_activity.py
# Instagram tag activity from Meta Graph Hashtag Search (Unit: ig-activity-graph-source). The tick remesure
# measures each due name through Graph first: the cached node id or one ig_hashtag_search, then ONE
# {hid}/top_media. Meta's quota hands the rest to Safari; a refused token (code 190) is logged, FAILs the
# doctor, and never appears anywhere. No network: Graph's transport is replaced.
import json
from datetime import datetime, timedelta, timezone

import requests

import fanops.ig_web_scrape as iws
import fanops.meta_graph as mg
from fanops import doctor
from fanops.config import Config
from fanops.hashtag_refresh import refresh_store_if_due
from fanops.hashtags import load_measurements
from fanops.ig_safari_shell import reset_safari_tick_slot
from fanops.tag_activity import Activity, recent_activity
from hashtag_scrape_fakes import _FakeClient

T0 = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
TOKEN = "-".join(("fake", "graph", "sentinel", "0123456789"))  # stands in for META_GRAPH_TOKEN; not a credential
FIELDS = "caption,like_count,comments_count,media_product_type,timestamp"
EXPIRED = "META_GRAPH_TOKEN expired — paste a new long-lived token into ~/FanOps/.env"


def _ts(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S+0000")


class _Resp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return self._body


def _graph(monkeypatch, *, top=None, search=None):
    """Replace Graph's transport. `search(q)` -> (status, body) for ig_hashtag_search; `top[hid]` -> the
    top_media `data` list. Returns the list of (path, params) Graph was asked for, token removed."""
    calls = []

    def get(url, params=None, timeout=None):
        params = dict(params or {})
        assert params.pop("access_token") == TOKEN
        path = url.split("/v", 1)[-1].split("/", 1)[-1]
        calls.append((path, params))
        if path == "ig_hashtag_search":
            return _Resp(*search(params["q"]))
        hid = path.split("/")[0]
        return _Resp(200, {"data": (top or {}).get(hid, [])})

    monkeypatch.setattr(mg, "_default_get", get)
    return calls


def _creds(monkeypatch):
    monkeypatch.setenv("META_GRAPH_TOKEN", TOKEN)
    monkeypatch.setenv("META_IG_USER_ID", "17841400000000000")


def _sidecar(cfg, names):
    p = cfg.control / "source_tag_locks.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps({"src_1": {"pile": list(names), "lock": list(names), "researched_at": "2026-12-01T00:00:00Z"}})
    )


def _logs(cfg, outcome):
    if not cfg.log_path.exists():
        return []
    return [r for r in (json.loads(ln) for ln in cfg.log_path.read_text().splitlines()) if r["outcome"] == outcome]


def test_graph_remesure_writes_the_most_liked_recent_reel(tmp_path, monkeypatch):
    """NEGATIVE CONTROL. The value is Meta's own like_count of the most-liked REELS item dated inside 7 days.
    A max over every item would read 9000 (an old Reel) or 5000 (a feed post); a hidden-likes item read as 0
    would move the stored like median from 2650 to 300. A cached node id spends no search; the play fields
    stay as history; one top_media call per name, with exactly the fields asked."""
    _creds(monkeypatch)
    cfg = Config(root=tmp_path)
    _sidecar(cfg, ["#alpha", "#beta"])
    old = (T0 - timedelta(days=10)).isoformat()
    cfg.hashtags_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.hashtags_path.write_text(
        json.dumps(
            {
                "#alpha": {
                    "graph_id": "h_alpha",
                    "measured_at": old,
                    "play_count": 40.0,
                    "media_count": 12345.0,
                    "current_top_reel_play_max_7d": 900.0,
                    "current_top_reel_play_max_7d_at": old,
                }
            }
        )
    )
    calls = _graph(
        monkeypatch,
        search=lambda q: (200, {"data": [{"id": f"h_{q}"}]}),
        top={
            "h_alpha": [
                {"media_product_type": "REELS", "like_count": 300, "timestamp": _ts(T0 - timedelta(days=1))},
                {"media_product_type": "REELS", "timestamp": _ts(T0 - timedelta(hours=2))},  # likes hidden
                {"media_product_type": "REELS", "like_count": 9000, "timestamp": _ts(T0 - timedelta(days=10))},
                {"media_product_type": "FEED", "like_count": 5000, "timestamp": _ts(T0 - timedelta(hours=1))},
                {"media_product_type": "REELS", "like_count": 120, "timestamp": _ts(T0 - timedelta(days=6))},
            ],
            "h_beta": [{"media_product_type": "REELS", "timestamp": _ts(T0)}],  # nothing shows likes
        },
    )
    out = refresh_store_if_due(cfg, now=T0)
    assert out["refreshed"] is True and out["measured"] == 1
    assert [p for p, _ in calls] == ["ig_hashtag_search", "h_beta/top_media", "h_alpha/top_media"]
    assert all(params["fields"] == FIELDS for p, params in calls if p.endswith("top_media"))
    m = load_measurements(cfg)
    rec = m["#alpha"]
    assert rec["current_top_reel_like_max_7d"] == 300.0
    assert rec["current_top_reel_like_max_7d_at"] == T0.isoformat()
    assert rec["like_count"] == 2650.0  # median of 120, 300, 5000, 9000
    assert (rec["play_count"], rec["current_top_reel_play_max_7d"], rec["media_count"]) == (40.0, 900.0, 12345.0)
    assert rec["current_top_reel_play_max_7d_at"] == old
    assert rec["measured_at"] == T0.isoformat()
    assert "#beta" not in m  # unmeasured, never a zero
    assert recent_activity("instagram", "#alpha", store={}, measurements=m, now=T0) == Activity(
        300.0, None, T0.isoformat()
    )


def test_graph_remesure_with_no_recent_reel_reads_no_recent_reel(tmp_path, monkeypatch):
    """No REELS item within 7 days: the record is measured (Meta's like median) and reads no_recent_reel."""
    _creds(monkeypatch)
    cfg = Config(root=tmp_path)
    _sidecar(cfg, ["#alpha"])
    _graph(
        monkeypatch,
        search=lambda q: (200, {"data": [{"id": "h_alpha"}]}),
        top={
            "h_alpha": [
                {"media_product_type": "FEED", "like_count": 80, "timestamp": _ts(T0)},
                {"media_product_type": "REELS", "like_count": 70, "timestamp": _ts(T0 - timedelta(days=8))},
            ]
        },
    )
    assert refresh_store_if_due(cfg, now=T0)["refreshed"] is True
    m = load_measurements(cfg)
    assert "current_top_reel_like_max_7d" not in m["#alpha"]
    assert recent_activity("instagram", "#alpha", store={}, measurements=m, now=T0) == Activity(
        None, "no_recent_reel", T0.isoformat()
    )


def test_graph_token_expired_logs_and_never_shows_the_token(tmp_path, monkeypatch):
    """NEGATIVE CONTROL. Code 190 (the live token "Session has expired on 20-Aug-26") stops Graph for the pass and
    logs scrape_outage reason=graph_token_expired at error with Meta's message. Meta can echo the token in its
    message: it appears in no log line and no file. Nothing about the refusal is stored, so the next pass with a
    token Meta accepts measures again."""
    _creds(monkeypatch)
    cfg = Config(root=tmp_path)
    _sidecar(cfg, ["#alpha"])
    refusal = {
        "error": {
            "code": 190,
            "error_subcode": 463,
            "type": "OAuthException",
            "message": f"Error validating access token {TOKEN}: Session has expired on 20-Aug-26.",
        }
    }
    _graph(monkeypatch, search=lambda q: (400, refusal))
    out = refresh_store_if_due(cfg, now=T0)
    assert out["refreshed"] is False
    outage = [r for r in _logs(cfg, "scrape_outage") if r.get("reason") == "graph_token_expired"]
    assert len(outage) == 1 and outage[0]["level"] == "error"
    assert "Session has expired on 20-Aug-26" in outage[0]["message"]
    assert not (cfg.control / "graph_token_refused.json").exists()
    for text in (cfg.log_path.read_text(), *(p.read_text() for p in cfg.control.glob("*.json"))):
        assert TOKEN not in text
    reset_safari_tick_slot()  # the operator pastes a new token
    _graph(
        monkeypatch,
        search=lambda q: (200, {"data": [{"id": "h_alpha"}]}),
        top={"h_alpha": [{"media_product_type": "REELS", "like_count": 40, "timestamp": _ts(T0)}]},
    )
    assert refresh_store_if_due(cfg, now=T0 + timedelta(minutes=10))["refreshed"] is True


def test_the_doctor_asks_meta_about_the_current_token(tmp_path, monkeypatch):
    """NEGATIVE CONTROL. The doctor row is Meta's answer about the CURRENT token, asked now with one GET /me (no
    hashtag quota), never a stored verdict: a refusal FAILs with Meta's words and never the token; the moment
    Meta accepts the token the row passes; an unreachable Meta WARNs; observe mode asks nothing."""
    _creds(monkeypatch)
    cfg = Config(root=tmp_path)
    asked = []
    refusal = {
        "error": {
            "code": 190,
            "error_subcode": 463,
            "type": "OAuthException",
            "message": f"Error validating access token {TOKEN}: Session has expired on 20-Aug-26.",
        }
    }

    def refuse(url, params=None, timeout=None):
        asked.append((url.rsplit("/", 1)[-1], params.get("access_token") == TOKEN))
        return _Resp(400, refusal)

    def accept(url, params=None, timeout=None):
        return _Resp(200, {"id": "1"})

    def unreachable(url, params=None, timeout=None):
        raise requests.exceptions.ConnectionError(f"Max retries exceeded with url: {url}?access_token={TOKEN}")

    row = doctor._instagram_graph_check(cfg, get=refuse)
    assert asked == [("me", True)]
    assert row["severity"] == "fail" and row["hint"].startswith(EXPIRED) and "Session has expired" in row["hint"]
    assert TOKEN not in json.dumps(row)
    assert doctor._instagram_graph_check(cfg, get=accept)["severity"] == "ok"
    row = doctor._instagram_graph_check(cfg, get=unreachable)
    assert row["severity"] == "warn" and TOKEN not in json.dumps(row)
    assert doctor._instagram_graph_check(cfg, get=refuse, probe_policy="observe") is None
    assert len(asked) == 1


def test_graph_transport_error_text_never_carries_the_token(tmp_path, monkeypatch):
    """requests puts the whole URL, access_token included, into a transport error's text."""
    _creds(monkeypatch)
    cfg = Config(root=tmp_path)

    def get(url, params=None, timeout=None):
        raise requests.exceptions.ConnectionError(f"Max retries exceeded with url: {url}?access_token={TOKEN}")

    try:
        mg.resolve_hashtag(cfg, "#alpha", get=get)
        raise AssertionError("expected GraphUnreachable")
    except mg.GraphUnreachable as e:
        assert TOKEN not in str(e) and e.__cause__ is None and "ConnectionError" in str(e)


def test_graph_quota_hands_the_remaining_names_to_the_safari_opener(tmp_path, monkeypatch):
    """NEGATIVE CONTROL. Meta's Hashtag Search quota (code 18 / 2207034: 30 unique hashtags per 7 days) stops
    Graph for the pass; the names it did not reach go to the Safari seat, not to the next pass."""
    _creds(monkeypatch)
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    cfg = Config(root=tmp_path)
    _sidecar(cfg, ["#alpha", "#beta"])
    quota = {"error": {"code": 18, "error_subcode": 2207034, "message": "quota"}}
    _graph(
        monkeypatch,
        search=lambda q: (200, {"data": [{"id": "h_alpha"}]}) if q == "alpha" else (400, quota),
        top={"h_alpha": [{"media_product_type": "REELS", "like_count": 50, "timestamp": _ts(T0)}]},
    )
    opened, clients = [], []

    def fake_open(_cfg, user=None, **_k):
        opened.append(user)
        c = _FakeClient({"#beta": 100.0})
        c._fanops_scrape_user = user
        clients.append(c)
        return c

    monkeypatch.setattr(iws, "open_web_session", fake_open)
    out = refresh_store_if_due(cfg, now=T0)
    assert out["refreshed"] is True and out["measured"] == 2
    assert opened == ["u"] and clients[0].media_calls == ["beta"]
    m = load_measurements(cfg)
    assert m["#alpha"]["current_top_reel_like_max_7d"] == 50.0 and m["#beta"]["like_count"] == 100.0
    assert [r["reason"] for r in _logs(cfg, "graph_quota")] == ["graph_quota_exhausted"]


def test_graph_runs_while_every_safari_seat_is_frozen(tmp_path, monkeypatch):
    """A Safari freeze (here endpoint_gone on the only account) is not a reason to skip Meta Graph."""
    from fanops.hashtag_scrape_policy import _persist_cooldown

    _creds(monkeypatch)
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    cfg = Config(root=tmp_path)
    _sidecar(cfg, ["#alpha"])
    _persist_cooldown(cfg, T0, reason="endpoint_gone", user="u")
    _graph(
        monkeypatch,
        search=lambda q: (200, {"data": [{"id": "h_alpha"}]}),
        top={"h_alpha": [{"media_product_type": "REELS", "like_count": 40, "timestamp": _ts(T0)}]},
    )
    assert refresh_store_if_due(cfg, now=T0)["refreshed"] is True
    assert load_measurements(cfg)["#alpha"]["current_top_reel_like_max_7d"] == 40.0


def test_doctor_graph_row_warns_without_credentials_and_is_na_without_any_instagram_source(tmp_path, monkeypatch):
    cfg = Config(root=tmp_path)
    assert doctor._instagram_graph_check(cfg) is None
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    row = doctor._instagram_graph_check(Config(root=tmp_path))
    assert row["severity"] == "warn" and "META_GRAPH_TOKEN and META_IG_USER_ID unset" in row["hint"]


def test_graph_never_sends_a_keyword_records_name_as_a_node_id(tmp_path, monkeypatch):
    """NEGATIVE CONTROL (Unit: ig-activity-keyword-source). The Safari keyword search serves no tag id, so a record
    it wrote carries the tag's own name as `graph_id`. Sent to Graph as a node id, `#alpha/top_media` is refused
    and the name never measures; Graph resolves it with one search instead. A real node id is still reused."""
    _creds(monkeypatch)
    cfg = Config(root=tmp_path)
    _sidecar(cfg, ["#alpha", "#beta"])
    old = (T0 - timedelta(days=10)).isoformat()
    cfg.hashtags_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.hashtags_path.write_text(
        json.dumps(
            {
                "#alpha": {"graph_id": "#alpha", "measured_at": old, "like_count": 5.0},
                "#beta": {"graph_id": "h_beta", "measured_at": old, "like_count": 5.0},
            }
        )
    )
    calls = _graph(
        monkeypatch,
        search=lambda q: (200, {"data": [{"id": f"h_{q}"}]}),
        top={
            "h_alpha": [{"media_product_type": "REELS", "like_count": 300, "timestamp": _ts(T0 - timedelta(days=1))}],
            "h_beta": [{"media_product_type": "REELS", "like_count": 40, "timestamp": _ts(T0 - timedelta(days=1))}],
        },
    )
    assert refresh_store_if_due(cfg, now=T0)["refreshed"] is True
    paths = [p for p, _ in calls]
    assert not any(p.startswith("#") for p in paths)
    assert [params["q"] for p, params in calls if p == "ig_hashtag_search"] == ["alpha"]
    assert "h_alpha/top_media" in paths and "h_beta/top_media" in paths
    m = load_measurements(cfg)
    assert m["#alpha"]["graph_id"] == "h_alpha" and m["#alpha"]["current_top_reel_like_max_7d"] == 300.0
    assert m["#beta"]["current_top_reel_like_max_7d"] == 40.0
