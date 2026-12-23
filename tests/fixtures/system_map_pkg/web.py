"""A Flask app with two routes, one template and one filter."""

from flask import Flask, render_template

from system_map_pkg import pipeline
from system_map_pkg.helpers import shout


def picture_url(pid):
    """The address of a post's picture, as the page shows it."""
    return f"/picture/{pid}"


def create_app(led):
    """Build the app."""
    app = Flask(__name__)
    app.jinja_env.filters["shout"] = shout

    @app.post("/go/<pid>")
    def do_go(pid):
        """Approve one post, then show the page."""
        pipeline.approve(led, pid)
        return render_template("page.html", pid=pid, picture=picture_url(pid))

    @app.get("/picture/<pid>")
    def picture(pid):
        """Send one picture."""
        return pid

    @app.get("/")
    def home():
        """The start page, which only the menu macro links to."""
        return ""

    return app
