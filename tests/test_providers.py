"""The provider registry: the one place that knows who publishes a channel. `get_poster` and `get_media_uploader` resolve
through it, so a new provider is a new entry there and nothing else."""

from pathlib import Path

import pytest

from fanops.config import Config
from fanops.errors import PosterConfigError
from fanops.post import get_media_uploader, get_poster
from fanops.post.providers import PROVIDERS, Provider
from fanops.post.youtube import YouTubePoster
from fanops.post.zernio import ZernioPoster, zernio_upload_media


def test_registry_has_every_backend():
    assert set(PROVIDERS) == {"zernio", "youtube"}
    assert all(isinstance(p, Provider) for p in PROVIDERS.values())


def test_provider_metadata():
    assert PROVIDERS["zernio"].kind == "hosted"
    assert PROVIDERS["youtube"].kind == "direct"


def test_get_poster_delegates_to_same_classes(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "sk"})
    assert isinstance(get_poster(cfg, "zernio"), ZernioPoster)
    assert isinstance(get_poster(cfg, "youtube"), YouTubePoster)


def test_get_media_uploader_delegates(tmp_path):
    cfg = Config(tmp_path, env={})
    assert get_media_uploader(cfg, "zernio") is zernio_upload_media
    assert get_media_uploader(cfg, "youtube")(cfg, Path("/x/y.mp4")) == "file:///x/y.mp4"


@pytest.mark.parametrize("ask", [get_poster, get_media_uploader])
def test_an_unknown_provider_is_refused(tmp_path, ask):
    """Nobody stands in for a provider that does not exist: a post it was meant to send stays where it is."""
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1"})
    with pytest.raises(PosterConfigError, match="unknown provider 'nonsense'"):
        ask(cfg, "nonsense")
