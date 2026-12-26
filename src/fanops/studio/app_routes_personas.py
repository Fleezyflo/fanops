"""The Personas page: list, add, edit, delete, and link an account."""

from __future__ import annotations

from flask import render_template, request

from fanops.config import Config
from fanops.persona_directives import lever_catalog
from fanops.persona_store import Levers
from fanops.studio import personas as studio_personas
from fanops.studio import views
from fanops.studio.actions_common import ActionResult
from fanops.studio.app_request import Routes, acted

# The levers of a persona as the page shows them: the options of each, and what an option does (`lever_catalog`).
_CATALOG = lever_catalog()
_LEVERS = {lv["key"]: [o["value"] for o in lv["options"]] for lv in _CATALOG if lv["options"]}
_LEVER_EFFECTS = {lv["key"]: {o["value"]: o["effect"] for o in lv["options"]} for lv in _CATALOG}


def _levers_form() -> Levers:
    """The form's fields that say which moments to pick."""
    form = request.form
    return {
        "content_focus": form.get("content_focus", ""),
        "cut_policy": form.getlist("cut_policy"),
        "selection_scope": form.get("selection_scope", ""),
        "intensity": form.get("intensity", ""),
    }


def _page(cfg: Config, template: str, result: ActionResult | None = None) -> str:
    return render_template(
        template,
        page=views.personas_page(cfg),
        levers=_LEVERS,
        effects=_LEVER_EFFECTS,
        lever_ref=_CATALOG,
        result=result,
        tab="personas",
    )


def _personas_panel(cfg: Config, result: ActionResult) -> str:
    return _page(cfg, "_personas_panel.html", acted(result))


def personas_view(cfg: Config) -> str:
    return _page(cfg, "personas.html")


def do_personas_add(cfg: Config) -> str:
    form = request.form
    return _personas_panel(
        cfg, studio_personas.create_persona(cfg, form.get("name", ""), form.get("voice", ""), **_levers_form())
    )


def do_personas_edit(cfg: Config) -> str:
    form = request.form
    return _personas_panel(
        cfg,
        studio_personas.edit_persona(
            cfg, form.get("id", ""), form.get("name", ""), form.get("voice", ""), **_levers_form()
        ),
    )


def do_personas_delete(cfg: Config) -> str:
    return _personas_panel(cfg, studio_personas.delete_persona(cfg, request.form.get("id", "")))


def do_personas_connect(cfg: Config) -> str:
    return _personas_panel(
        cfg, studio_personas.connect_account(cfg, request.form.get("handle", ""), request.form.get("persona_id", ""))
    )


ROUTES: Routes = (
    ("GET", "/personas", personas_view),
    ("POST", "/personas/add", do_personas_add),
    ("POST", "/personas/edit", do_personas_edit),
    ("POST", "/personas/delete", do_personas_delete),
    ("POST", "/personas/connect", do_personas_connect),
)
