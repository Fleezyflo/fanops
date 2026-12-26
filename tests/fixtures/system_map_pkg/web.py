"""A Flask app with three routes, one template and one filter."""

from functools import partial

from flask import Flask, render_template

from system_map_pkg import pipeline
from system_map_pkg.helpers import shout


def picture_url(pid):
    """The address of a post's picture, as the page shows it."""
    return f"/picture/{pid}"


def do_go(led, pid):
    """Approve one post, then show the page."""
    pipeline.approve(led, pid)
    return render_template("page.html", pid=pid, picture=picture_url(pid))


def picture(led, pid):
    """Send one picture."""
    return pid


def home(led):
    """The start page, which only the menu macro links to."""
    return ""


ROUTES = (
    ("POST", "/go/<pid>", do_go),
    ("GET", "/picture/<pid>", picture),
    ("GET", "/", home),
)


def add(sub):
    """This module adds nothing to the command line."""


def create_app(led):
    """Build the app."""
    app = Flask(__name__)
    app.jinja_env.filters["shout"] = shout
    for method, path, view in ROUTES:
        app.add_url_rule(path, view.__name__, partial(view, led), methods=[method])
    return app
