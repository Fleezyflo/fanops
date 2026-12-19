# tests/test_internal_prints_routed.py — MOL-358: internal prints route through get_logger, not stdout.
from __future__ import annotations
import ast
import json
from pathlib import Path

from fanops.config import Config

# The nine internal modules scoped by MOL-358 (cli.py's 118 user-facing prints stay untouched).
_INTERNAL_MODULES = (
    "learn_doctor.py",
    "fanops_hashtags.py",
    "stitch_render.py",
    "clip.py",
    "variant_amplify.py",
    "pipeline.py",
    "compose.py",
    "lever_docs.py",
    "ledger.py",
)
_CLI_PRINT_COUNT = 177  # -5 the retired backend's cutover harness: the four `fanops cutover` JSON lines and the CutoverError refusal on stderr; prior 182 # -1 cmd_autopilot: its responder line went with FANOPS_RESPONDER; prior 183 # +2 cmd_retag_live: the in-place retag result as JSON, and its refusal on stderr; prior 181 # +2 cmd_repost: the bulk re-post result as JSON, and its refusal on stderr; prior 179 # CPDP-WP3: studio launch dropped for-line prints over health.ensure_up log list (the bare lifecycle ensure_up); prior 177 # +4 MOL-965 WP1 severity honesty: cmd_health surfaces FAIL/UNKNOWN/WARN check lines (+3); cmd_autopilot prints readiness when deps fail severity without a failed check (+1); prior 173 (+1 studio --app refuse/open path; prior 172 (+3 ::1 foreign-listener REFUSED lines on studio start; prior 169 (stderr): an operator who types the
# bare verb must be TOLD why it refused and which flag to use instead — a user-facing refusal exactly like
# cmd_reframe's --dry-run guard, NOT an internal diagnostic. (`posts census-retired` adds none: its whole
# report lives in fanops/stranded_posts.py.)  # +B11 cmd_doctor dep lines (+2); +studio --install/--uninstall + resident-loaded guard + MOL-223 wipe verb; +3 cmd_up (user-facing bring-up report — like cmd_daemon/cmd_autopilot); +2 root-divergence WARN + daemon-status two-roots line (user-facing operator diagnostics); +11 cmd_reframe (user-facing read-only report: the --dry-run refusal, the JSON manifest, and the per-class / root-cause / protected-root / go-no-go lines — an operator report exactly like cmd_doctor's, NOT an internal diagnostic); +7 _reframe_mutation (the MUTATION verbs' operator report: the exactly-one-verb refusal, --status/--rollback/--cleanup/--apply JSON, the missing/partial-manifest refusals, and the NOT-CLEAN alarm — an operator MUST see what a migration did to their corpus); +3 cmd_canary (operator-facing report for the isolated canary verbs — the unknown-subcommand refusal + the failure line to stderr + the JSON result to stdout — exactly like cmd_reframe/cmd_doctor, NOT an internal diagnostic)
_SRC = Path(__file__).resolve().parents[1] / "src" / "fanops"


def _print_call_nodes(path: Path) -> list[ast.Call]:
    tree = ast.parse(path.read_text())
    return [n for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(getattr(n.func, "id", None), str) and n.func.id == "print"]


def test_internal_modules_have_no_print_calls():
    offenders: list[str] = []
    for name in _INTERNAL_MODULES:
        nodes = _print_call_nodes(_SRC / name)
        if nodes:
            offenders.append(f"{name}:{nodes[0].lineno}")
    assert offenders == [], f"internal print() remain: {offenders}"


def test_cli_print_count_unchanged():
    assert len(_print_call_nodes(_SRC / "cli.py")) == _CLI_PRINT_COUNT


def _log_records(cfg: Config) -> list[dict]:
    if not cfg.log_path.exists():
        return []
    return [json.loads(line) for line in cfg.log_path.read_text().splitlines() if line.strip()]


def test_learn_doctor_emits_structured_report(tmp_path, monkeypatch):
    from fanops.learn_doctor import cmd_learn_doctor
    from fanops.ledger import Ledger
    from fanops.models import Post, PostState, Platform
    monkeypatch.setenv("FANOPS_POSTER", "zernio")
    monkeypatch.setenv("ZERNIO_API_KEY", "sk-test")
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_post(Post(id="p1", parent_id="c", account="a", account_id="1",
                      platform=Platform.instagram, caption="x", state=PostState.published,
                      submission_id="s_A", public_url="https://www.instagram.com/p/p1/"))
    led.save()
    rows = [{"postSubmissionId": "s_A", "metrics": {"reach": 42}, "_raw_labels": ["Reach"]}]
    assert cmd_learn_doctor(cfg, list_posts=lambda w: rows) == 0
    recs = _log_records(cfg)
    assert any(r["stage"] == "learn_doctor" and r["outcome"] == "report" and r["verdict"] == "PASS" for r in recs)


def test_hashtags_refresh_aborted_logs_structured(tmp_path, monkeypatch):
    from fanops.hashtag_refresh import cmd_hashtags_refresh
    monkeypatch.setenv("FANOPS_IG_SCRAPE_USER", "u")
    cfg = Config(root=tmp_path)
    assert cmd_hashtags_refresh(cfg) == 2
    recs = _log_records(cfg)
    assert any(r["stage"] == "hashtags" and r["outcome"] == "refresh_aborted" and r["level"] == "error" for r in recs)


def test_ledger_cascade_unlink_failure_logs(tmp_path, monkeypatch):
    from fanops.ledger import Ledger
    from fanops.models import Source, Moment, Clip, Post, PostState, ClipState, Platform
    cfg = Config(root=tmp_path)
    led = Ledger.load(cfg)
    led.add_source(Source(id="s", source_path="/x"))
    led.add_moment(Moment(id="m", parent_id="s", content_token="A", start=0, end=2, reason="a"))
    f = tmp_path / "bad.mp4"
    f.write_bytes(b"x")
    led.add_clip(Clip(id="c", parent_id="m", path=str(f), state=ClipState.rendered))
    led.add_post(Post(id="p", parent_id="c", account="a", account_id="1",
                      platform=Platform.instagram, caption="x", state=PostState.rejected,
                      public_url="https://www.instagram.com/p/p/"))
    monkeypatch.setattr("os.remove", lambda p: (_ for _ in ()).throw(OSError("perm denied")))
    led.reconcile_moments("s", {})
    led.save()                                                  # M22: unlink + logging happen at post-commit drain
    recs = _log_records(cfg)
    assert any(r["stage"] == "ledger" and r["outcome"] == "cascade_unlink_failed" for r in recs)
