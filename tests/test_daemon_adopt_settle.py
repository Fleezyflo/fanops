# tests/test_daemon_adopt_settle.py
# The code-drift storm guard must outlast the keeper's own cadence, or every fire re-kickstarts a pump that
# has not yet reported its SHA.
#
# It waited on KEEPER_POLL_INTERVAL_S (120s) — but the keeper FIRES every 120s, so a pump's age is always
# >= 120s at the next fire and a kickstart went through every single cycle. The pump then stamped its running
# SHA only into the heartbeat, when a PASS completed (default 600s), so it was SIGTERM'd long before it could
# clear the mismatch. Result: a permanent 120s restart loop in which no pass ever finished. (Since 2026-12-19
# the pump attests its SHA at the top of every tick — daemon._pump_code — seconds after it starts.)
#
# This never fired historically only because `_pump_pid_age_s` always returned None (BSD ps has no `etimes`),
# so the guard skipped for the wrong reason and masked the off-by-one. Fixing the ps keyword exposed it —
# observed live 2026-07-16: pids 49425 -> 51695 -> 52493 -> 52886 -> 53266 in ~8 minutes, last_exit -15,
# heartbeat SHA frozen the whole time.
from fanops.config import Config
from fanops.daemon import _adopt_settle_s
from fanops.daemon_siblings import KEEPER_POLL_INTERVAL_S


def test_settle_exceeds_the_keeper_poll_interval(tmp_path):
    # THE regression: if settle <= the keeper's own cadence, every fire re-kickstarts. Storm by construction.
    cfg = Config(root=tmp_path)
    assert _adopt_settle_s(cfg) > KEEPER_POLL_INTERVAL_S


def test_settle_covers_a_full_pass_plus_a_keeper_tick(tmp_path):
    # One pass interval + a keeper tick: a pump that never attests is adopted only after it, and disk never
    # moves under a younger pump (_fast_forward_checkout waits the same window).
    cfg = Config(root=tmp_path)
    assert _adopt_settle_s(cfg) == 600 + KEEPER_POLL_INTERVAL_S      # no plist installed -> default interval


def test_settle_tracks_the_installed_interval(tmp_path, monkeypatch):
    from fanops import daemon
    cfg = Config(root=tmp_path)
    monkeypatch.setattr(daemon, "installed_interval", lambda c: 1800)
    assert daemon._adopt_settle_s(cfg) == 1800 + KEEPER_POLL_INTERVAL_S


def test_settle_survives_an_unreadable_interval(tmp_path, monkeypatch):
    from fanops import daemon
    cfg = Config(root=tmp_path)
    monkeypatch.setattr(daemon, "installed_interval", lambda c: None)
    assert daemon._adopt_settle_s(cfg) == 600 + KEEPER_POLL_INTERVAL_S   # falls back, never 0 (0 = storm)
