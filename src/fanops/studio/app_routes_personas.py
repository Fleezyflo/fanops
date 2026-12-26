"""The Personas page: list, add, edit, delete, and link an account."""

from __future__ import annotations

from flask import render_template, request

from fanops.persona_directives import lever_catalog
from fanops.studio import personas as studio_personas
from fanops.studio import views
from fanops.studio.app_request import acted

# The levers of a persona as the page shows them: the options of each, and what an option does (`lever_catalog`).
_CATALOG = lever_catalog()
_LEVERS = {lv["key"]: [o["value"] for o in lv["options"]] for lv in _CATALOG if lv["options"]}
_LEVER_EFFECTS = {lv["key"]: {o["value"]: o["effect"] for o in lv["options"]} for lv in _CATALOG}


def _levers_form() -> dict:
    """The form's fields that say which moments to pick."""
    text = {k: request.form.get(k, "") for k in ("content_focus", "selection_scope", "intensity")}
    return {**text, "cut_policy": request.form.getlist("cut_policy")}


def register_personas_routes(app, cfg):
    def _page(template, result=None):
        return render_template(
            template,
            page=views.personas_page(cfg),
            levers=_LEVERS,
            effects=_LEVER_EFFECTS,
            lever_ref=_CATALOG,
            result=result,
            tab="personas",
        )

    def _personas_panel(result):
        return _page("_personas_panel.html", acted(result))

    @app.get("/personas")
    def personas_view():
        return _page("personas.html")

    @app.post("/personas/add")
    def do_personas_add():
        form = request.form
        return _personas_panel(
            studio_personas.create_persona(cfg, form.get("name", ""), form.get("voice", ""), **_levers_form())
        )

    @app.post("/personas/edit")
    def do_personas_edit():
        form = request.form
        return _personas_panel(
            studio_personas.edit_persona(
                cfg, form.get("id", ""), form.get("name", ""), form.get("voice", ""), **_levers_form()
            )
        )

    @app.post("/personas/delete")
    def do_personas_delete():
        return _personas_panel(studio_personas.delete_persona(cfg, request.form.get("id", "")))

    @app.post("/personas/connect")
    def do_personas_connect():
        return _personas_panel(
            studio_personas.connect_account(cfg, request.form.get("handle", ""), request.form.get("persona_id", ""))
        )
