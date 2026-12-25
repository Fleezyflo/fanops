"""Every address of the Studio and what calls it. An address that nothing calls goes; a new one comes in here with its
caller."""

import re
from pathlib import Path

import fanops
from fanops.config import Config
from fanops.studio.app import create_app

ROUTES = """
GET  /                                      base.html
GET  /_fingerprint                          daemon_studio.py
GET  /clip-thumb/<clip_id>                  _review_feed_card.html
GET  /clips/<clip_id>                       views_review.py
GET  /golive                                _system_strip.html
GET  /golive/accounts                       golive_page.html
GET  /golive/connect                        golive_page.html
GET  /golive/health                         _golive_panel.html
GET  /golive/live                           golive_page.html
GET  /golive/readiness                      _golive_panel.html
GET  /hashtags                              -
GET  /home/daemon-health                    home.html
GET  /keyframe/<source_id>/<name>           views_library.py
GET  /keyframe/<source_id>/<whash>/<name>   views_library.py
GET  /library                               _system_strip.html
GET  /library/<source_id>                   _library_panel.html
GET  /library/<source_id>/live              _library_source_live.html
GET  /media/<post_id>                       publish.html
GET  /personas                              _golive_account_card.html
GET  /posted                                _posted_panel.html
GET  /publish                               publish.html
GET  /reconcile-strip                       _reconcile_strip.html
GET  /review                                _review_body.html
GET  /review/feed-slice                     _review_feed.html
GET  /review/live                           _review_live.html
GET  /run                                   home.html
GET  /run/status                            _run_status.html
GET  /schedule                              _schedule_panel.html
GET  /source-media/<source_id>              views_library.py
GET  /static/<path:filename>                base.html
POST /caption/<post_id>                     _surface_edit.html
POST /golive/account/add                    _golive_panel.html
POST /golive/account/backend                _golive_account_card.html
POST /golive/account/demote                 _golive_account_card.html
POST /golive/account/promote                _golive_account_card.html
POST /golive/account/remove                 _golive_account_card.html
POST /golive/adopt                          _golive_panel.html
POST /golive/casting                        _golive_panel.html
POST /golive/daemon-install                 _golive_panel.html
POST /golive/daemon-uninstall               _golive_panel.html
POST /golive/discover                       _golive_panel.html
POST /golive/dryrun                         _golive_panel.html
POST /golive/learn-amplify                  _golive_panel.html
POST /golive/live                           _golive_panel.html
POST /golive/map                            _golive_account_card.html
POST /golive/pause                          _golive_panel.html
POST /golive/zernio-config                  _golive_panel.html
POST /library/cut-again                     _library_panel.html
POST /library/resume                        _library_panel.html
POST /personas/add                          _personas_panel.html
POST /personas/connect                      _personas_panel.html
POST /personas/delete                       _personas_panel.html
POST /personas/edit                         _personas_panel.html
POST /posts/approve                         _review_actions.html
POST /posts/approve-account                 _review_account_actions.html
POST /posts/approve-as-is/<clip_id>         -
POST /posts/approve-batch/<batch_id>        _review_body.html
POST /posts/approve-channel                 _review_matrix.html
POST /posts/approve-clip/<clip_id>          _card.html
POST /posts/approve-moment/<moment_id>      _review_matrix.html
POST /posts/approve-with-edits/<post_id>    _review_feed_card.html
POST /posts/crosspost-all                   _posted_panel.html
POST /posts/recover                         _posted_panel.html
POST /posts/reject                          _review_actions.html
POST /posts/repost-others/<post_id>         _posted_panel.html
POST /posts/repost/<post_id>                _posted_panel.html
POST /posts/resolve/<post_id>               _posted_panel.html
POST /posts/unapprove/<post_id>             -
POST /publish/now/<post_id>                 _schedule_bucket.html
POST /publish/posted/<post_id>              publish.html
POST /reburn-hook/<post_id>                 _hook_edit.html
POST /regenerate-hook/<post_id>             _hook_edit.html
POST /regenerate/<post_id>                  _surface_edit.html
POST /run/prepare                           _run_panel.html
POST /run/pull                              _run_panel.html
POST /run/release-reopens                   _run_panel.html
POST /run/upload                            _run_panel.html
POST /schedule/move/<post_id>               schedule.js
POST /schedule/reconcile                    _reconcile_strip.html
POST /schedule/respread                     _schedule_panel.html
POST /schedule/unapprove/<post_id>          _schedule_bucket.html
POST /unhold/<clip_id>                      _card.html
"""
UNCALLED = "-"  # kept until the page it belongs to is rebuilt


def test_the_route_list(tmp_path):
    served = {}
    for rule in create_app(Config(tmp_path, env={})).url_map.iter_rules():
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            served[method, rule.rule] = rule.endpoint
    callers = {(method, path): caller for method, path, caller in map(str.split, ROUTES.strip().splitlines())}
    assert set(served) == set(callers)
    for (method, path), caller in callers.items():
        if caller == UNCALLED:
            continue
        (file,) = Path(fanops.__file__).parent.rglob(caller)
        named = re.search(rf"url_for\(\s*['\"]{served[method, path]}['\"]", file.read_text())
        assert named or (path != "/" and path.partition("<")[0] in file.read_text()), f"{caller} no longer calls {path}"
