"""The Go Live page: per channel one sentence and at most one button, the Zernio key, the pump, and the switch that turns
publishing on. Zernio is the server of the `zernio` fixture; the pages are asked for as a browser does."""

import json
import re

import pytest

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.health import Severity
from fanops.pipeline_run import paused
from fanops.studio import golive, views_golive
from fanops.studio.app import create_app
from tests.fakes import FakeHost
from tests.youtube_fakes import grant

ON_ZERNIO = {"id": "ig_1", "username": "Fan.Page", "platform": "instagram"}


def _cfg(tmp_path, zernio, *accounts: dict, **env) -> Config:
    cfg = Config(tmp_path, env=zernio.env | {"FANOPS_LIVE": "0"} | env, host=FakeHost())
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(json.dumps({"accounts": list(accounts)}))
    return cfg


def _account(handle="a", platform="instagram", *, connected=True, **row) -> dict:
    way = {"integrations": {platform: "id_1"}, "backends": {platform: "zernio"}} if connected else {}
    return {"handle": handle, "account_id": "", "platforms": [platform], "status": "active", "persona": "p"} | way | row


def _page(cfg: Config, path="/golive", **form) -> str:
    client = create_app(cfg).test_client()
    answer = client.post(path, data=form) if form or path != "/golive" else client.get(path)
    assert answer.status_code == 200
    return answer.get_data(as_text=True)


def _channels(page: str) -> dict[str, tuple[str, list[str]]]:
    """Each channel on the page: its sentence, and the buttons beside it."""
    return {
        channel: (re.findall(r"<td>(.*?)</td>", row, re.S)[1], re.findall(r"<(?:button|a) [^>]*>(.*?)</", row))
        for channel, row in re.findall(r'<tr data-channel="([^"]+)">(.*?)</tr>', page, re.S)
    }


def _zernio_holds(zernio, *channels: dict) -> None:
    zernio.answers["GET /accounts"] = 200, {"data": list(channels), "pagination": {"hasMore": False}}


# ---- the channels ----


def test_each_channel_has_one_next_step(tmp_path, zernio):
    """From a channel that nobody knows to one that is on, and back: at each stage one sentence and its one button."""
    cfg = _cfg(tmp_path, zernio)
    _zernio_holds(zernio, ON_ZERNIO)
    page = _page(cfg)
    assert _channels(page) == {} and ">Discover</button>" in page

    page = _page(cfg, "/golive/discover")
    said, buttons = _channels(page)["fanpage/instagram"]
    assert said.startswith("Connected in Zernio, and not in FanOps yet.") and buttons == ["Adopt"]

    form = dict(re.findall(r'name="(provider|id|platform|confirm|handle)" value="([^"]+)"', page))
    page = _page(cfg, "/golive/adopt", **form)
    said, buttons = _channels(page)["fanpage/instagram"]
    assert said.startswith("It has no persona") and buttons == ["Personas"]

    raw = json.loads(cfg.accounts_path.read_text())
    raw["accounts"][0]["persona"] = "The archivist."
    cfg.accounts_path.write_text(json.dumps(raw))
    assert _channels(_page(cfg))["fanpage/instagram"] == ("Ready. Publishing is off for every channel.", ["Go live"])

    page = _page(cfg, "/golive/live", confirm="1")
    assert "● LIVE" in page and _channels(page)["fanpage/instagram"][1] == ["Rest"]
    assert _channels(_page(cfg, "/golive/account/demote", handle="fanpage"))["fanpage/instagram"][1] == ["Promote"]
    assert _channels(_page(cfg, "/golive/account/promote", handle="fanpage"))["fanpage/instagram"][1] == ["Rest"]
    log = [json.loads(line) for line in cfg.log_path.read_text().splitlines()]
    assert [(r["unit_id"], r["outcome"]) for r in log if r["stage"] == "golive"] == [
        ("fanpage/instagram", "adopted"),
        ("-", "live"),
    ]


@pytest.mark.parametrize(
    ("row", "env", "said", "buttons"),
    [
        (_account(connected=False), {}, "Not connected: connect the account in Zernio", ["Discover"]),
        (_account(connected=False), {"ZERNIO_API_KEY": ""}, "Zernio has no key yet", []),
        (_account(backends={}), {}, "Not connected", ["Discover"]),  # an id alone publishes nothing
        (_account(platform="youtube", connected=False), {}, "run `fanops youtube connect a`", []),
        (_account(status="retired"), {}, "Retired.", []),
        (_account(), {"FANOPS_LIVE": "ture"}, "Ready. Publishing is off", ["Go live"]),  # a typo publishes nothing
    ],
    ids=["not connected", "no key", "id without provider", "youtube", "retired", "typo in the switch"],
)
def test_a_channel_that_does_not_publish_says_what_to_do(tmp_path, zernio, row, env, said, buttons):
    [(sentence, found)] = _channels(_page(_cfg(tmp_path, zernio, row, **env))).values()
    assert said in sentence and found == buttons


def test_a_youtube_channel_needs_no_zernio_key(tmp_path, zernio):
    way = {"integrations": {"youtube": "UC1"}, "backends": {"youtube": "youtube"}}
    cfg = _cfg(tmp_path, zernio, _account(platform="youtube", connected=False, **way), ZERNIO_API_KEY="")
    grant(cfg, "UC1")
    assert _channels(_page(cfg))["a/youtube"][1] == ["Go live"]


def test_a_paused_channel_says_so(tmp_path, zernio):
    cfg = _cfg(tmp_path, zernio, _account(), FANOPS_LIVE="1")
    page = _page(cfg, "/golive/pause", on="1")
    assert paused(cfg) and "● PAUSED" in page and "while everything is paused" in _channels(page)["a/instagram"][0]
    page = _page(cfg, "/golive/pause", on="")
    assert not paused(cfg) and "● PAUSED" not in page


def test_an_account_connected_anew_in_zernio_is_adopted_again(tmp_path, zernio):
    """Connecting an account again gives it another id there, and the old one publishes nothing any more."""
    cfg = _cfg(tmp_path, zernio, _account("fanpage"), FANOPS_LIVE="1")
    _zernio_holds(zernio, ON_ZERNIO)
    page = _page(cfg, "/golive/discover")
    assert _channels(page)["fanpage/instagram"][1] == ["Adopt"]
    assert 'type="hidden" name="handle" value="fanpage"' in page  # it is this account, so its handle stays
    _page(cfg, "/golive/adopt", provider="zernio", id="ig_1", platform="instagram", handle="fanpage", confirm="1")
    assert Accounts.load(cfg).accounts[0].integrations == {"instagram": "ig_1"}


def test_the_other_channels_stay_when_one_is_adopted(tmp_path, zernio):
    cfg = _cfg(tmp_path, zernio)
    _zernio_holds(zernio, ON_ZERNIO, {"id": "tk_9", "username": "second", "platform": "tiktok"})
    page = _page(cfg, "/golive/adopt", provider="zernio", id="ig_1", platform="instagram", handle="fan", confirm="1")
    assert "✓ fan/instagram is adopted" in page
    assert {channel: buttons for channel, (_, buttons) in _channels(page).items()} == {
        "fan/instagram": ["Personas"],
        "second/tiktok": ["Adopt"],
    }


# ---- the Zernio key ----


def test_a_new_key_is_tried_and_then_stored(tmp_path, zernio):
    cfg = _cfg(tmp_path, zernio)
    (tmp_path / ".env").write_text("ZERNIO_API_KEY=old\nFANOPS_LIVE=0\n")
    page = _page(cfg, "/golive/zernio-config", key="sk_new")
    assert "✓ Zernio took the new key" in page and "sk_new" not in page
    assert cfg.host.http.sent[0].headers["Authorization"] == "Bearer sk_new"
    assert cfg.host.secrets == {"ZERNIO_API_KEY": "sk_new"} and cfg.zernio_api_key == "sk_new"
    assert (tmp_path / ".env").read_text() == "FANOPS_LIVE=0\n"  # no copy in plain text


@pytest.mark.parametrize(
    ("status", "said"),
    [(401, "check ZERNIO_API_KEY"), (503, "Zernio could not be reached")],
    ids=["refused", "no answer"],
)
def test_a_refused_new_key_keeps_the_old_one(tmp_path, zernio, status, said):
    zernio.answers["GET /accounts"] = status, {"error": {"code": "", "message": "denied sk_new"}}
    cfg = _cfg(tmp_path, zernio)
    cfg.host.secrets["ZERNIO_API_KEY"] = "sk_old"
    page = _page(cfg, "/golive/zernio-config", key="sk_new")
    assert "This key was not stored" in page and said in page
    assert not any(secret in page for secret in ("sk_new", "sk_old", "denied"))
    assert cfg.host.secrets == {"ZERNIO_API_KEY": "sk_old"} and cfg.zernio_api_key == "sk_old"


def test_a_blank_key_asks_nobody(tmp_path, zernio):
    cfg = _cfg(tmp_path, zernio)
    assert "enter your Zernio API key" in _page(cfg, "/golive/zernio-config", key=" ") and zernio.asked == []


# ---- the page itself ----


def test_the_page_opens_without_asking_any_service(tmp_path, zernio):
    """Zernio, Meta and the claude CLI may take half a minute to answer. Neither the page nor one of its buttons waits
    for them: the readiness rows load themselves afterwards."""
    cfg = _cfg(tmp_path, zernio, _account(), META_GRAPH_TOKEN="t", META_IG_USER_ID="1")
    for page in (_page(cfg), _page(cfg, "/golive/pause", on="")):
        assert 'hx-get="/golive/readiness"' in page and 'hx-get="/golive/health"' in page
    assert cfg.host.http.sent == [] and not any(argv[0].endswith("claude") for argv in cfg.host.ran)


def test_no_key_is_ever_on_the_page(tmp_path, zernio):
    cfg = _cfg(tmp_path, zernio, ZERNIO_API_KEY="TOPSECRET")
    assert "TOPSECRET" not in _page(cfg) + create_app(cfg).test_client().get("/golive/readiness").get_data(as_text=True)
    assert "TOPSECRET" not in repr(views_golive.golive_status(cfg)) and "✓ stored" in _page(cfg)


def test_a_key_written_into_the_env_file_shows_without_a_restart(tmp_path):
    cfg = Config(tmp_path, env={}, host=FakeHost())
    client = create_app(cfg).test_client()
    assert "○ none yet" in client.get("/golive").get_data(as_text=True)
    (tmp_path / ".env").write_text("ZERNIO_API_KEY=zk\n")
    assert "✓ stored" in client.get("/golive").get_data(as_text=True)


def test_an_accounts_file_that_cannot_be_read_is_a_row_and_not_a_crash(tmp_path, zernio):
    cfg = _cfg(tmp_path, zernio)
    cfg.accounts_path.write_text("{ not json")
    assert _channels(_page(cfg)) == {}
    assert "✗ accounts.json valid" in create_app(cfg).test_client().get("/golive/readiness").get_data(as_text=True)
    for action in (golive.demote_account, golive.promote_account):
        answer = action(cfg, "a")
        assert not answer.ok and "a" in answer.error


def test_a_pump_that_launchd_does_not_have_names_the_command(tmp_path, zernio):
    assert "<code>fanops daemon install</code>" in _page(_cfg(tmp_path, zernio))


def test_readiness_shows_the_health_report(tmp_path, zernio):
    body = create_app(_cfg(tmp_path, zernio)).test_client().get("/golive/readiness").get_data(as_text=True)
    assert "✓ zernio" in body and "publishing: " in body


def test_readiness_shows_each_row_by_its_severity_with_its_hint(tmp_path):
    from flask import render_template

    rows = [(severity, f"{severity} row", "" if severity == "ok" else f"{severity} hint") for severity in Severity]
    with create_app(Config(tmp_path, env={}, host=FakeHost())).test_request_context():
        body = render_template("_golive_readiness.html", rows=rows, notes=["a note"])
    for mark, severity in ("⚠", "warn"), ("✗", "fail"), ("✗", "unknown"), ("✓", "info"):
        assert f'{mark} {severity} row — <span class="muted">{severity} hint</span>' in body
    assert "✓ ok row</li>" in body and "a note" in body


# ---- the switch ----


@pytest.mark.parametrize("confirm", ["", "false"])
def test_only_a_yes_turns_publishing_on(tmp_path, zernio, confirm):
    cfg = _cfg(tmp_path, zernio, _account())
    assert "confirm it" in _page(cfg, "/golive/live", confirm=confirm) and not cfg.is_live


def test_publishing_that_was_turned_on_stays_on_after_a_restart(tmp_path, zernio):
    cfg = _cfg(tmp_path, zernio, _account())
    _page(cfg, "/golive/live", confirm="1")
    again = Config(tmp_path, env={}, host=FakeHost())
    again.read_env_file()
    assert cfg.is_live and again.is_live
