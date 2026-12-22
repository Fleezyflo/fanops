"""Studio "Personas" actions (A2): create / edit / delete a first-class Persona and connect
accounts to it — ENTIRELY in the browser (no personas.json / accounts.json
hand-edit). A thin operator-facing surface over the A1 core writers (fanops.personas) + the account
link writer (accounts.link_persona); every function returns an ActionResult (ok/error/detail) and
NEVER raises into a 500, so the htmx panel always renders an inline ✓/✗. Mirrors golive.py exactly:
validate at the boundary, translate ValueError/KeyError into a one-line error, return a clean result."""

from __future__ import annotations

from fanops import persona_directives, persona_store
from fanops import personas as core
from fanops.accounts import link_persona as _link_persona
from fanops.config import Config
from fanops.errors import CONTROL_FILE_ERRORS, CONTROL_WRITE_ERRORS, fail_open
from fanops.log import get_logger
from fanops.studio.actions_common import ActionResult

_NICHE_OMIT = object()  # edit without a niche field preserves the stored niche


def _parse_niche(raw: str) -> list[str]:
    """Split the niche form value on commas and newlines ONLY. Whitespace is not a separator — an entry
    with an inner space stays one token and is refused at the store by tag_defect (no silent join/split)."""
    out: list[str] = []
    for part in (raw or "").replace(",", "\n").splitlines():
        s = part.strip()
        if s:
            out.append(s)
    return out


def preview_compose(cfg: Config, form) -> ActionResult:
    """LIVE TRANSLATION — given the in-progress (UNSAVED) editor form, return what the persona compiles to
    (core.compose_breakdown): the exact casting/hook/caption directives + cut + lead tags, decomposed to the
    lever, with override-shadow + no-op flags. Builds a TRANSIENT Persona from the form — it NEVER calls the
    persisting writers, so personas.json is untouched. An existing persona's curated corpus (not a form field)
    is merged in by `id` so the lead tags are accurate. A bad lever value -> a clean one-line error, never a
    500. `form` is a Werkzeug MultiDict (or any object with .get/.getlist). The five clean levers only:
    voice, cut_policy, intensity, hook_angle, niche (+ the saved corpus); hidden legacy fields on disk are
    preserved when editing an existing persona. The cut is DERIVED from cut_policy."""
    try:
        from fanops.personas import CUT_POLICY, INTENSITY

        def _enum(value, allowed, label):
            v = (value or "").strip()
            if v and v not in allowed:
                raise ValueError(f"unknown {label}: {v}")
            return v or None

        pid = (form.get("id") or "").strip()
        corpus: list = []
        saved = None
        if pid:  # an existing persona keeps its curated corpus (not a form field)
            with fail_open("studio.personas.preview_compose"):
                saved = core.Personas.load(cfg).get(pid)
                if saved is not None:
                    corpus = list(saved.hashtag_corpus)
        policy = [c for c in form.getlist("cut_policy") if c]
        for c in policy:
            if c not in CUT_POLICY:
                raise ValueError(f"unknown cut_policy: {c}")
        niche_raw = (form.get("niche") or "").strip()
        niche_v = _parse_niche(niche_raw) if niche_raw else (list(saved.niche) if saved and saved.niche else [])
        per = core.Persona(
            id=(pid or "preview"),
            voice=form.get("voice", ""),
            hashtag_corpus=corpus,
            niche=niche_v,
            content_focus=saved.content_focus if saved else None,
            cut_policy=policy,
            selection_scope=saved.selection_scope if saved else None,
            hook_angle=(form.get("hook_angle") or "").strip() or None,
            intensity=_enum(form.get("intensity"), INTENSITY, "intensity"),
        )
    except ValueError as exc:
        return ActionResult(ok=False, error=str(exc))
    except CONTROL_FILE_ERRORS as exc:
        get_logger(cfg)("personas", "-", "compose_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"could not compose: {str(exc)[:160]}")
    return ActionResult(ok=True, detail=persona_directives.compose_breakdown(cfg, per))


def create_persona(
    cfg: Config,
    name: str,
    voice: str = "",
    content_focus: str = "",
    cut_policy=None,
    selection_scope: str = "",
    hook_angle: str = "",
    intensity: str = "",
    niche: str = "",
) -> ActionResult:
    """Create a NEW persona from the clean levers (voice + content_focus/cut_policy/selection_scope/hook_angle) plus a
    required declared niche. The corpus is curated on the card, genre via Research. Validates a non-blank
    name + niche + each lever value at the A1 write boundary; a duplicate id / unknown lever / blank name
    / empty niche -> a clean one-line error, never a 500. The cut (length) is DERIVED from cut_policy."""
    try:
        pid = persona_store.add_persona(
            cfg,
            name=name,
            voice=voice,
            content_focus=content_focus,
            cut_policy=cut_policy,
            selection_scope=selection_scope,
            hook_angle=hook_angle,
            intensity=intensity,
            niche=_parse_niche(niche),
        )
    except ValueError as exc:  # blank name / empty niche / unknown lean or lever / duplicate id
        return ActionResult(ok=False, error=str(exc))
    except CONTROL_WRITE_ERRORS as exc:
        get_logger(cfg)("personas", name, "create_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"could not create persona: {str(exc)[:160]}")
    return ActionResult(ok=True, detail={"created": pid})


def edit_persona(
    cfg: Config,
    pid: str,
    name: str = "",
    voice: str = "",
    cut_policy=None,
    hook_angle: str = "",
    intensity: str = "",
    niche=_NICHE_OMIT,
) -> ActionResult:
    """Save edits to the five Studio knobs (name/voice + cut_policy/intensity/hook_angle/niche).
    The edit form is AUTHORITATIVE for those fields: an unchecked/blank lever CLEARS it. Hidden legacy fields
    (content_focus, selection_scope, etc.) are NOT in the form — update_persona leaves them untouched. The cut
    (length) is DERIVED from cut_policy. Unknown id / unknown lever / blank name -> a clean one-line error.
    Niche is omitted (_NICHE_OMIT) unless the caller passes it — partial edits keep the stored niche."""
    pid = (pid or "").strip()
    if not pid:
        return ActionResult(ok=False, error="no persona selected")
    try:
        upd = {
            "name": name,
            "voice": voice,
            "cut_policy": cut_policy or [],
            "hook_angle": hook_angle,
            "intensity": intensity,
        }
        if niche is not _NICHE_OMIT:
            upd["niche"] = _parse_niche(niche)
        persona_store.update_persona(cfg, pid, **upd)
    except KeyError:
        return ActionResult(ok=False, error=f"no such persona: {pid}")
    except ValueError as exc:  # unknown lean or lever / blank name
        return ActionResult(ok=False, error=str(exc))
    except CONTROL_WRITE_ERRORS as exc:
        get_logger(cfg)("personas", pid, "edit_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"could not save {pid}: {str(exc)[:160]}")
    return ActionResult(ok=True, detail={"saved": pid})


def delete_persona(cfg: Config, pid: str) -> ActionResult:
    """Delete a persona. Accounts still linked keep the dangling id (load hydration falls open to their
    inline persona — never crashes). Unknown id / blank -> a clean one-line error."""
    pid = (pid or "").strip()
    if not pid:
        return ActionResult(ok=False, error="no persona selected")
    try:
        persona_store.delete_persona(cfg, pid)
    except KeyError:
        return ActionResult(ok=False, error=f"no such persona: {pid}")
    except (*CONTROL_WRITE_ERRORS, ValueError) as exc:
        get_logger(cfg)("personas", pid, "delete_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"could not delete {pid}: {str(exc)[:160]}")
    return ActionResult(ok=True, detail={"deleted": pid})


def connect_account(cfg: Config, handle: str, persona_id: str) -> ActionResult:
    """Connect ONE account to a persona (set Account.persona_id). A BLANK persona_id DISCONNECTS (the
    account's inline persona/tag_lean stand again). A non-blank id is checked to EXIST at call time
    (BEST-EFFORT, not transactional — a concurrent delete between the check and the link could leave a
    dangling id; harmless, since load hydration falls open to the inline persona). Unknown handle ->
    a clean one-line error."""
    handle = (handle or "").strip()
    pid = (persona_id or "").strip()
    if not handle:
        return ActionResult(ok=False, error="no account selected")
    if pid and core.Personas.load(cfg).get(pid) is None:
        return ActionResult(ok=False, error=f"no such persona: {pid}")
    try:
        _link_persona(cfg, handle, pid)
    except KeyError:
        return ActionResult(ok=False, error=f"no such account: {handle}")
    except (*CONTROL_WRITE_ERRORS, ValueError) as exc:
        get_logger(cfg)("personas", handle, "connect_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"could not connect {handle}: {str(exc)[:160]}")
    return ActionResult(ok=True, detail={"handle": handle, "persona_id": pid or None})


def set_niche(cfg: Config, pid: str, niche: str = "") -> ActionResult:
    """Save territory seed tags — `Persona.niche`. The ONLY Layer A search root (MOL-637); the next pass
    searches on these, so this is the operator's most direct lever over which hashtags get discovered and
    measured for this persona. Parse is comma/newline only; store validation refuses defective entries."""
    pid = (pid or "").strip()
    if not pid:
        return ActionResult(ok=False, error="no persona selected")
    try:
        persona_store.update_persona(cfg, pid, niche=_parse_niche(niche))
    except KeyError:
        return ActionResult(ok=False, error=f"no such persona: {pid}")
    except ValueError as exc:
        return ActionResult(ok=False, error=str(exc))
    except CONTROL_WRITE_ERRORS as exc:
        get_logger(cfg)("personas", pid, "set_niche_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"could not save the niche: {str(exc)[:160]}")
    return ActionResult(ok=True, detail={"persona": pid, "niche": _parse_niche(niche)})


def run_migration(cfg: Config) -> ActionResult:
    """One-click: lift every account's inline persona string into a first-class Persona and link it
    (idempotent). The bridge from the brief-seeded persona strings to editable, connectable records."""
    try:
        out = persona_store.migrate_from_accounts(cfg)
    except (*CONTROL_WRITE_ERRORS, LookupError, TypeError, ValueError) as exc:
        get_logger(cfg)("personas", "-", "migration_failed", err=str(exc)[:160])
        return ActionResult(ok=False, error=f"migration failed: {str(exc)[:160]}")
    return ActionResult(ok=True, detail=out)
