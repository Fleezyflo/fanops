"""`fanops restore <copy>`: the ledger as it was when the copy was made."""

from fanops.cli import main
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Clip, ClipState, Moment, Source, SourceState


def test_restore_brings_a_retired_video_back(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cfg = Config(root=tmp_path)
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="src_x", source_path="/x.mp4", state=SourceState.catalogued))
        led.add_moment(Moment(id="m0", parent_id="src_x", content_token="t", start=0, end=2, reason="a"))
        led.add_clip(Clip(id="c0", parent_id="m0", path="/c0.mp4", state=ClipState.rendered))
    assert main(["retire-source", "src_x", "--i-understand-this-deletes-unshipped-media"]) == 0
    (snap,) = cfg.control.glob("ledger.snapshot.*.sqlite")
    assert Ledger.load(cfg).clips == {}
    assert main(["restore", str(snap)]) == 0
    back = Ledger.load(cfg)
    assert back.sources["src_x"].state is SourceState.catalogued and "c0" in back.clips
    assert '"outcome":"restored"' in capsys.readouterr().err  # the log line


def test_restore_missing_snapshot_exits_2_clean(tmp_path, monkeypatch, capsys):
    """A mistyped path ends in one line and exit 2, not in a traceback."""
    monkeypatch.chdir(tmp_path)
    Ledger.load(Config(root=tmp_path)).save()
    assert main(["restore", str(tmp_path / "00_control" / "ledger.snapshot.nope.sqlite")]) == 2
    assert "snapshot" in capsys.readouterr().err.lower()
