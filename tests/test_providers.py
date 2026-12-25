"""The table of providers: the one place that knows who publishes a channel, and who reads its state and its numbers."""

from pathlib import Path

import pytest

from fanops.config import Config
from fanops.errors import PosterConfigError
from fanops.ledger import Ledger
from fanops.models import Platform
from fanops.post import get_media_uploader, get_poster
from fanops.post.metrics.youtube_read import YouTubeStatusClient
from fanops.post.metrics.zernio_read import ZernioStatusClient
from fanops.post.providers import PROVIDERS, get_provider
from fanops.post.youtube import YouTubePoster
from fanops.post.zernio import ZernioPoster, zernio_upload_media


def test_every_platform_has_one_provider():
    served = [platform for provider in PROVIDERS.values() for platform in provider.platforms]
    assert sorted(served) == sorted(Platform)


def test_each_provider_sends_and_reads_with_its_own_client(tmp_path):
    cfg = Config(tmp_path, env={"FANOPS_LIVE": "1", "ZERNIO_API_KEY": "sk"})
    led = Ledger.load(cfg)
    clients = {"zernio": (ZernioPoster, ZernioStatusClient), "youtube": (YouTubePoster, YouTubeStatusClient)}
    for name, (poster, status) in clients.items():
        assert isinstance(get_poster(cfg, name), poster)
        assert isinstance(get_provider(name).make_status(cfg, led).__self__, status)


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
