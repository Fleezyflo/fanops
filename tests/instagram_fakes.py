"""Instagram as this Mac reaches it: Safari behind `osascript`, and Meta's Hashtag Search behind HTTP. No network."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from functools import partial
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlsplit

GRAPH = "https://graph.facebook.com/v21.0"
TOKEN = "-".join(("fake", "graph", "token", "0123456789"))  # stands in for META_GRAPH_TOKEN; not a credential
USER_ID = "17841400000000000"
HOME = "https://www.instagram.com/"


def item(likes: int | None, at: datetime, *, kind: str = "clips", hidden: bool = False) -> dict:
    """One item of a search, in the shape Instagram's own page received on 20 December 2026. `clips` is a Reel."""
    return {
        "pk": "1",
        "code": "x",
        "product_type": kind,
        "taken_at": int(at.timestamp()),
        "like_count": likes,
        "like_and_view_counts_disabled": hidden,
        "view_count": None,
        "comment_count": 3,
        "caption": {"text": "#hiphop #rap"},
    }


def answered(body: object, *, status: int = 200, url: str = HOME + "api/graphql") -> str:
    """One answer as the page's recorder keeps it. `body` is a page when it is text, else it is sent as JSON."""
    return json.dumps({"status": status, "url": url, "text": body if isinstance(body, str) else json.dumps(body)})


def found(*items: dict) -> str:
    """Instagram's answer to a search that found `items`."""
    grid = {"node": {"__typename": "XDTTopSerpMediaGridUnit", "items": list(items)}}
    return answered({"data": {"xdt_fbsearch__top_serp_graphql": {"edges": [grid], "page_info": {}}}})


class Safari:
    """Answers `osascript` as Safari does: one window for each profile, and in its Instagram tab Instagram's own page. A
    search finds what `answers` holds under its name: an answer, or a list of them to read one after the other, where ""
    is none yet; under "request" it holds the answer to a request of the web API. `windows` holds the address each
    profile stands on; a closed window is missing. A page that was just loaded is there after `slow` looks at it, and
    whatever ran in it before that is gone."""

    def __init__(self, *logins: str, answers: Mapping[str, Any]) -> None:
        self.windows = dict.fromkeys(logins, HOME)
        self.answers = dict(answers)
        self.searched: list[tuple[str, str]] = []  # (login, name), in order
        self.done: list[tuple[str, str]] = []  # ("opened" or "loaded", login): windows opened, tabs sent to Instagram
        self.refuses: str | None = None  # what Safari says when it runs no JavaScript
        self.menu_refuses: str | None = None  # what System Events says when it may not click Safari's menu
        self.slow = 0
        self.loading: dict[str, int] = {}
        self.deaf: set[str] = set()  # logins whose page is there and sends no search
        self.scripts: list[str] = []  # the JavaScript that ran in a tab
        self.said: list[str] = []  # every AppleScript

    def __call__(self, argv: Sequence[str], *, input: str, **_: object) -> str | subprocess.CompletedProcess[str]:
        self.said.append(input)
        assert 'if wn starts with (prefix & " —")' in input  # only ever this login's own window
        if "do JavaScript" in input:
            js, login = argv[2:4]
            if self.refuses is not None:
                return subprocess.CompletedProcess(argv, 1, "", self.refuses)
            if "instagram.com" not in self.windows.get(login, ""):
                return subprocess.CompletedProcess(argv, 1, "", "execution error: no instagram tab (-2700)")
            self.scripts.append(js)
            return self._page(login, js)
        login = argv[2]
        if "System Events" in input:
            if login not in self.windows:
                if self.menu_refuses is not None:
                    return subprocess.CompletedProcess(argv, 1, "", self.menu_refuses)
                self.done.append(("opened", login))
                self.windows[login] = "favorites://"
            return "opened"
        spares_a_live_tab = re.search(r'contains "instagram.com" then\s+return', input.split("set URL")[0])
        if login in self.windows and not (spares_a_live_tab and "instagram.com" in self.windows[login]):
            self.done.append(("loaded", login))
            self.windows[login] = HOME
            self.loading[login] = self.slow
        return "set"

    def _page(self, login: str, js: str) -> str:
        opens, reads = "history.pushState" in js, "window.__fkw&&" in js
        if self.loading.get(login):
            self.loading[login] -= "document.readyState" in js
            return "ok" if opens else ""
        if "document.readyState" in js:
            return "ready"
        if login in self.deaf and (opens or reads):
            return "ok" if opens else ""
        if opens:
            self.searched.append((login, json.loads(js.split("delete window.__fkw[", 1)[1].split("];", 1)[0])))
            return "ok"
        if reads:
            answer = self.answers[json.loads(js.split("window.__fkw[", 1)[1].split("];", 1)[0])]
            return (answer.pop(0) if isinstance(answer, list) else answer) or "{}"  # sent, and no answer yet
        if "new XMLHttpRequest" in js:
            return self.answers["request"]
        return "login" if "accounts/login" in self.windows[login] else "ok"


class Meta:
    """Meta's Hashtag Search for one Instagram login. It answers for 30 different names in seven days (`counted`, a name
    and its id) and refuses the next one. `likes` holds what the top Reel under each name has; `asked` every request.
    Until 16 February 2027 its list holds photos and carousels alone: `reels=False`."""

    env: ClassVar = {"META_GRAPH_TOKEN": TOKEN, "META_IG_USER_ID": USER_ID}

    def __init__(
        self, likes: Mapping[str, int], *, now: datetime, counted: Iterable[str] = (), reels: bool = True
    ) -> None:
        self.likes, self.now, self.reels = dict(likes), now, reels
        self.counted = {name: self._id(name) for name in counted}
        self.asked: list[str] = []
        self.refusal: tuple[int, dict] | None = None  # what Meta says to every request, once set

    @staticmethod
    def _id(name: str) -> str:
        return "h_" + name.lstrip("#")

    @property
    def http(self) -> dict[tuple[str, str], Any]:
        tops = {("GET", f"{GRAPH}/{self._id(n)}/top_media"): partial(self._say, self._top, n) for n in self.likes}
        return {
            ("GET", f"{GRAPH}/{USER_ID}/recently_searched_hashtags"): partial(self._say, self._recent, ""),
            ("GET", f"{GRAPH}/ig_hashtag_search"): partial(self._say, self._search, ""),
            ("GET", f"{GRAPH}/me"): partial(self._say, lambda *_: (200, {"id": "1"}), ""),
            **tops,
        }

    def _say(self, answer: Any, name: str, request: Any) -> tuple[int, dict]:
        address = urlsplit(request.url)
        query = {k: v[0] for k, v in parse_qs(address.query).items()}
        assert query.pop("access_token") == TOKEN
        self.asked.append(address.path.removeprefix("/v21.0/"))
        return self.refusal or answer(name, query)

    def _recent(self, _name: str, query: dict) -> tuple[int, dict]:
        fields = query["fields"].split(",")
        rows = [{"id": hid, "name": name.lstrip("#")} for name, hid in self.counted.items()]
        return 200, {"data": [{k: v for k, v in row.items() if k in fields} for row in rows], "paging": {"cursors": {}}}

    def _search(self, _name: str, query: dict) -> tuple[int, dict]:
        name = "#" + query["q"]
        return self._count(name) or (200, {"data": [{"id": self._id(name)}] if name in self.likes else []})

    def _top(self, name: str, query: dict) -> tuple[int, dict]:
        assert query["user_id"] == USER_ID
        at = (self.now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S+0000")
        reel = {"media_product_type": "REELS", "like_count": self.likes[name], "timestamp": at, "id": "1"}
        photo = {"media_product_type": "FEED", "like_count": 999999, "timestamp": at, "id": "2"}
        return self._count(name) or (200, {"data": [photo, reel] if self.reels else [photo]})

    def _count(self, name: str) -> tuple[int, dict] | None:
        if name not in self.counted and len(self.counted) >= 30:
            return 400, {"error": {"code": 18, "error_subcode": 2207034, "type": "OAuthException", "message": "quota"}}
        self.counted.setdefault(name, self._id(name))
        return None
