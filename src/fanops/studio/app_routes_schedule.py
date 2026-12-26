"""Schedule + Posted + Lift route group for the Studio: the approved-bucket Schedule cockpit (move /
respread / send-back), the all-time Posted library (+ repost / crosspost-to-account) and the cross-account
Lift view. register_schedule_routes(app, cfg) registers them under their ORIGINAL endpoint names (url_for
byte-identical); create_app calls it. Helpers come from app (loaded before create_app runs, so cycle-free)."""

from __future__ import annotations

from flask import Flask, render_template, request

from fanops.accounts import Accounts
from fanops.config import Config
from fanops.shapes import Object
from fanops.studio import (
    actions_approve,
    actions_crosspost,
    actions_publish,
    actions_recover,
    actions_schedule,
    views,
    views_common,
    views_home,
    views_posted,
    views_schedule,
)
from fanops.studio.actions_common import ActionResult
from fanops.studio.app_request import (
    account_arg,
    acted,
    batch_arg,
    delivery_arg,
    failure_arg,
    month_arg,
    offset_arg,
    row_chips,
    source_arg,
    time_arg,
)


def register_schedule_routes(app: Flask, cfg: Config) -> None:
    def _schedule_panel(result: ActionResult | None = None, *, full: bool = False) -> str:
        led = views.led_for_request(cfg)
        now = led.cfg.host.now()
        account = account_arg()
        batch = batch_arg()
        source = source_arg()
        year, month = month_arg()
        rows_full = views_schedule.schedule_rows(led, cfg, now=now)  # universe for chips (account-only)
        rows = (
            views_schedule.schedule_rows(led, cfg, now=now, account=account, batch=batch, source=source)
            if (account or batch or source)
            else rows_full
        )
        approved_total = sum(1 for r in rows if r.editable)  # Face 5: full scoped count (pre-slice, page-safe banner)
        cal_rows = views_schedule.schedule_rows(led, cfg, now=now, account=account, batch=batch, source=source)
        calendar = views_schedule.schedule_calendar_month(
            cal_rows, cfg, year=year, month=month, account=account, now=now
        )
        bucket = (
            views_schedule.schedule_bucket_split(led, [r for r in rows if r.account == account]) if account else None
        )
        lanes = views_schedule.schedule_lanes(rows)
        cockpit = views_schedule.schedule_cockpit(led, cfg, account, now=now) if account else None
        inflight_watch = views_schedule.inflight_watch(led, cfg, account=account, now=now)
        tmpl = "schedule.html" if full else "_schedule_panel.html"
        src_chips = views_common.source_universe_for_clips(led, (r.clip_id for r in rows_full))
        return render_template(
            tmpl,
            rows=rows,
            lanes=lanes,
            calendar=calendar,
            bucket=bucket,
            approved_total=approved_total,
            active_batch=batch,
            active_source=source,
            source_chips=src_chips,
            cockpit=cockpit,
            inflight_watch=inflight_watch,
            auto_ship=views.schedule_auto_ship(cfg),
            result=result,
            tab="schedule",
            **row_chips([r.account for r in rows_full], "schedule", account),
        )

    @app.get("/schedule")
    def schedule() -> str:
        return _schedule_panel(full=True)

    @app.post("/schedule/respread")
    def do_reschedule_bucket() -> str:
        # New slots from now on for every queued post, or for one account's.
        return _schedule_panel(acted(actions_schedule.reschedule_bucket(cfg, handle=account_arg() or None)))

    @app.post("/schedule/unapprove/<post_id>")
    def do_schedule_unapprove(post_id: str) -> str:
        # send an approved post back to Review from the Schedule cockpit; re-render the bucket.
        return _schedule_panel(acted(actions_approve.unapprove_post(cfg, post_id)))

    @app.post("/schedule/move/<post_id>")
    def do_schedule_move(post_id: str) -> str:
        # The operator's own time for one post; the whole bucket is drawn again so that the row shows it.
        return _schedule_panel(acted(actions_schedule.reschedule_post(cfg, post_id, time_arg())))

    @app.post("/schedule/reconcile")
    def do_schedule_reconcile() -> str:
        result = acted(actions_publish.reconcile_inflight(cfg))
        tgt = request.headers.get("HX-Target") or ""
        if request.headers.get("HX-Request") and "reconcile-strip" in tgt:
            led = views.led_for_request(cfg)
            acct = account_arg()
            return render_template(
                "_reconcile_strip.html",
                inflight_watch=views_schedule.inflight_watch(led, cfg, account=acct),
                nav_account=acct,
                result=result,
                tab="schedule",
            )
        return _schedule_panel(result)

    def _posted_panel(result: ActionResult | None = None, *, full: bool = False) -> str:
        led = views.led_for_request(cfg)
        account = account_arg()
        batch = batch_arg()
        source = source_arg()
        delivery = delivery_arg()
        failure = failure_arg()
        rows_full = views_posted.posted_library(led, cfg, delivery=delivery if delivery else None)
        rows = views_posted.posted_library(
            led,
            cfg,
            account=account,
            batch=batch,
            source=source,
            delivery=delivery if delivery else None,
            failure_kind=failure,
        )
        if not delivery or delivery == "all":
            ledger_ids = {r.post_id for r in rows_full}
            archive_rows = views_posted.posted_archive_rows(cfg, ledger_ids=ledger_ids)
            rows_full = list(rows_full) + archive_rows
            rows = list(rows) + [
                r
                for r in archive_rows
                if (account is None or r.account == account)
                and (batch is None or r.batch_id == batch)
                and (source is None or views_common.clip_source_of(led, r.clip_id) == source)
            ]
        # T2.7: scoped to the SAME account/batch/source as `rows` above — an unscoped rollup rendered its total
        # inside chips that link back to the scoped list, so the chip count and its own destination disagreed.
        failure_rollup = (
            views_posted.failure_rollup(led, account=account, batch=batch, source=source)
            if (delivery == "failed")
            else None
        )
        rollup = (
            views_posted.posted_batch_rollup(rows) if batch else None
        )  # Face 5: full scoped (pre-slice) per-batch summary
        rows = views_posted.lineage_stats(
            rows
        )  # S6: rank repost/crosspost siblings within the filtered set (returns NEW rows)
        page = views_common.paginate(rows, offset_arg())
        groups = views_posted.group_posted_by_day(page.items, cfg.settings.FANOPS_OPERATOR_TZ)
        peaks = views_posted.metric_peaks(rows)  # S6: normalise micro-bars over the FULL filtered set (same
        # denominator as lineage_stats) so a bar is a STABLE reference
        # across pages — a saves=10 row reads the same width on any page
        accts = Accounts.load(cfg)
        accounts = accts.active()  # content-lifecycle Phase 4: cross-account picker options
        tag_exposure = views_schedule.tag_exposure(led, cfg)
        # What stands below the library is on the full page only: the HTMX #posted-body swaps (filter, repost, recover)
        # stay in the library. `account` narrows it too.
        below: Object = {}
        if full:
            hooks = views_posted.lineage_stats(views_posted.lift_rows(led, account=account))
            below = {
                "hooks": hooks,
                "hook_peaks": views_posted.metric_peaks(hooks),
                "curves": views_posted.follower_curves(led, cfg, account=account),
                "metrics_stale": views_home.metrics_stale_hint(cfg),
            }
        return render_template(
            "posted.html" if full else "_posted_panel.html",
            rows=page.items,
            groups=groups,
            page=page,
            rollup=rollup,
            peaks=peaks,
            active_batch=batch,
            active_source=source,
            source_chips=views_common.source_universe_for_clips(led, (r.clip_id for r in rows_full)),
            accounts=accounts,
            tag_exposure=tag_exposure,
            result=result,
            tab="posted",
            active_delivery=delivery,
            active_failure=failure,
            failure_rollup=failure_rollup,
            **below,
            **row_chips([r.account for r in rows_full], "posted", account),
        )

    @app.get("/posted")
    def posted() -> str:
        return _posted_panel(full=True)

    @app.post("/posts/repost/<post_id>")
    def do_repost_post(post_id: str) -> str:
        # 'Post again': spawn a fresh awaiting_approval repost from a shipped post; re-render the library.
        return _posted_panel(acted(actions_crosspost.repost_post(cfg, post_id)))

    @app.post("/posts/repost-others/<post_id>")
    def do_repost_others(post_id: str) -> str:
        # U8 'Repost anywhere': re-post a shipped clip onto picked / all OTHER accounts; re-render the library.
        result = actions_crosspost.repost_to_other_accounts(
            cfg,
            post_id,
            target_accounts=request.form.getlist("target_accounts"),
            all_others=bool(request.form.get("all_others")),
        )
        return _posted_panel(acted(result))

    @app.post("/posts/resolve/<post_id>")
    def do_resolve_post(post_id: str) -> str:
        result = actions_recover.resolve_post(
            cfg,
            post_id,
            request.form.get("status", "failed"),
            url=(request.form.get("url") or "").strip() or None,
            submission_id=(request.form.get("submission_id") or "").strip() or None,
        )
        return _posted_panel(acted(result))

    @app.post("/posts/recover")
    def do_recover_posts() -> str:
        action = request.form.get("recover_action", "")
        return _posted_panel(acted(actions_recover.recover_posts(cfg, request.form.getlist("ids"), action=action)))

    @app.post("/posts/crosspost-all")
    def do_crosspost_all() -> str:
        # content-lifecycle Phase 4: bulk-backfill every clip posted to source_account onto target/platform.
        result = actions_crosspost.crosspost_all_to_account(
            cfg,
            request.form.get("source_account", ""),
            request.form.get("target_account", ""),
            request.form.get("platform", ""),
        )
        return _posted_panel(acted(result))
