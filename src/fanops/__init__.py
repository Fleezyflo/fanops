"""FanOps: cuts clips from long videos and posts them to fan accounts.

The version stands in pyproject.toml. `__version__` is read from the installed package."""

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _package_version

try:
    __version__ = _package_version("fanops")
except PackageNotFoundError:  # a checkout that is not installed; no release has such a version
    __version__ = "0.0.0+uninstalled"
