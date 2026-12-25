"""U3: throttled per-handle follower snapshot — off the Studio render path, called from fanops run. Zernio holds the
counts for every channel connected there (Instagram, TikTok): docs/design/zernio-switchover.md."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.controlio import write_json_atomic
from fanops.errors import CONTROL_FILE_ERRORS
from fanops.log import get_logger
from fanops.post.zernio import ZERNIO_ERRORS


def refresh_account_stats_if_due(cfg: Config, *, max_age_s: int = 43200) -> dict:
    """Refresh account_stats.json at most once per max_age_s (default 12h): {handle: {followers, fetched_at}}, the
    followers being the sum over the handle's channels connected in Zernio (one GET /accounts call). A handle Zernio
    does not hold keeps its last snapshot. FAIL-OPEN: never raises."""
    try:
        p = cfg.account_stats_path
        if p.exists() and (time.time() - p.stat().st_mtime) < max_age_s:
            return {"refreshed": False, "reason": "fresh"}
        if not cfg.backend_has_creds("zernio"):
            return {"refreshed": False, "reason": "no ZERNIO_API_KEY"}
        store: dict = {}
        if p.exists():
            try:
                raw = json.loads(p.read_text())
                store = raw if isinstance(raw, dict) else {}
            except (OSError, ValueError) as exc:
                get_logger(cfg)("account_stats", "-", "read_error", err=str(exc)[:120])
                store = {}
        from fanops.post.zernio import zernio_account_followers

        followers = zernio_account_followers(cfg)
        now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        updated = 0
        for a in Accounts.load(cfg).active():
            counts = [followers[i] for i in dict.fromkeys(a.integrations.values()) if i in followers]
            if counts:
                store[a.handle] = {"followers": sum(counts), "fetched_at": now}
                updated += 1
        cfg.account_stats_path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(cfg.account_stats_path, store)
        get_logger(cfg)("account_stats", "-", "refreshed", updated=updated, total=len(store))
        return {"refreshed": True, "updated": updated, "total": len(store)}
    except (*CONTROL_FILE_ERRORS, *ZERNIO_ERRORS, TypeError, ValueError) as exc:
        get_logger(cfg)("account_stats", "-", "refresh_error", err=str(exc)[:120])
        return {"refreshed": False, "reason": f"error: {str(exc)[:120]}"}
