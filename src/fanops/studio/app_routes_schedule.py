"""Schedule + Posted + Lift route group for the Studio: the approved-bucket Schedule cockpit (move/clear/
publish/respread/send-back), the all-time Posted library (+ repost / crosspost-to-account) and the cross-account
Lift view. register_schedule_routes(app, cfg) registers them under their ORIGINAL endpoint names (url_for
byte-identical); create_app calls it. Helpers come from app (loaded before create_app runs, so cycle-free)."""

from __future__ import annotations
from datetime import datetime, timezone
from flask import redirect, render_template, request, url_for
from fanops.accounts import Accounts
from fanops.ledger import Ledger
from fanops.studio import views
from fanops.studio import actions_approve
from fanops.studio import actions_crosspost
from fanops.studio import actions_publish
from fanops.studio import actions_recover
from fanops.studio import actions_schedule
from fanops.studio import views_common
from fanops.studio import views_home
from fanops.studio import views_posted
from fanops.studio import views_schedule
from fanops.studio.app_request import (
    _account_arg,
    _batch_arg,
    _delivery_arg,
    _failure_arg,
    _month_arg,
    _offset_arg,
    _row_chips,
    _source_arg,
    _time_arg,
)


def register_schedule_routes(app, cfg):
    def _schedule_panel(result=None, *, full=False):
        led = Ledger.load(cfg)
        now = datetime.now(timezone.utc)
        account = _account_arg()
        batch = _batch_arg()
        source = _source_arg()
        year, month = _month_arg()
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
        due_plan = views_schedule.due_publish_plan(cfg, handle=account or None, batch=batch, now=now)
        cockpit = views_schedule.schedule_cockpit(led, cfg, account, now=now) if account else None
        inflight_watch = views_schedule.inflight_watch(led, cfg, account=account, now=now)
        tmpl = "schedule.html" if full else "_schedule_panel.html"
        src_chips = views_common.source_universe_for_clips(led, rows_full)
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
            due_plan=due_plan,
            cockpit=cockpit,
            inflight_watch=inflight_watch,
            auto_ship=views.schedule_auto_ship(cfg),
            result=result,
            tab="schedule",
            # R3-followup UI-LIE-FIX: the per-channel truth, NOT the legacy global. On a
            # live deployment with per-channel routing cfg.poster_backend reads 'dryrun'
            # (the bridge fallback), printing 'dryrun' on a system that's actually live.
            backend=views._publish_mode_label(cfg),
            **_row_chips(rows_full, "schedule", account),
        )

    @app.get("/schedule")
    def schedule():
        return _schedule_panel(full=True)

    @app.post("/schedule/shift/<handle>")
    def do_schedule_shift(handle):
        # MOL-726: hand the RAW form value over — the action owns parse + timedelta-range validation and
        # returns a failed ActionResult. Coercing unparseable input to 0.0 here reported a *successful*
        # zero-hour shift, and nan/inf/huge parsed fine then raised out of the action as a 500.
        return _schedule_panel(actions_schedule.shift_account_schedule(cfg, handle, request.form.get("hours", 0)))

    @app.post("/schedule/respread")
    def do_reschedule_bucket():
        # routine re-spread of the approved bucket onto a fresh cadence from now.
        return _schedule_panel(actions_schedule.reschedule_bucket(cfg, handle=_account_arg() or None))

    @app.post("/schedule/unapprove/<post_id>")
    def do_schedule_unapprove(post_id):
        # send an approved post back to Review from the Schedule cockpit; re-render the bucket.
        return _schedule_panel(actions_approve.unapprove_post(cfg, post_id))

    @app.post("/schedule/move/<post_id>")
    def do_schedule_move(post_id):
        # reschedule from the Schedule cockpit and re-render the WHOLE bucket so the row's time is fresh
        # (the shared /reschedule route returns only an inline result, leaving the time input stale).
        return _schedule_panel(actions_schedule.reschedule_post(cfg, post_id, _time_arg()))

    @app.post("/schedule/clear/<post_id>")
    def do_schedule_clear(post_id):
        # P1: clear the time on an approved (queued) post -> it goes back to awaiting_approval and LEAVES the
        # bucket; re-render the whole bucket (the #schedule-body outerHTML swap drops the now-absent row).
        return _schedule_panel(actions_schedule.clear_time(cfg, post_id))

    @app.post("/schedule/publish/<post_id>")
    def do_schedule_publish(post_id):
        # Phase 1 (bug fix): ship ONE approved post from the Schedule bucket via the SAME poster path as
        # /publish/now, then RE-RENDER the bucket so the shipped post (no longer queued) drops out of the
        # actionable list. Distinct from /publish/now (Publish tab), which returns a one-off result fragment
        # into a per-row span and left the shipped post stale in the bucket until a manual refresh.
        return _schedule_panel(actions_publish.publish_now(cfg, post_id, confirmed=bool(request.form.get("confirm"))))

    @app.post("/schedule/reconcile")
    def do_schedule_reconcile():
        result = actions_publish.reconcile_inflight(cfg)
        tgt = request.headers.get("HX-Target") or ""
        if request.headers.get("HX-Request") and "reconcile-strip" in tgt:
            led = Ledger.load(cfg)
            acct = _account_arg()
            return render_template(
                "_reconcile_strip.html",
                inflight_watch=views_schedule.inflight_watch(led, cfg, account=acct),
                nav_account=acct,
                result=result,
                tab="schedule",
            )
        return _schedule_panel(result)

    @app.post("/schedule/accept-suggested/<handle>")
    def do_schedule_accept_suggested(handle):
        return _schedule_panel(
            actions_schedule.accept_suggested_account(cfg, views.resolve_account_handle(handle, cfg))
        )

    @app.post("/schedule/randomize/<handle>")
    def do_schedule_randomize(handle):
        try:
            days = int(request.form.get("days", 7))
        except (TypeError, ValueError):
            days = 7
        src = (request.form.get("source_id") or "").strip() or None
        return _schedule_panel(
            actions_schedule.randomize_account_schedule(
                cfg, views.resolve_account_handle(handle, cfg), days=days, source_id=src
            )
        )

    @app.post("/schedule/publish-due")
    def do_schedule_publish_due():
        return _schedule_panel(
            actions_schedule.publish_due_bucket(
                cfg, handle=_account_arg() or None, batch=_batch_arg(), confirmed=bool(request.form.get("confirm"))
            )
        )

    @app.get("/lift")
    def lift():
        # U10: Lift folded into the one Results surface at /posted. 301 (permanent) so bookmarks/links
        # move; ALL query args (incl. ?account=) ride through url_for VERBATIM (a duplicate account= is
        # NOT re-passed — request.args already carries it, so **request.args alone preserves it).
        return redirect(url_for("posted", **request.args), code=301)

    def _posted_panel(result=None, *, full=False):
        led = Ledger.load(cfg)
        account = _account_arg()
        batch = _batch_arg()
        source = _source_arg()
        delivery = _delivery_arg()
        failure = _failure_arg()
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
        page = views_common.paginate(rows, _offset_arg())
        groups = views_posted.group_posted_by_day(
            page.items, cfg=cfg
        )  # content-lifecycle Phase 3: publish-day buckets (over the slice); MOL-83 operator-tz day
        peaks = views_posted.metric_peaks(rows)  # S6: normalise micro-bars over the FULL filtered set (same
        # denominator as lineage_stats) so a bar is a STABLE reference
        # across pages — a saves=10 row reads the same width on any page
        accts = Accounts.load(cfg)
        accounts = accts.active()  # content-lifecycle Phase 4: cross-account picker options
        tag_exposure = views_schedule.tag_exposure(led, cfg)
        # U10: the performance lenses (Lift + What's-working + legend) refresh on FULL-page load only — the
        # HTMX #posted-body swaps (library filter / repost / recover) stay scoped to the library, so the
        # lenses aren't re-rendered on every action. Mirror the (now-removed) /lift handler's call sequence
        # verbatim so the folded lens shows byte-identical data. account scopes BOTH the library and the lens.
        lift_ctx: dict = {}
        if full:
            lift_view = views_posted.lift_rows(led, cfg, accts, account=account)
            lift_view.variant_rows = views_posted.lineage_stats(
                lift_view.variant_rows
            )  # S6: rank hooks within each clip's lineage
            lift_view.variant_rows = views_posted.account_median_deltas(
                lift_view.variant_rows
            )  # T-15: Δ vs the account's median lift
            lift_ctx = {
                "lift_view": lift_view,
                "lift_peaks": views_posted.metric_peaks(lift_view.variant_rows),
                "insights": views_posted.whats_working_panel(led, cfg),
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
            source_chips=views_common.source_universe_for_clips(led, rows_full),
            accounts=accounts,
            tag_exposure=tag_exposure,
            result=result,
            tab="posted",
            active_delivery=delivery,
            active_failure=failure,
            failure_rollup=failure_rollup,
            **lift_ctx,
            **_row_chips(rows_full, "posted", account),
        )

    @app.get("/posted")
    def posted():
        return _posted_panel(full=True)

    @app.post("/posts/repost/<post_id>")
    def do_repost_post(post_id):
        # 'Post again': spawn a fresh awaiting_approval repost from a shipped post; re-render the library.
        return _posted_panel(actions_crosspost.repost_post(cfg, post_id))

    @app.post("/posts/repost-others/<post_id>")
    def do_repost_others(post_id):
        # U8 'Repost anywhere': re-post a shipped clip onto picked / all OTHER accounts; re-render the library.
        return _posted_panel(
            actions_crosspost.repost_to_other_accounts(
                cfg,
                post_id,
                target_accounts=request.form.getlist("target_accounts"),
                all_others=bool(request.form.get("all_others")),
            )
        )

    @app.post("/posts/resolve/<post_id>")
    def do_resolve_post(post_id):
        return _posted_panel(
            actions_recover.resolve_post(
                cfg,
                post_id,
                request.form.get("status", "failed"),
                url=(request.form.get("url") or "").strip() or None,
                submission_id=(request.form.get("submission_id") or "").strip() or None,
            )
        )

    @app.post("/posts/recover")
    def do_recover_posts():
        return _posted_panel(
            actions_recover.recover_posts(
                cfg,
                request.form.getlist("ids"),
                action=request.form.get("recover_action", ""),
                reason=(request.form.get("reason") or "studio_recover")[:200],
            )
        )

    @app.post("/posts/crosspost/<clip_id>")
    def do_crosspost_to_account(clip_id):
        # content-lifecycle Phase 4: mint an awaiting_approval post of this clip on another account/platform.
        return _posted_panel(
            actions_crosspost.crosspost_to_account(
                cfg, clip_id, request.form.get("target_account", ""), request.form.get("platform", "")
            )
        )

    @app.post("/posts/crosspost-all")
    def do_crosspost_all():
        # content-lifecycle Phase 4: bulk-backfill every clip posted to source_account onto target/platform.
        return _posted_panel(
            actions_crosspost.crosspost_all_to_account(
                cfg,
                request.form.get("source_account", ""),
                request.form.get("target_account", ""),
                request.form.get("platform", ""),
            )
        )
