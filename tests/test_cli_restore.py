"""`fanops restore <copy>`: the ledger as it was when the copy was made."""

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, Source, SourceState
from tests.conftest import run_cli


def test_restore_brings_a_retired_video_back(tmp_path, monkeypatch, capsys):
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_x", source_path="/x.mp4", state=SourceState.catalogued))
        led.add_moment(Moment(id="m0", parent_id="src_x", content_token="t", start=0, end=2, reason="a"))
        led.add_clip(Clip(id="c0", parent_id="m0", path="/c0.mp4", state=ClipState.rendered))
    assert run_cli(cfg, "retire-source", "src_x", "--i-understand-this-deletes-unshipped-media") == 0
    (snap,) = cfg.control.glob("ledger.snapshot.*.sqlite")
    assert Ledger.load(cfg).clips == {}
    assert run_cli(cfg, "restore", str(snap)) == 0
    back = Ledger.load(cfg)
    assert back.sources["src_x"].state is SourceState.catalogued and "c0" in back.clips
    assert '"outcome":"restored"' in capsys.readouterr().err  # the log line


def test_restore_missing_snapshot_exits_2_clean(tmp_path, monkeypatch, capsys):
    """A mistyped path ends in one line and exit 2, not in a traceback."""
    Ledger.load(Config(root=tmp_path)).save()
    assert run_cli(Config(tmp_path), "restore", str(tmp_path / "00_control" / "ledger.snapshot.nope.sqlite")) == 2
    assert "snapshot" in capsys.readouterr().err.lower()
