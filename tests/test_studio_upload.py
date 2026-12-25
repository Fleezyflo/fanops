# tests/test_studio_upload.py — browser-complete ingestion (M1): the operator uploads raw video in the
# Run tab → it streams into 01_inbox → the existing "Ingest inbox" catalogues it. Untrusted multipart
# input crossing a system boundary, so the path-safety + size-cap gates are tested hard.
import io
import subprocess
from pathlib import Path

from fanops.config import Config
from fanops.studio import actions_run
from tests.fakes import FakeHost, probes


class _Up:  # a minimal FileStorage stand-in for action-level tests
    def __init__(self, name, data=b"VIDEOBYTES"):
        self.filename = name
        self.stream = io.BytesIO(data)

    def save(self, dst):
        Path(dst).write_bytes(self.stream.getvalue())


def _client(cfg):
    from fanops.studio.app import create_app

    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app.test_client()


def _cfg(tmp_path, ffprobe=None):
    """No program has a file open, and `ffprobe` (its own when None) sees a video in every file."""
    return Config(tmp_path, host=FakeHost(run={"lsof": 1, "ffprobe": ffprobe or probes(1080, 1920, 5.0)}))


def _hangs_on(name):
    def ffprobe(argv, **kw):
        if name in argv[-1]:
            raise subprocess.TimeoutExpired(argv, 30)
        return probes(1080, 1920, 5.0)(argv, **kw)

    return ffprobe


# ---- Task 1: validation (video ext + traversal) ----
def test_save_uploads_rejects_traversal_name(tmp_path):
    cfg = Config(root=tmp_path)
    res = actions_run.save_uploads(cfg, [_Up("../../evil.mp4")], probe=False)
    assert res.detail["skipped"] and not res.detail["saved"]
    assert not (cfg.base.parent / "evil.mp4").exists()  # nothing escaped 01_inbox/


def test_save_uploads_rejects_non_video_ext(tmp_path):
    cfg = Config(root=tmp_path)
    res = actions_run.save_uploads(cfg, [_Up("notes.txt")], probe=False)
    assert res.detail["skipped"] and not res.detail["saved"]
    assert not (cfg.inbox / "notes.txt").exists()


def test_save_uploads_empty_selection(tmp_path):
    assert actions_run.save_uploads(Config(root=tmp_path), []).ok is False


def test_save_uploads_drops_empty_file_parts(tmp_path):
    # a multipart form submitted with no file chosen sends a part with filename="" — not an error, just empty
    cfg = Config(root=tmp_path)
    assert actions_run.save_uploads(cfg, [_Up("")], probe=False).ok is False


def test_save_uploads_all_skipped_is_not_ok(tmp_path):
    # every file rejected → ok is False (a green "0 saved" would be a false positive), detail still carries counts
    cfg = Config(root=tmp_path)
    res = actions_run.save_uploads(cfg, [_Up("notes.txt"), _Up("readme.md")], probe=False)
    assert res.ok is False and res.detail["saved"] == [] and len(res.detail["skipped"]) == 2


def test_save_uploads_caps_overlong_filename(tmp_path):
    # a 300-char name must NOT raise an OSError (which would embed the fs path in a skip reason) — cap it
    cfg = Config(root=tmp_path)
    res = actions_run.save_uploads(cfg, [_Up("a" * 300 + ".mp4")], probe=False)
    assert res.ok and res.detail["saved"]
    landed = list(cfg.inbox.glob("*.mp4"))
    assert len(landed) == 1 and len(landed[0].name.encode()) <= 255  # within NAME_MAX, extension preserved
    assert not list(cfg.inbox.glob("*.uploadpart"))


# ---- Task 2: stream to temp + atomic os.replace into the inbox ----
def test_save_uploads_lands_video_in_inbox(tmp_path):
    cfg = Config(root=tmp_path)
    res = actions_run.save_uploads(cfg, [_Up("clip.mp4")], probe=False)
    assert res.ok and res.detail["saved"] == ["clip.mp4"]
    assert (cfg.inbox / "clip.mp4").read_bytes() == b"VIDEOBYTES"


def test_save_uploads_multiple_files(tmp_path):
    cfg = Config(root=tmp_path)
    res = actions_run.save_uploads(cfg, [_Up("a.mp4"), _Up("b.mov")], probe=False)
    assert sorted(res.detail["saved"]) == ["a.mp4", "b.mov"]
    assert (cfg.inbox / "a.mp4").exists() and (cfg.inbox / "b.mov").exists()


def test_save_uploads_and_ingest_chains_ingest_in_one_call(tmp_path):
    # M5 auto-ingest: a successful upload immediately catalogues — no second 'Ingest inbox' click.
    from fanops.ledger import Ledger

    cfg = _cfg(tmp_path)
    res = actions_run.save_uploads_and_ingest(cfg, [_Up("clip.mp4")])
    assert res.ok and res.detail["saved"] == ["clip.mp4"]
    assert res.detail["sources"] == 1
    assert (cfg.inbox / ".ingested" / "clip.mp4").exists()
    assert len(Ledger.load(cfg).sources) == 1


def test_save_uploads_and_ingest_skips_ingest_when_nothing_saved(tmp_path):
    # a rejected upload (non-video) short-circuits — nothing landed, so no ingest pass is run.
    cfg = Config(root=tmp_path)
    res = actions_run.save_uploads_and_ingest(cfg, [_Up("notes.txt")])
    assert res.ok is False
    from fanops.ledger import Ledger

    assert len(Ledger.load(cfg).sources) == 0
    assert not (cfg.inbox / "notes.txt").exists()


def test_no_uploadpart_left_after_success(tmp_path):
    cfg = Config(root=tmp_path)
    actions_run.save_uploads(cfg, [_Up("a.mp4")], probe=False)
    assert not list(cfg.inbox.glob("*.uploadpart"))  # temp swapped in, none orphaned


def test_save_uploads_same_file_twice_is_idempotent_at_ingest(tmp_path):
    cfg = _cfg(tmp_path)
    actions_run.save_uploads(cfg, [_Up("dup.mp4", b"SAMEBYTES")], probe=False)  # 1st upload
    actions_run.save_uploads(
        cfg, [_Up("dup.mp4", b"SAMEBYTES")], probe=False
    )  # 2nd identical → disambiguated dest (ING-4: never clobber)
    assert len(list(cfg.inbox.glob("*.mp4"))) == 2  # both land (no os.replace over a sibling)
    assert actions_run.catalogue_inbox(cfg).detail["sources"] == 1  # SHA256 dedup → catalogued once


# ---- Task 3: optional probe pre-check, ToolchainMissing-safe ----
def test_save_uploads_skips_audio_only_when_probing(tmp_path):
    cfg = _cfg(tmp_path, probes(video=lambda path: False))
    res = actions_run.save_uploads(cfg, [_Up("audio.mp4")], probe=True)
    assert res.detail["skipped"] and not res.detail["saved"]
    assert not (cfg.inbox / "audio.mp4").exists()  # removed after the probe rejected it


def test_save_uploads_keeps_bytes_when_probe_unavailable(tmp_path):
    # A per-file ffprobe timeout must not delete the staged upload — the operator can retry.
    cfg = _cfg(tmp_path, _hangs_on("clip.mp4"))
    res = actions_run.save_uploads(cfg, [_Up("clip.mp4", b"KEEPME")], probe=True)
    assert not res.ok and res.detail["skipped"] == [("clip.mp4", "probe unavailable — retry")]
    part = cfg.inbox / "clip.mp4.uploadpart"
    assert part.exists() and part.read_bytes() == b"KEEPME"
    assert not (cfg.inbox / "clip.mp4").exists()


def test_save_uploads_still_probes_later_files_after_probe_unavailable(tmp_path):
    # The probe flag must not be shadowed by a per-file result — later files still get checked.
    cfg = _cfg(tmp_path, _hangs_on("hung.mp4"))
    res = actions_run.save_uploads(cfg, [_Up("hung.mp4", b"HUNG"), _Up("ok.mp4", b"OK")], probe=True)
    assert res.ok and res.detail["saved"] == ["ok.mp4"]
    assert res.detail["skipped"] == [("hung.mp4", "probe unavailable — retry")]
    assert (cfg.inbox / "hung.mp4.uploadpart").read_bytes() == b"HUNG"
    assert (cfg.inbox / "ok.mp4").read_bytes() == b"OK"


def test_save_uploads_probes_uploadpart_before_promote(tmp_path):
    cfg = _cfg(tmp_path)
    res = actions_run.save_uploads(cfg, [_Up("clip.mp4")], probe=True)
    assert res.ok and res.detail["saved"] == ["clip.mp4"]
    assert cfg.host.ran and cfg.host.ran[0][-1].endswith(".uploadpart")
    assert (cfg.inbox / "clip.mp4").exists()


# NB ffprobe-absent-during-probe is covered by test_save_uploads_rejects_unverifiable_when_ffprobe_absent
# (ING-9): an unverifiable upload is REJECTED, not kept — keeping it would later abort the native ingest pass.


# ---- Task 4: POST /run/upload route + MAX_CONTENT_LENGTH cap + oversize handler ----
def test_upload_route_lands_file_then_ingest_catalogues(tmp_path):
    cfg = _cfg(tmp_path)
    r = _client(cfg).post(
        "/run/upload", data={"files": (io.BytesIO(b"VID"), "up.mp4")}, content_type="multipart/form-data"
    )
    assert r.status_code == 200 and (cfg.inbox / ".ingested" / "up.mp4").exists()  # auto-ingested → archived (ING-1)
    assert (
        actions_run.catalogue_inbox(cfg).detail["sources"] == 1
    )  # catalogued by the route; a 2nd ingest is an idempotent no-op


def test_upload_route_rejects_oversize_with_clean_panel(tmp_path):
    from fanops.studio.app import create_app

    app = create_app(Config(root=tmp_path))
    app.config.update(TESTING=True)
    app.config["MAX_CONTENT_LENGTH"] = 8  # tiny cap on the CONSTRUCTED app
    r = app.test_client().post(
        "/run/upload", data={"files": (io.BytesIO(b"X" * 64), "big.mp4")}, content_type="multipart/form-data"
    )
    assert r.status_code == 200 and b"too large" in r.data  # 200 so htmx swaps; clean panel, not Flask's HTML


# ---- Task 5: the upload form renders in the Run tab ----
def test_run_route_shows_upload_form(tmp_path):
    from fanops.studio.app import create_app

    app = create_app(Config(root=tmp_path))
    app.config.update(TESTING=True)
    r = app.test_client().get("/run")
    assert r.status_code == 200 and b'type="file"' in r.data and b">Add</button>" in r.data


def test_save_uploads_rejects_a_photo(tmp_path):
    cfg = Config(root=tmp_path)
    res = actions_run.save_uploads(cfg, [_Up("hold.jpg")], probe=False)
    assert not res.ok and res.detail["skipped"]


# ---- WS-I1 Task 6 (ING-4/9): collision-safe upload dest + reject the unverifiable upload ----
def test_save_uploads_disambiguates_colliding_names(tmp_path):
    # ING-4: two DIFFERENT videos whose sanitized/truncated names collide must BOTH survive — the second
    # must not os.replace over the first. (The inbox name is pure staging; sha identity is downstream.)
    cfg = _cfg(tmp_path)
    actions_run.save_uploads(cfg, [_Up("clip.mp4", b"FIRST")], probe=False)
    actions_run.save_uploads(cfg, [_Up("clip.mp4", b"SECOND")], probe=False)  # same name, different bytes
    landed = sorted(cfg.inbox.glob("*.mp4"))
    assert len(landed) == 2  # both survived (no clobber)
    assert {p.read_bytes() for p in landed} == {b"FIRST", b"SECOND"}
    assert actions_run.catalogue_inbox(cfg).detail["sources"] == 2  # two distinct sha → two sources


def test_save_uploads_rejects_unverifiable_when_ffprobe_absent(tmp_path):
    # ING-9: ffprobe absent → an upload that can't be verified is REJECTED, not kept. Keeping it would later
    # ABORT the whole native ingest pass (ingest_drops raises ToolchainMissingError on the same absent ffprobe).
    cfg = Config(tmp_path, host=FakeHost(run={"ffprobe": None}))
    res = actions_run.save_uploads(cfg, [_Up("clip.mp4")], probe=True)
    assert not res.ok and res.detail["skipped"]  # rejected, not saved
    assert not (cfg.inbox / "clip.mp4").exists()  # nothing left to poison the next ingest
    assert "install ffmpeg" in res.detail["skipped"][0][1]


# ---- WS-I1 Task 7 (ING-8): configurable upload cap ----
def test_upload_cap_is_configurable_via_env(tmp_path):
    from fanops.studio.app import create_app

    app = create_app(Config(root=tmp_path, env={"FANOPS_UPLOAD_MAX_MB": "1"}))
    app.config.update(TESTING=True)
    assert app.config["MAX_CONTENT_LENGTH"] == 1 * 1024 * 1024
    r = app.test_client().post(
        "/run/upload",
        data={"files": (io.BytesIO(b"X" * (2 * 1024 * 1024)), "big.mp4")},
        content_type="multipart/form-data",
    )
    assert r.status_code == 200 and b"too large" in r.data


def test_upload_cap_clamps_bad_env(tmp_path):
    assert Config(root=tmp_path, env={"FANOPS_UPLOAD_MAX_MB": "0"}).upload_max_bytes == 1 * 1024 * 1024
    assert Config(root=tmp_path, env={"FANOPS_UPLOAD_MAX_MB": "notanint"}).upload_max_bytes == 2048 * 1024 * 1024
