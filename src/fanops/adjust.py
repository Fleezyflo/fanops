"""More of what viewers wanted. `offers` names the videos with a clip that somebody saved or shared; when the operator
presses Find more clips, `ask_for_more` asks the model for other scenes of one. A result never changes what is there."""

from __future__ import annotations

import os
from collections import defaultdict
from typing import NamedTuple

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.ledger import Ledger
from fanops.log import get_logger
from fanops.models import Moment, Post, SourceState, kept_by
from fanops.moments import request_moments
from fanops.track import standings


class Wanted(NamedTuple):
    """A post that somebody saved or shared, the moment it shows, and how many percent of its account's posts it beats."""

    post: Post
    moment: Moment
    standing: int


def offers(led: Ledger, accounts: Accounts) -> dict[str, list[Wanted]]:
    """The videos that could give more clips, each with the posts that say so. Such a post was saved or shared and beats
    more than half of its account's others, and its video was never asked for more like it. The video is for that account,
    which is active, is on disk and has nothing open."""
    standing, active = standings(led), {a.handle for a in accounts.active()}
    found: dict[str, list[Wanted]] = defaultdict(list)
    for post in led.posts.values():
        if post.account not in active or not kept_by(post.metrics) or standing.get(post.id, 0) <= 50:
            continue
        clip = led.clips.get(post.parent_id)
        moment = led.moments.get(clip.parent_id) if clip else None
        video = led.sources.get(moment.parent_id) if moment else None
        if moment is None or video is None or moment.asked_for_more:
            continue
        batch = led.get_batch(video.batch_id) if video.batch_id else None
        if batch and batch.target_accounts and post.account not in batch.target_accounts:
            continue
        if video.state is SourceState.moments_decided and os.path.exists(video.source_path):
            found[video.id].append(Wanted(post, moment, standing[post.id]))
    return dict(found)


def ask_for_more(led: Ledger, cfg: Config, video: str) -> bool:
    """Ask the model for more clips of a video with an offer, for the accounts whose posts did well. False without one, so a
    second press asks nothing twice."""
    accounts = Accounts.load(cfg)
    wanted = offers(led, accounts).get(video)
    if not wanted:
        return False
    more_like: dict[str, list[Moment]] = defaultdict(list)
    for post, moment, _ in wanted:
        more_like[post.account].append(moment)
        led.moments[moment.id] = moment.model_copy(update={"asked_for_more": True})
    request_moments(led, cfg, video, accounts=accounts, more_like=more_like)
    get_logger(cfg)("amplify", video, "released", clips=len(wanted), accounts=",".join(sorted(more_like)))
    return True
