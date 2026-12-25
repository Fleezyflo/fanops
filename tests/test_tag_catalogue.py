"""Naming the videos: one question to the model for each, from its title and transcript, kept in `tag_catalogue.json`."""

import json
import os
import sys
from datetime import UTC, datetime, timedelta

import pytest
from claude_fakes import QUOTA_REFUSAL, Claude, answer
from fakes import FakeHost

from fanops.config import Config
from fanops.errors import ControlFileError
from fanops.hashtags import LIKES, LIKES_AT, load_measurements
from fanops.host import Host
from fanops.ledger import Ledger
from fanops.models import Source, SourceState
from fanops.source_tags_shortlist import name_next_source
from fanops.source_tags_sidecar import clear_catalog_at, load_catalog
from fanops.tag_line import load_reads
from fanops.timeutil import iso_z

NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
SAID = [{"start": 0.0, "end": 2.0, "text": "The jury heard Tory Lanez"}, {"start": 2.0, "end": 3.0, "text": "testify."}]
NAMES = ["Tory Lanez", "#MeganTheeStallion", "torylanez"]


def _cfg(root, *answers, now=NOW):
    return Config(root, env={}, host=FakeHost(run={"claude": Claude(list(answers))}, now=now))


def _videos(cfg, **created):
    led = Ledger.load(cfg)
    for sid, day in created.items():
        video = Source(id=sid, source_path=f"/{sid}.mp4", title=f"Title of {sid}", language="en", transcript=SAID)
        led.add_source(video.model_copy(update={"created_at": f"2026-12-{day:02d}T00:00:00Z"}))
    led.save()


def _lines(cfg, outcome):
    rows = [json.loads(line) for line in cfg.log_path.read_text().splitlines()] if cfg.log_path.exists() else []
    return [r for r in rows if r["stage"] == "tags" and r["outcome"] == outcome]


def test_a_video_is_named_once_from_its_transcript(tmp_path):
    asked = []

    def claude(argv, *, input, **_):
        asked.append(json.loads(input)["message"]["content"][0]["text"])
        return answer({"names": NAMES})

    cfg = _cfg(tmp_path, claude)  # a second question would end the test
    _videos(cfg, s1=1)
    name_next_source(cfg)
    row = {"catalog": ["#torylanez", "#megantheestallion"], "catalog_at": iso_z(NOW)}
    assert json.loads((cfg.control / "tag_catalogue.json").read_text()) == {"s1": row}
    assert "Title of s1" in asked[0] and "The jury heard Tory Lanez testify." in asked[0]
    (line,) = _lines(cfg, "named")
    assert line["unit_id"] == "s1" and line["tags"] == "#torylanez #megantheestallion"
    name_next_source(cfg)
    assert len(asked) == 1


def test_the_question_names_the_video_and_the_answer_is_cut_to_twelve(tmp_path):
    from fanops.source_tags_shortlist import shortlist_source_tags

    asked = {}

    def claude(argv, *, input, **_):
        asked["text"] = json.loads(input)["message"]["content"][-1]["text"]
        asked["schema"] = json.loads(argv[argv.index("--json-schema") + 1])
        return answer({"names": ["Tory Lanez", "#MeganTheeStallion", "torylanez", *[f"t{i}" for i in range(20)]]})

    video = Source(id="s1", source_path="/s.mp4", title="Narrated breakdown of a trial", language="en")
    names = shortlist_source_tags(video, "the jury heard Tory Lanez testify", cfg=_cfg(tmp_path, claude))
    assert names == ["#torylanez", "#megantheestallion", *[f"#t{i}" for i in range(10)]]
    assert set(asked["schema"]["properties"]) == {"names"}
    assert "title: Narrated breakdown of a trial\nlanguage: en\n" in asked["text"]
    assert "transcript: the jury heard Tory Lanez testify\n" in asked["text"]
    assert "Instagram, TikTok or YouTube" in asked["text"]


@pytest.mark.parametrize("said", ["not an answer", answer({"tags": ["#rap"]})])
def test_a_failed_naming_waits_and_the_next_video_is_named(tmp_path, said):
    cfg = _cfg(tmp_path, said)
    _videos(cfg, older=1, newest=2)
    name_next_source(cfg)
    assert load_catalog(cfg) == {"newest": {"catalog_failed_at": iso_z(NOW)}}
    (line,) = _lines(cfg, "naming_failed")
    assert (line["unit_id"], line["level"], line["err"]) == ("newest", "error", "LlmSchemaError")
    cfg = _cfg(tmp_path, answer({"names": ["rap"]}), now=NOW + timedelta(minutes=10))
    name_next_source(cfg)
    assert load_catalog(cfg)["older"]["catalog"] == ["#rap"]
    name_next_source(cfg)  # nothing to ask: the failed one still waits
    cfg = _cfg(tmp_path, answer({"names": ["trial"]}), now=NOW + timedelta(hours=12))
    name_next_source(cfg)
    assert load_catalog(cfg)["newest"] == {"catalog": ["#trial"], "catalog_at": iso_z(NOW + timedelta(hours=12))}


def test_a_refusal_for_quota_is_not_the_videos(tmp_path):
    """Nothing is noted against the video, and while the refusal holds no further question is asked or logged."""
    claude = Claude([lambda argv, **_: _exits(argv, 1, QUOTA_REFUSAL)])
    cfg = Config(tmp_path, env={}, host=FakeHost(run={"claude": claude}, now=NOW))
    _videos(cfg, s1=1)
    name_next_source(cfg)
    name_next_source(cfg)
    assert load_catalog(cfg) == {} and len(claude.asked) == 1
    assert len(_lines(cfg, "naming_failed")) == 1


def _exits(argv, code, out):
    import subprocess

    return subprocess.CompletedProcess(argv, code, stdout=out, stderr="")


def test_a_video_waits_for_its_transcript_and_the_newest_goes_first(tmp_path):
    cfg = _cfg(tmp_path, answer({"names": ["one"]}), answer({"names": ["two"]}))
    _videos(cfg, middle=2, oldest=1)
    led = Ledger.load(cfg)
    led.add_source(Source(id="new", source_path="/n.mp4", created_at="2026-12-03T00:00:00Z"))  # not transcribed yet
    led.save()
    name_next_source(cfg)
    name_next_source(cfg)
    name_next_source(cfg)
    assert [(k, v["catalog"]) for k, v in load_catalog(cfg).items()] == [("middle", ["#one"]), ("oldest", ["#two"])]


def test_a_video_without_speech_is_named_by_its_title(tmp_path):
    cfg = _cfg(tmp_path, answer({"names": []}))
    led = Ledger.load(cfg)
    silent = Source(id="s1", source_path="/s.mp4", title="Freestyle", transcript=[], state=SourceState.transcribed)
    led.add_source(silent)
    led.save()
    name_next_source(cfg)
    assert load_catalog(cfg) == {"s1": {"catalog": [], "catalog_at": iso_z(NOW)}}  # no name fits: an answer too
    name_next_source(cfg)


def test_a_video_named_anew_is_asked_about_again(tmp_path):
    cfg = _cfg(tmp_path, answer({"names": ["one"]}), answer({"names": ["two"]}))
    _videos(cfg, s1=1)
    name_next_source(cfg)
    assert clear_catalog_at(cfg, "s1") is True and clear_catalog_at(cfg, "s1") is False
    assert clear_catalog_at(cfg, "nobody") is False
    name_next_source(cfg)
    assert load_catalog(cfg)["s1"]["catalog"] == ["#two"]


def test_what_changes_while_the_model_answers_is_kept(tmp_path):
    """The answer takes up to minutes. A video that the operator re-opens meanwhile stays re-opened."""

    def claude(argv, **_):
        assert clear_catalog_at(cfg, "older") is True
        return answer({"names": ["two"]})

    cfg = _cfg(tmp_path, answer({"names": ["one"]}), claude)
    _videos(cfg, older=1)
    name_next_source(cfg)
    _videos(cfg, newest=2)
    name_next_source(cfg)
    assert load_catalog(cfg) == {
        "older": {"catalog": ["#one"]},
        "newest": {"catalog": ["#two"], "catalog_at": iso_z(NOW)},
    }


@pytest.mark.parametrize("torn", ['{"s1": {"catalog"', "[]", None])
def test_a_torn_catalogue_is_neither_read_as_empty_nor_replaced(tmp_path, torn):
    """Nor one that cannot be read at all, here a folder of that name."""
    cfg = _cfg(tmp_path)  # any question would end the test
    _videos(cfg, s1=1)
    file = cfg.control / "tag_catalogue.json"
    if torn is None:
        file.mkdir()
    else:
        file.write_text(torn)
    for use in (name_next_source, load_reads, lambda cfg: clear_catalog_at(cfg, "s1")):
        with pytest.raises(ControlFileError, match="tag_catalogue"):
            use(cfg)
    assert file.is_dir() if torn is None else file.read_text() == torn


def _migrate(root):
    """As the keeper runs it before it starts new code."""
    argv = [sys.executable, "-m", "fanops.ledger", "migrate"]
    return Host().run(argv, timeout=30, env={**os.environ, "FANOPS_ROOT": str(root)}).returncode


def test_the_migration_has_names_without_a_number_asked_again_once(tmp_path):
    """Until 24 December 2026 a list of Meta's counted as an answer, and it held no Reel. Which rows it wrote is not
    noted, so every row without a number goes; one that names its source stays."""
    cfg = Config(tmp_path)
    number = {LIKES: 5.0, LIKES_AT: "2026-12-20T00:00:00Z", "measured_at": "2026-12-20T00:00:00Z"}
    wrong = {"measured_at": "2026-12-24T00:00:00Z"}
    aside = {"failed": {"reason": "NoAnswer", "at": "2026-12-24T00:00:00Z"}}
    cfg.hashtags_path.parent.mkdir(parents=True)
    cfg.hashtags_path.write_text(json.dumps({"#a": number, "#b": wrong, "#c": aside}))
    assert _migrate(tmp_path) == 0
    assert load_measurements(cfg) == {"#a": number}
    answered = {**wrong, "source": "safari"}
    cfg.hashtags_path.write_text(json.dumps({"#a": number, "#b": answered}))
    assert _migrate(tmp_path) == 0
    assert load_measurements(cfg) == {"#a": number, "#b": answered}


def test_the_migration_takes_the_names_over_once(tmp_path):
    """Until the keeper has run it nothing reads as empty."""
    cfg = Config(tmp_path)
    old = cfg.control / "source_tag_locks.json"
    old.parent.mkdir(parents=True)
    named = {"catalog": ["#a"], "catalog_at": "2026-12-01T00:00:00Z"}
    failed = {"catalog_failed_at": "2026-12-02T00:00:00Z"}
    old.write_text(json.dumps({"s1": {**named, "lock": ["#a"], "pile": ["#a", "#b"], "plays": {}}, "s2": failed}))
    with pytest.raises(ControlFileError, match="migrate"):
        load_catalog(cfg)
    assert _migrate(tmp_path) == 0
    assert load_catalog(cfg) == {"s1": named, "s2": failed}
    assert json.loads(old.read_text())["s1"]["lock"] == ["#a"]  # the old file stays as it was
    clear_catalog_at(cfg, "s1")
    assert _migrate(tmp_path) == 0
    assert "catalog_at" not in load_catalog(cfg)["s1"]  # converted once
