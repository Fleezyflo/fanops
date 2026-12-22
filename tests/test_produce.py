# tests/test_produce.py — errored source warming via infer_resume_stage
import json
from pathlib import Path

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Moment, MomentState, Source, SourceState
from fanops.produce import _produce_one
from tests.fixtures.speech_segments import LOW_LOGPROB, talk_seg


def test_produce_warms_errored_source_with_warm_transcript(tmp_path, mocker):
    cfg = Config(root=tmp_path)
    path = str(tmp_path / "vid.mp4")
    Path(path).write_bytes(b"V")
    (cfg.agent_io / "transcripts").mkdir(parents=True)
    (cfg.agent_io / "transcripts" / "vid.json").write_text(
        json.dumps({"language": "en", "segments": [talk_seg("warm", start=0, end=1)]})
    )
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(id="s1", source_path=path, state=SourceState.error, error_reason="TimeoutExpired: ffmpeg hung")
        )
    sig_calls = []

    def fake(cmd, **kw):
        joined = " ".join(cmd)
        sig_calls.append(joined)
        if cmd[0] == "ffmpeg" and "null" in cmd:

            class R:
                returncode = 0
                stdout = ""
                stderr = (
                    "silence_end: 16.0 | silence_duration: 1.0"
                    if "silencedetect" in joined
                    else "[scdet @ 0x] lavfi.scd.score: 28.0, lavfi.scd.time: 16.0"
                )

            return R()

        class R:
            returncode = 0
            stderr = ""
            stdout = ""

        return R()

    mocker.patch("fanops.signals.subprocess.run", side_effect=fake)
    logs = []
    _produce_one(cfg, "s1", set(), log=lambda *a, **k: logs.append((a, k)))
    assert any("warm_resume" in str(x) for x in logs)
    assert (cfg.agent_io / "signals" / "s1.json").exists()
    assert sig_calls, "signals ffmpeg should run to warm sidecar"


def test_produce_one_returns_error_when_whisper_fails(tmp_path, mocker):
    cfg = Config(root=tmp_path)
    path = str(tmp_path / "vid.mp4")
    Path(path).write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_source(Source(id="s1", source_path=path, state=SourceState.catalogued))

    def fake_whisper(cmd, **kw):
        class R:
            returncode = 1
            stderr = "boom"
            stdout = ""

        return R()

    mocker.patch("subprocess.run", side_effect=fake_whisper)
    res = _produce_one(cfg, "s1", set(), log=lambda *a, **k: None)
    assert res.error_reason
    assert Ledger.load(cfg).sources["s1"].state is SourceState.catalogued


def test_produce_retries_asr_when_hook_windows_lack_speech(tmp_path, monkeypatch, mocker):
    monkeypatch.delenv("FANOPS_ISOLATE_VOCALS", raising=False)
    cfg = Config(root=tmp_path)
    src_path = cfg.sources / "src_1.mp4"
    src_path.parent.mkdir(parents=True, exist_ok=True)
    src_path.write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(
                id="src_1",
                source_path=str(src_path),
                state=SourceState.picks_decided,
                duration=60.0,
                language="en",
                transcript=[{**LOW_LOGPROB, "start": 10.0, "end": 28.0}],
                meta={"transcribed": True},
            )
        )
        led.moments["m1"] = Moment(
            id="m1",
            parent_id="src_1",
            state=MomentState.picked,
            content_token="14.00-22.00",
            start=14.0,
            end=22.0,
            reason="r",
        )
    mocker.patch(
        "subprocess.run", side_effect=lambda *a, **k: type("R", (), {"returncode": 1, "stderr": "x", "stdout": ""})()
    )
    _produce_one(cfg, "src_1", set(), log=lambda *a, **k: None)
    assert (cfg.agent_io / "transcripts" / "src_1.asr_retry").exists()


def test_produce_renders_no_decided_moment_whose_source_file_is_missing(tmp_path, monkeypatch, mocker):
    """U4a decision 3: the producer warms the same decided moments the render stage renders, so it spawns no
    ffmpeg for them while the source file is missing, and renders them once it is restored."""
    from fanops.log import get_logger
    from fanops.models import Fmt

    monkeypatch.setenv("FANOPS_SMART_FRAMING", "0")
    cfg = Config(root=tmp_path)
    src = cfg.sources / "src_m.mp4"
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(
                id="src_m",
                source_path=str(src),
                state=SourceState.moments_requested,
                width=1920,
                height=1080,
                duration=20.0,
                meta={"transcribed": True},
                transcript=[{"start": 0, "end": 2, "text": "hi"}],
            )
        )
        led.add_moment(Moment(id="mom_m", parent_id="src_m", state=MomentState.decided, start=2.0, end=8.0, reason="r"))

    def run(cmd, **kw):
        if not str(cmd[-1]).startswith("-"):
            out = Path(cmd[-1])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"X")

        class R:
            returncode = 0
            stderr = ""
            stdout = ""

        return R()

    spawned = mocker.patch("fanops.clip.subprocess.run", side_effect=run)
    _produce_one(cfg, "src_m", {Fmt.r9x16}, log=get_logger(cfg))
    assert spawned.call_count == 0
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"V")
    _produce_one(cfg, "src_m", {Fmt.r9x16}, log=get_logger(cfg))
    renders = [c.args[0] for c in spawned.call_args_list if str(c.args[0][-1]).endswith(".part.mp4")]
    assert renders and all(str(src) in cmd for cmd in renders)


def test_produce_source_ids_skips_inventory_and_orders_newest_first(tmp_path):
    from fanops.produce import produce_source_ids

    cfg = Config(root=tmp_path)
    path = str(tmp_path / "vid.mp4")
    Path(path).write_bytes(b"V")
    with Ledger.transaction(cfg) as led:
        led.add_source(
            Source(
                id="src_old_work", source_path=path, state=SourceState.picks_decided, created_at="2026-07-13T00:00:00Z"
            )
        )
        led.add_source(
            Source(id="src_new_work", source_path=path, state=SourceState.catalogued, created_at="2026-08-29T00:00:00Z")
        )
        led.add_source(
            Source(
                id="src_library", source_path=path, state=SourceState.moments_decided, created_at="2026-08-30T00:00:00Z"
            )
        )
        led.add_source(
            Source(id="src_retired", source_path=path, state=SourceState.retired, created_at="2026-08-31T00:00:00Z")
        )
        led.add_source(
            Source(
                id="src_third",
                source_path=path,
                state=SourceState.catalogued,
                origin_kind="third_party",
                created_at="2026-09-01T00:00:00Z",
            )
        )
    ids = produce_source_ids(Ledger.load(cfg))
    assert ids == ["src_new_work", "src_old_work"]
