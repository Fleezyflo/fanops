"""Functions the other modules reach in ways a search by name misses."""

import os


def f():
    """Imported under another name."""


def lazy_target():
    """Imported inside the function that calls it."""


def handle_a(cfg):
    """Called only from the lambda in pipeline.HANDLERS."""
    return cfg


def on_event(cfg):
    """Called only by a name that is put together at run time."""
    return cfg


def shout(text):
    """Registered as a Jinja filter."""
    return text.upper()


def gated():
    """Called only when FANOPS_X is on."""


def without_the_switch():
    """Called only when FANOPS_X is off."""


def behind_a_setting():
    """Called only when Settings.FANOPS_SWITCH is on."""


def greeting():
    """Reads a name that is not set and has a default in the code: nothing here is switched off."""
    return os.environ.get("FANOPS_NAME") or "friend"


def only_tested():
    """Called only by a test."""


def unreachable():
    """Called by nothing."""
