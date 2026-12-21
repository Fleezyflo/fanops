# tests/test_ingest.py
import json
import subprocess
import pytest
from pathlib import Path
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.models import SourceState
from fanops.errors import ToolchainMissingError, DownloadError
from fanops.ingest import ingest_drops, scan_local, download_url, stage_inbox_candidates, _archive_dir
from fanops.media_probe import sha256_of, is_excluded, probe_dimensions, has_video_stream

@pytest.fixture(autouse=True)
def _gate_off(monkeypatch):
    monkeypatch.setenv("FANOPS_QUEUE_GATE", "0")

def _put(p, b):
    p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b)

def _stub_ffprobe(mocker, w=1920, h=1080, dur=12.0, *, video=True, video_pred=None):
    """OS-edge ffprobe: real has_video_stream / probe_dimensions, mocked subprocess only."""
    def run(cmd, **kw):
        path = str(cmd[-1]).lower()
        is_video = video_pred(path) if video_pred is not None else video
        if any("codec_type" in str(a) for a in cmd):
            return subprocess.CompletedProcess(cmd, 0, "video\n" if is_video else "\n", "")
        return subprocess.CompletedProcess(cmd, 0, f"{w}\n{h}\n{dur}\n", "")
    return mocker.patch("fanops.media_probe.subprocess.run", side_effect=run)

def test_sha256_stable(tmp_path):
    f = tmp_path / "a.bin"; f.write_bytes(b"hi")
    assert sha256_of(f) == sha256_of(f)

def test_ingest_drops_skips_symlinks(tmp_path):
    # ECC fix #9: a symlink in the inbox must NOT be dereferenced + ingested (it could point to a
    # file outside the data boundary). Skipped before ffprobe/copy — no source row, original stays out.
    cfg = Config(root=tmp_path)
    outside = tmp_path / "outside" / "secret.mp4"; _put(outside, b"OUTSIDE")
    cfg.inbox.mkdir(parents=True, exist_ok=True)
    (cfg.inbox / "link.mp4").symlink_to(outside)
    led, _ = ingest_drops(Ledger.load(cfg), cfg)
    assert len(led.sources) == 0, "a symlinked inbox entry was ingested — links must be skipped"
    assert (cfg.inbox / "link.mp4").is_symlink()
    assert list(cfg.sources.glob("src_*")) == []

def test_ingest_raises_clean_toolchain_error_when_ffprobe_absent(tmp_path, mocker):
    # ffprobe off PATH -> subprocess.run raises FileNotFoundError before the process starts.
    # ingest_drops runs OUTSIDE the pipeline's per-unit quarantine, so without a guard this
    # crashes `fanops advance` with a raw traceback + exit 1. ffprobe-at-ingest is an operator
    # config error (install ffmpeg), NOT a per-unit failure to record and NOT something to
    # silently skip (skipping would DROP a real video) — so it must raise the typed,
    # cli-catchable ToolchainMissingError naming the missing binary, never a bare FileNotFoundError.
    cfg = Config(root=tmp_path); _put(cfg.inbox / "a.mp4", b"V")
    def absent(cmd, **kw):
        raise FileNotFoundError(2, "No such file or directory", cmd[0])
    mocker.patch("fanops.media_probe.subprocess.run", side_effect=absent)
    with pytest.raises(ToolchainMissingError, match="ffprobe"):
        ingest_drops(Ledger.load(cfg), cfg)

def test_has_video_stream_raises_clean_toolchain_error_when_ffprobe_absent(tmp_path, mocker):
    # The guard lives at the subprocess call site, so the lower-level helper raises too (not just
    # the ingest_drops loop) — proves there's no unguarded ffprobe path.
    def absent(cmd, **kw):
        raise FileNotFoundError(2, "No such file or directory", cmd[0])
    mocker.patch("fanops.media_probe.subprocess.run", side_effect=absent)
    with pytest.raises(ToolchainMissingError, match="ffprobe"):
        has_video_stream(tmp_path / "a.mp4")

def test_download_url_raises_clean_toolchain_error_when_ytdlp_absent(tmp_path, mocker):
    # yt-dlp off PATH -> FileNotFoundError before the process starts. download_url backs the
    # one-shot `fanops pull <url>` command (pre-Source, outside any quarantine), so without a guard
    # it crashes `pull` with a traceback. yt-dlp absent is an operator config error -> typed
    # ToolchainMissingError naming yt-dlp -> cli.main exit 2, never a bare FileNotFoundError.
    cfg = Config(root=tmp_path)
    def absent(cmd, **kw):
        raise FileNotFoundError(2, "No such file or directory", cmd[0])
    mocker.patch("fanops.ingest.subprocess.run", side_effect=absent)
    with pytest.raises(ToolchainMissingError, match="yt-dlp"):
        download_url(cfg, "https://example.com/v")

def test_probe_timeout_is_per_file_fail_soft(tmp_path, mocker):
    # A PER-FILE ffprobe hang (corrupt media, stuck mount) is NOT the binary-absent case above:
    # ingest_drops runs outside the per-unit quarantine, INSIDE advance()'s transaction, so a raise
    # would abort the whole pass and roll back its committed transitions over one bad file. Bound
    # the probe and fail SOFT per file: probe_dimensions -> zeros (its documented failure shape),
    # has_video_stream -> None; the file stays in the inbox and is retried next pass — bounded
    # every time, never a crash, never a dropped pass.
    seen = {}
    def hung(cmd, **kw):
        seen.update(kw)
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 0))
    mocker.patch("fanops.media_probe.subprocess.run", side_effect=hung)
    assert probe_dimensions(tmp_path / "a.mp4") == (0, 0, 0.0)
    assert has_video_stream(tmp_path / "a.mp4") is None
    assert seen.get("timeout") == 30.0                                # the bound is actually wired

def test_stage_inbox_probe_timeout_stays_in_inbox(tmp_path, mocker):
    # stage_inbox_candidates must NOT archive a file whose video-stream probe timed out — it is
    # retried next pass, not parked in .ingested/ as if it were audio-only.
    cfg = Config(root=tmp_path)
    hung = cfg.inbox / "hung.mp4"
    _put(hung, b"V")
    def run(cmd, **kw):
        if any("codec_type" in str(a) for a in cmd):
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 0))
        return subprocess.CompletedProcess(cmd, 0, stdout="1920\n1080\n12.0\n", stderr="")
    mocker.patch("fanops.media_probe.subprocess.run", side_effect=run)
    staged = stage_inbox_candidates(cfg)
    assert hung.exists()
    assert hung not in staged.archive_paths
    assert staged.candidates == []
    assert staged.counts.skipped == 1

def test_ingest_drops_probe_timeout_no_archive(tmp_path, mocker):
    # Full ingest path: a probe timeout must leave the inbox file in place for the next pass.
    cfg = Config(root=tmp_path)
    hung = cfg.inbox / "hung.mp4"
    _put(hung, b"V")
    def run(cmd, **kw):
        if any("codec_type" in str(a) for a in cmd):
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 0))
        return subprocess.CompletedProcess(cmd, 0, stdout="1920\n1080\n12.0\n", stderr="")
    mocker.patch("fanops.media_probe.subprocess.run", side_effect=run)
    led, counts = ingest_drops(Ledger.load(cfg), cfg)
    assert hung.exists()
    assert not (_archive_dir(cfg.inbox) / "hung.mp4").exists()
    assert len(led.sources) == 0
    assert counts.skipped == 1

def test_stage_inbox_audio_only_still_archived(tmp_path, mocker):
    # Genuine audio-only (empty codec probe) is still disposed to .ingested/ — only probe-unavailable
    # files are left for retry.
    cfg = Config(root=tmp_path)
    audio = cfg.inbox / "voice.wav"
    _put(audio, b"A")
    cp = subprocess.CompletedProcess(["ffprobe"], 0, stdout="\n", stderr="")
    mocker.patch("fanops.media_probe.subprocess.run", return_value=cp)
    staged = stage_inbox_candidates(cfg)
    assert audio in staged.archive_paths
    assert staged.candidates == []
    assert staged.counts.skipped == 1

def test_has_video_stream_tolerates_trailing_csv_comma(tmp_path, mocker):
    # ffprobe `-of csv=p=0` emits "video," (a trailing empty field) on some HEVC .mov muxings — a
    # REAL case from real footage (two clips were silently dropped). An exact `== "video"` check
    # then reads "video," != "video" and DROPS a genuine video as audio-only — the exact data-loss
    # this guard exists to prevent, inverted. Parse the codec_type token robustly, not by equality.
    cp = subprocess.CompletedProcess(["ffprobe"], 0, stdout="video,\n", stderr="")
    mocker.patch("fanops.media_probe.subprocess.run", return_value=cp)
    assert has_video_stream(tmp_path / "a.mov") is True

def test_has_video_stream_still_false_for_audio_only(tmp_path, mocker):
    # The robust parse must NOT regress the audio-only drop: `-select_streams v:0` matches nothing,
    # ffprobe prints an empty stdout -> still False (audio masquerading as a 9:16 clip stays out).
    cp = subprocess.CompletedProcess(["ffprobe"], 0, stdout="\n", stderr="")
    mocker.patch("fanops.media_probe.subprocess.run", return_value=cp)
    assert has_video_stream(tmp_path / "a.m4a") is False

def test_download_url_is_time_bounded(tmp_path, mocker):
    # yt-dlp gets a hard bound too. It holds NO ledger lock (download runs outside the
    # transaction by design), but `fanops pull` must not hang forever on a dead CDN. The raise
    # propagates by design; cli.main turns it into one clean stderr line + exit 2 (test_cli).
    cfg = Config(root=tmp_path)
    seen = {}
    def hung(cmd, **kw):
        seen.update(kw)
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 0))
    mocker.patch("fanops.ingest.subprocess.run", side_effect=hung)
    with pytest.raises(subprocess.TimeoutExpired):
        download_url(cfg, "https://example.com/v")
    assert seen.get("timeout") == 600.0                               # the bound is actually wired

def test_download_url_surfaces_ytdlp_failure(tmp_path, mocker):
    # A dead/geoblocked/format-gone URL: yt-dlp RUNS but exits non-zero with a stderr reason. Today
    # the returncode and stderr are DISCARDED (check=False + result ignored) -> download_url returns
    # None and cmd_pull goes on to ingest an empty inbox, printing "pulled -> 0 sources" as if it
    # succeeded. The operator gets NO signal the pull failed (silent failure). A non-zero rc must
    # surface a typed, cli.main-catchable error carrying the stderr tail -> clean exit 2. This is NOT
    # ToolchainMissingError (yt-dlp is present, the URL is dead) and NOT TimeoutExpired (it returned).
    cfg = Config(root=tmp_path)
    class R: returncode = 1; stdout = ""; stderr = "ERROR: [youtube] xyz: Video unavailable"
    mocker.patch("fanops.ingest.subprocess.run", return_value=R())
    with pytest.raises(DownloadError, match="Video unavailable"):
        download_url(cfg, "https://example.com/dead")

def test_download_url_succeeds_on_zero_rc(tmp_path, mocker):
    # rc 0 with an empty inbox delta is not success: yt-dlp wrote nothing. download_url must
    # raise DownloadError (cli.main -> exit 2), not return set() so cmd_pull prints success.
    cfg = Config(root=tmp_path)
    class R: returncode = 0; stdout = ""; stderr = ""
    mocker.patch("fanops.ingest.subprocess.run", return_value=R())
    with pytest.raises(DownloadError):
        download_url(cfg, "https://example.com/ok")

def test_catalogues_and_probes(tmp_path, mocker):
    cfg = Config(root=tmp_path); _put(cfg.inbox / "a.mp4", b"V")
    _stub_ffprobe(mocker, 1920, 1080, 12.0)
    led, _ = ingest_drops(Ledger.load(cfg), cfg)
    s = next(iter(led.sources.values()))
    assert s.state is SourceState.catalogued and s.source_origin == "drop" and s.sha256
    assert s.width == 1920 and s.height == 1080 and s.duration == 12.0

def test_dedupe_by_content_not_path(tmp_path, mocker):
    cfg = Config(root=tmp_path)
    _stub_ffprobe(mocker, 0, 0, 0.0)
    _put(cfg.inbox / "a.mp4", b"SAME"); _put(cfg.inbox / "b.mp4", b"SAME")
    led, _ = ingest_drops(Ledger.load(cfg), cfg)
    assert len(led.sources) == 1
    led, _ = ingest_drops(led, cfg)
    assert len(led.sources) == 1

def test_ingest_stamps_batch_id_write_once(tmp_path, mocker):
    # batch_id is stamped on the Source at catalogue and is WRITE-ONCE: re-dropping the same bytes under
    # a DIFFERENT batch keeps the first (the prior batch wins; a conflict breadcrumb is logged).
    cfg = Config(root=tmp_path); _put(cfg.inbox / "a.mp4", b"V")
    _stub_ffprobe(mocker, 0, 0, 1.0)
    led, _ = ingest_drops(Ledger.load(cfg), cfg, batch_id="batch_x")
    src = next(iter(led.sources.values()))
    assert src.batch_id == "batch_x"
    _put(cfg.inbox / "a.mp4", b"V")                           # operator RE-drops the same bytes (inbox drained on pass 1)
    led, _ = ingest_drops(led, cfg, batch_id="batch_y")          # same bytes, new batch
    assert led.sources[src.id].batch_id == "batch_x" and len(led.sources) == 1   # write-once: prior wins
    assert "batch_conflict" in cfg.log_path.read_text()       # the conflict is visible (mirrors origin_conflict)

def test_ingest_no_batch_auto_resolves_drop_batch(tmp_path, mocker):
    # ROOT CONTRACT (supersedes the earlier "no batch => None" path): when the caller does not pass a
    # batch_id, ingest_drops auto-resolves a day-stable `drop-{date}` batch and stamps it onto the new
    # Source — so every catalogued Source carries a real batch_id and the Studio Review "Ungrouped"
    # group can never be constructed from this path. Detailed contract in test_ingest_auto_batch.py.
    cfg = Config(root=tmp_path); _put(cfg.inbox / "a.mp4", b"V")
    _stub_ffprobe(mocker, 0, 0, 1.0)
    led, _ = ingest_drops(Ledger.load(cfg), cfg)
    src = next(iter(led.sources.values()))
    assert src.batch_id is not None and led.get_batch(src.batch_id).name.startswith("drop-")

def test_catalogue_stamps_created_at(tmp_path, mocker):
    # content-lifecycle Phase 2: a freshly catalogued Source carries a parseable ISO-Z created_at (ingest day).
    from fanops.timeutil import parse_iso
    cfg = Config(root=tmp_path); _put(cfg.inbox / "a.mp4", b"V")
    _stub_ffprobe(mocker, 1080, 1920, 5.0)
    led, _ = ingest_drops(Ledger.load(cfg), cfg)
    s = next(iter(led.sources.values()))
    assert s.created_at and parse_iso(s.created_at).tzinfo is not None     # aware (no naive-tz shift)
    first = s.created_at
    _put(cfg.inbox / "a.mp4", b"V")                                          # operator RE-drops same bytes (inbox drained on pass 1)
    led, _ = ingest_drops(led, cfg)                                           # re-ingest same bytes -> setdefault no-op
    assert next(iter(led.sources.values())).created_at == first           # write-once at first catalogue

def test_skips_audio_only_drop(tmp_path, mocker):
    # An audio-only file (no video stream) is NOT catalogued: the clip pipeline reframes via
    # ffmpeg -vf, which is silently ignored on audio-only input and would emit a videoless
    # 'clip'. has_video_stream() gates it out at ingest.
    cfg = Config(root=tmp_path)
    _put(cfg.inbox / "voice.wav", b"A"); _put(cfg.inbox / "perf.mp4", b"V")
    _stub_ffprobe(mocker, 1080, 1920, 5.0, video_pred=lambda p: not p.endswith(".wav"))
    led, _ = ingest_drops(Ledger.load(cfg), cfg)
    assert len(led.sources) == 1
    assert "original_name" not in next(iter(led.sources.values())).meta

def test_is_excluded():
    assert is_excluded("Moh Flow passport & ID.zip")
    assert is_excluded("Agreement - Accelerator.pdf")
    assert not is_excluded("adidas - day 01 moh flow.MOV")

def test_skips_pii(tmp_path, mocker):
    cfg = Config(root=tmp_path)
    _stub_ffprobe(mocker, 0, 0, 0.0)
    _put(cfg.inbox / "passport scan.jpg", b"S"); _put(cfg.inbox / "perf.mp4", b"V")
    led, _ = ingest_drops(Ledger.load(cfg), cfg)
    assert len(led.sources) == 1
    assert "original_name" not in next(iter(led.sources.values())).meta

def test_scan_excludes_pii(tmp_path):
    d = tmp_path / "D"; d.mkdir()
    (d / "passport.jpg").write_bytes(b"x"); (d / "clip.mp4").write_bytes(b"y")
    assert {Path(c).name for c in scan_local([d])} == {"clip.mp4"}

def test_ingest_does_not_persist_original_filename(tmp_path, mocker):
    cfg = Config(root=tmp_path); _put(cfg.inbox / "MY-PRIVATE-NAME.mp4", b"V")
    _stub_ffprobe(mocker, 1920, 1080, 12.0)
    led, _ = ingest_drops(Ledger.load(cfg), cfg)
    s = next(iter(led.sources.values()))
    assert "original_name" not in s.meta
    assert "MY-PRIVATE-NAME" not in json.dumps(s.model_dump())   # the filename is nowhere in the unit

# ---- M1 (structural-hooks): origin_kind + inbox threading + dedup-conflict visibility ----
def test_ingest_stamps_third_party_origin_kind(tmp_path, mocker):
    _stub_ffprobe(mocker, 1080, 1920, 5.0)
    cfg = Config(root=tmp_path); _put(cfg.inbox / "a.mp4", b"AAA")
    led, _ = ingest_drops(Ledger.load(cfg), cfg, origin_kind="third_party")
    assert next(iter(led.sources.values())).origin_kind == "third_party"

def test_ingest_default_origin_kind_is_native(tmp_path, mocker):
    _stub_ffprobe(mocker, 1080, 1920, 5.0)
    cfg = Config(root=tmp_path); _put(cfg.inbox / "a.mp4", b"AAA")
    led, _ = ingest_drops(Ledger.load(cfg), cfg)
    assert next(iter(led.sources.values())).origin_kind == "native"

def test_ingest_scans_explicit_inbox(tmp_path, mocker):
    # inbox= lets a caller catalogue from a non-default dir (the third-party staging dir)
    _stub_ffprobe(mocker, 1080, 1920, 5.0)
    cfg = Config(root=tmp_path); staging = tmp_path / "staging"; _put(staging / "b.mp4", b"BBB")
    led, _ = ingest_drops(Ledger.load(cfg), cfg, inbox=staging, origin_kind="third_party")
    assert len(led.sources) == 1 and next(iter(led.sources.values())).origin_kind == "third_party"

def test_ingest_same_sha_keeps_origin_and_warns(tmp_path, mocker):
    # same bytes catalogued native, then offered as third_party from staging -> dedup KEEPS native
    # (write-once) and logs an origin_conflict WARN (never a silent flip to third_party).
    _stub_ffprobe(mocker, 0, 0, 0.0)
    cfg = Config(root=tmp_path); _put(cfg.inbox / "a.mp4", b"SAME")
    with Ledger.transaction(cfg) as led:
        ingest_drops(led, cfg)                                       # native, persisted
    sid = next(iter(Ledger.load(cfg).sources.values())).id
    staging = tmp_path / "staging"; _put(staging / "dup.mp4", b"SAME")
    with Ledger.transaction(cfg) as led:
        ingest_drops(led, cfg, inbox=staging, origin_kind="third_party")
    led3 = Ledger.load(cfg)
    assert led3.sources[sid].origin_kind == "native"                 # unchanged (no silent flip)
    assert "origin_conflict" in cfg.log_path.read_text()             # the conflict is visible

def test_ingest_same_sha_different_origin_path_warns(tmp_path, mocker):
    # same bytes catalogued from a "drop", then re-offered from a "url" pull -> dedup KEEPS the first
    # source_origin (write-once), but the ALTERNATE origin was silently dropped from the audit trail (only
    # origin_kind / batch conflicts logged). Surface it with an origin_path_conflict breadcrumb so provenance
    # isn't silently lost (mirrors origin_conflict / batch_conflict).
    _stub_ffprobe(mocker, 1080, 1920, 5.0)
    cfg = Config(root=tmp_path); _put(cfg.inbox / "a.mp4", b"SAME")
    with Ledger.transaction(cfg) as led:
        ingest_drops(led, cfg)                                       # origin "drop" (default), persisted
    staging = tmp_path / "staging"; _put(staging / "dup.mp4", b"SAME")
    with Ledger.transaction(cfg) as led:
        ingest_drops(led, cfg, inbox=staging, origin="url")         # SAME bytes, DIFFERENT origin (a url pull)
    log = cfg.log_path.read_text() if cfg.log_path.exists() else ""
    assert "origin_path_conflict" in log                            # the alternate origin is now visible, not silently dropped


# ---- WS-I1 Task 1 (ING-1/10/11/copy2): per-pass inbox lifecycle ----
def test_ingest_drains_inbox_and_does_not_rehash(tmp_path, mocker):
    # ING-1: after a file is catalogued, the inbox copy is archived OUT of the scan domain. A SECOND pass
    # must not re-catalogue it; the original is preserved in .ingested/.
    cfg = Config(root=tmp_path); _put(cfg.inbox / "a.mp4", b"V")
    _stub_ffprobe(mocker, 1080, 1920, 5.0)
    led, c1 = ingest_drops(Ledger.load(cfg), cfg)
    assert c1.added == 1 and len(led.sources) == 1
    assert not (cfg.inbox / "a.mp4").exists()                        # disposed → archived
    assert (cfg.inbox / ".ingested" / "a.mp4").exists()             # original preserved, not deleted
    led2, c2 = ingest_drops(led, cfg)                                # second pass
    assert c2.added == 0 and len(led2.sources) == 1

def test_ingest_sweeps_partial_orphans(tmp_path):
    # ING-10: a leaked *.uploadpart / *.part (crashed upload / killed yt-dlp) is cleared on ingest start.
    cfg = Config(root=tmp_path); cfg.inbox.mkdir(parents=True, exist_ok=True)
    (cfg.inbox / "leak.mp4.uploadpart").write_bytes(b"X"); (cfg.inbox / "half.part").write_bytes(b"Y")
    ingest_drops(Ledger.load(cfg), cfg)
    assert not list(cfg.inbox.glob("*.uploadpart")) and not list(cfg.inbox.glob("*.part"))

def test_ingest_uses_one_now_per_pass(tmp_path, mocker):
    # ING-11: two files catalogued in ONE pass share the SAME created_at (one clock read), not two.
    cfg = Config(root=tmp_path); _put(cfg.inbox / "a.mp4", b"AAA"); _put(cfg.inbox / "b.mp4", b"BBB")
    _stub_ffprobe(mocker, 1080, 1920, 5.0)
    led, _ = ingest_drops(Ledger.load(cfg), cfg)
    stamps = {s.created_at for s in led.sources.values()}
    assert len(led.sources) == 2 and len(stamps) == 1               # one now, not per-file

def test_happy_path_copy_lands_complete_file_and_catalogues(tmp_path, mocker):
    # MOL-74 non-regression: the atomic staging must be invisible on the happy path — a successful copy
    # leaves the COMPLETE bytes at the final dest, no .tmp sibling lingers, and led.add_source records the
    # Source in the normal catalogued state. Byte-identical to today.
    cfg = Config(root=tmp_path); _put(cfg.inbox / "a.mp4", b"VIDEOBYTES")
    _stub_ffprobe(mocker, 1920, 1080, 12.0)
    led, c = ingest_drops(Ledger.load(cfg), cfg)
    s = next(iter(led.sources.values()))
    assert s.state is SourceState.catalogued and s.sha256 and s.width == 1920 and s.height == 1080
    landed = list(cfg.sources.glob("src_*"))
    assert len(landed) == 1 and landed[0].read_bytes() == b"VIDEOBYTES"   # complete file at the final dest
    assert not list(cfg.sources.glob("*.tmp")), "an atomic-staging .tmp sibling leaked into sources/"
    assert c.added == 1


# ---- WS-I1 Task 3 (ING-7): probe-fail degraded_reason + reprobe ----
def test_probe_failure_catalogues_degraded_then_reprobes(tmp_path, mocker):
    # ING-7: a first-pass probe TIMEOUT (returns 0×0) must NOT freeze a clean 0×0 source. It catalogues with
    # degraded_reason='probe_failed'; a LATER pass with a working probe fills real dimensions + clears the flag.
    cfg = Config(root=tmp_path); _put(cfg.inbox / "a.mp4", b"V")
    recovered = {"ok": False}
    def run(cmd, **kw):
        if any("codec_type" in str(a) for a in cmd):
            return subprocess.CompletedProcess(cmd, 0, "video\n", "")
        if recovered["ok"]:
            return subprocess.CompletedProcess(cmd, 0, "1080\n1920\n5.0\n", "")
        return subprocess.CompletedProcess(cmd, 0, "0\n0\n0.0\n", "")
    mocker.patch("fanops.media_probe.subprocess.run", side_effect=run)
    with Ledger.transaction(cfg) as led:
        ingest_drops(led, cfg)
    s = next(iter(Ledger.load(cfg).sources.values()))
    assert s.width == 0 and s.degraded_reason == "probe_failed"
    recovered["ok"] = True
    with Ledger.transaction(cfg) as led:
        ingest_drops(led, cfg)                                        # re-probe pass
    s2 = next(iter(Ledger.load(cfg).sources.values()))
    assert s2.width == 1080 and s2.height == 1920 and s2.degraded_reason is None
    assert "reprobe_ok" in cfg.log_path.read_text()

def test_clean_probe_sets_no_degraded_reason(tmp_path, mocker):
    # non-regression: a successful probe leaves degraded_reason None (byte-identical to today).
    cfg = Config(root=tmp_path); _put(cfg.inbox / "a.mp4", b"V")
    _stub_ffprobe(mocker, 1920, 1080, 12.0)
    led, _ = ingest_drops(Ledger.load(cfg), cfg)
    assert next(iter(led.sources.values())).degraded_reason is None

def test_a_redrop_puts_a_missing_source_file_back(tmp_path, mocker):
    """NEGATIVE CONTROL. A known source whose working copy was gone from sources/ never came back: the re-drop
    matched it by sha256, was archived as a duplicate, and nothing copied it (Dec 21: 9 live sources had no file;
    15 moments could not render and 11 hookless clips could not re-render). The same bytes dropped again, under
    any name, now put the file back at the path the ledger names. No second source is minted."""
    _stub_ffprobe(mocker, 1080, 1920, 5.0)
    cfg = Config(root=tmp_path); _put(cfg.inbox / "show.MP4", b"SAME")
    with Ledger.transaction(cfg) as led:
        ingest_drops(led, cfg)
    src = next(iter(Ledger.load(cfg).sources.values()))
    assert src.meta["inbox_name"] == "show.MP4"
    Path(src.source_path).unlink()
    _put(cfg.inbox / "copy of show.mp4", b"SAME")
    with Ledger.transaction(cfg) as led:
        _, counts = ingest_drops(led, cfg)
    assert Path(src.source_path).read_bytes() == b"SAME"
    assert list(Ledger.load(cfg).sources) == [src.id] and counts.deduped == 1
    assert not (cfg.inbox / "copy of show.mp4").exists()
    recs = [json.loads(line) for line in cfg.log_path.read_text().splitlines() if '"source_restored"' in line]
    assert [(r["unit_id"], r["path"]) for r in recs] == [(src.id, src.source_path)]

def test_a_restore_that_cannot_copy_leaves_the_drop_in_the_inbox(tmp_path, mocker):
    # The drop may be the only copy left: a failed restore never archives it, so the next scan tries again.
    _stub_ffprobe(mocker, 1080, 1920, 5.0)
    cfg = Config(root=tmp_path); _put(cfg.inbox / "a.mp4", b"SAME")
    with Ledger.transaction(cfg) as led:
        ingest_drops(led, cfg)
    src = next(iter(Ledger.load(cfg).sources.values()))
    Path(src.source_path).unlink()
    _put(cfg.inbox / "b.mp4", b"SAME")
    mocker.patch("fanops.ingest.shutil.copy2", side_effect=OSError("disk full"))
    with Ledger.transaction(cfg) as led:
        _, counts = ingest_drops(led, cfg)
    assert counts.skipped == 1 and (cfg.inbox / "b.mp4").exists() and not Path(src.source_path).exists()
    log = cfg.log_path.read_text()
    assert "copy_failed" in log and "source_restored" not in log

def test_native_ingest_skips_still_photos(tmp_path):
    # L06: native inbox stills (jpg/png/heic) must NOT be catalogued — skip + archive.
    cfg = Config(root=tmp_path); _put(cfg.inbox / "snap.jpg", b"JPG")
    led, counts = ingest_drops(Ledger.load(cfg), cfg, origin_kind="native")
    assert len(led.sources) == 0 and counts.skipped == 1
    assert not (cfg.inbox / "snap.jpg").exists()
