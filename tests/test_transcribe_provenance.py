"""What transcribed a video, and how long it took, stands in the log and on the video: a bad model is found there."""

import json
from pathlib import Path

from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import Source, SourceState
from fanops.transcribe_engine import transcribe_source
from tests.fakes import FakeHost


def test_a_transcript_names_its_engine_and_model_and_the_time_it_took(tmp_path, mocker):
    cfg = Config(tmp_path, env={"FANOPS_ISOLATE_VOCALS": "0"}, host=FakeHost())
    led = Ledger.load(cfg)
    led.add_source(
        Source(
            id="s1", source_path=str(cfg.sources / "vid.mp4"), state=SourceState.catalogued, duration=60.0, sha256="abc"
        )
    )

    def fake_run(cmd, **kw):
        outdir = Path(cmd[cmd.index("--output_dir") + 1])
        outdir.mkdir(parents=True, exist_ok=True)
        (outdir / f"{Path(cmd[-1]).stem}.json").write_text(
            json.dumps({"language": "en", "segments": [{"start": 0.0, "end": 1.0, "text": "hi"}]})
        )

        class R:
            returncode = 0
            stderr = ""
            stdout = ""

        return R()

    cfg.host.run = mocker.Mock(side_effect=fake_run)
    transcribe_source(led, cfg, "s1")
    assert led.sources["s1"].model == "large-v3"  # 60s source -> accuracy pick
    lines = [json.loads(x) for x in cfg.log_path.read_text().splitlines() if x.strip()]
    line = next(r for r in lines if r.get("outcome") == "transcribed")
    assert line["engine"] == "faster-whisper" and line["model"] == "large-v3"
    assert line["unit_id"] == "s1" and line["duration"] == "60.0" and "wall_s" in line
