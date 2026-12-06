"""`pandabase-tools`: the deterministic commands the OpenClaw skills run (JSON on stdout).

Exit codes: 0 ok · 1 error (`{"error": …}` on stdout) · 2 usage · 3 profile locked ·
4 refused an unsafe (checkout/payment/sign-in/non-Amazon) URL.

Every POST sends an `Idempotency-Key` (`--key` to choose it: the skills pass `discord:<message
id>` so a re-delivered Discord message can't apply twice). Writes a human asked for carry
`--actor <discord id>`. Browser commands take the profile's lock and attach over CDP to the
member's running Chromium; they never launch one, sign in or touch checkout.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ValidationError

from . import api as api_mod
from . import (
    cart_injector,
    cart_tier2,
    contracts,
    costco_receipts,
    cycle_replies,
    guard,
    layout_watch,
    photos,
    receipt_parser,
    signin_check,
    subscriptions,
)
from . import config as config_mod
from .browser import CdpDriver, Challenged, Driver, NotSignedIn
from .lock import ProfileLock, ProfileLocked
from .outage import OutageTracker
from .telemetry import Telemetry

EXTRACT_NAME = re.compile(r"^[a-z0-9_]+(?:\.jsonl)?$")
WEEK = re.compile(r"^\d{4}-W\d{2}$")


def household_date(tz: str) -> date:
    return datetime.now(ZoneInfo(tz)).date()


class CliError(Exception):
    def __init__(self, payload: dict[str, Any], code: int = 1) -> None:
        super().__init__(payload.get("error"))
        self.payload = payload
        self.code = code


LOG_FILE = "pandabase-tools.log"
LOG_MAX_BYTES = 256_000  # then rotated once to `.1`


class Env:
    """Lazily built dependencies; tests replace the factories."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self._loaded: config_mod.Loaded | None = None
        self._api: api_mod.ApiClient | None = None
        self.tel = Telemetry()
        self.driver_factory: Callable[[str], AbstractContextManager[Driver]] = lambda cdp_url: (
            CdpDriver(cdp_url)
        )
        self.jar_source: signin_check.JarSource = signin_check.read_jar
        self.today: Callable[[], date] | None = None
        self.now: Callable[[], datetime] = lambda: datetime.now(UTC)

    @property
    def loaded(self) -> config_mod.Loaded:
        if self._loaded is None:
            self._loaded = config_mod.load(self.args.config)
        return self._loaded

    @property
    def cfg(self) -> config_mod.ToolsConfig:
        return self.loaded.config

    @property
    def api(self) -> api_mod.ApiClient:
        if self._api is None:
            self._api = api_mod.ApiClient(
                self.cfg.api_base_url, config_mod.setting(config_mod.TOKEN_ENV)
            )
        return self._api

    def set_api(self, client: api_mod.ApiClient) -> None:
        self._api = client

    def lock(self) -> ProfileLock:
        return ProfileLock(self.loaded.state_dir())

    def log(self, message: str) -> None:
        """A diagnostic line for the state dir's log, never stderr: OpenClaw's announce posts a
        command payload's stderr to Discord next to its stdout, even when stdout is `NO_REPLY`.
        Falls back to stderr only when there's no state dir (the config didn't load)."""
        line = f"{datetime.now(UTC).isoformat(timespec='seconds')} {message}\n"
        try:
            path = self.loaded.state_dir() / LOG_FILE
            if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
                path.replace(path.with_name(LOG_FILE + ".1"))
            with path.open("a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            print(line, end="", file=sys.stderr)

    def household_today(self) -> date:
        return self.today() if self.today else household_date(self.cfg.household_tz)


# Helpers ---------------------------------------------------------------------------------------


def _json_arg(value: str | None, file: str | None) -> Any:
    if value is not None and file is not None:
        raise CliError({"error": "pass --json or --input, not both"}, 2)
    if file is not None:
        return json.loads(Path(file).read_text())
    if value is not None:
        return json.loads(value)
    return None


def _model_json(model: BaseModel) -> Any:
    return model.model_dump(mode="json")


# Commands --------------------------------------------------------------------------------------


def cmd_api(env: Env) -> Any:
    a = env.args
    # `/api/x?week=2026-W46` is the same as `/api/x -q week=2026-W46` (the docs use both).
    path, _, qs = a.path.partition("?")
    route, _ = api_mod.match_route(a.method, path)
    query = dict(parse_qsl(qs, keep_blank_values=True))
    query.update(kv.split("=", 1) for kv in (a.query or []))
    a.path = path
    body = _json_arg(a.json, a.input)
    if route.body is not None:
        body = dict(body or {})
        if a.actor:
            body["actor_discord_id"] = a.actor
        if route.actor == "required" and not body.get("actor_discord_id"):
            raise CliError(
                {"error": f"{a.path} attributes to a human: pass --actor <discord id>"}, 2
            )
    elif body is not None:
        raise CliError({"error": f"{a.method} {a.path} takes no body"}, 2)
    res = env.api.call(a.method, a.path, body=body, query=query, idempotency_key=a.key)
    return _model_json(res)


def _member(env: Env, name: str | None) -> config_mod.Member:
    """The named member, or the cart member when no name is given."""
    try:
        return env.cfg.member(name) if name else env.cfg.cart_member()
    except KeyError as err:
        raise CliError({"error": str(err).strip("'\"")}) from err


def _current(env: Env) -> contracts.CycleCurrentResponse:
    cur = env.api.call("GET", "/api/grocery/cycle/current")
    assert isinstance(cur, contracts.CycleCurrentResponse)
    return cur


def _current_cycle(env: Env) -> contracts.Cycle | None:
    return _current(env).cycle


def cmd_cart_build(env: Env) -> Any:
    """`--reply`: the Saturday message for OpenClaw to announce (a command automation, no model
    turn; `cycle_replies.build`)."""
    a = env.args
    member = _member(env, a.member)
    cur = _current(env)
    cycle = cur.cycle
    cycle_id = a.cycle_id or (cycle.id if cycle else None)
    if not cycle_id:
        res: dict[str, Any] = {"status": "no_cycle"}
        return cycle_replies.build(res, None) if a.reply else res
    state = cart_injector.BuildState(env.loaded.state_dir(), cycle_id)
    profile = env.loaded.profile(member)
    try:
        with env.lock().held(member.profile_name(), "cart build"):
            res = cart_injector.build(
                env.api,
                lambda: env.driver_factory(profile.cdp_url),
                env.cfg.cart,
                cycle_id,
                state,
                env.tel,
            )
    except ProfileLocked as err:
        if not a.reply:
            raise
        return (
            f"⚠️ The cart wasn't built: the cart browser was busy ({err.owner}). "
            "Run `pandabase-tools cart build --reply` on the Mac mini once it's free."
        )
    return cycle_replies.build(res, cycle, cur.pause) if a.reply else res


def cmd_cart_pending(env: Env) -> Any:
    """The current cycle's lines the build left for the agent (tier 2), from the build state.
    Never opens a page or re-runs the build."""
    cycle = _current_cycle(env)
    if cycle is None or cycle.status != "building":
        return {"status": "nothing_pending"}
    state = cart_injector.BuildState(env.loaded.state_dir(), cycle.id)
    data = state.load() or {}
    lines = [x for x in state.lines() if x.outcome == "needs_agent"]
    if data.get("result_posted") or not lines:
        return {"status": "nothing_pending", "cycle_id": cycle.id}
    return {
        "status": "needs_agent",
        "cycle_id": cycle.id,
        "needs_agent": [asdict(x) for x in lines],
    }


def cmd_cycle_nudge(env: Env) -> Any:
    """Friday 18:00: record the nudge and print the check-in for OpenClaw to announce (a command
    automation, no model turn). `NO_REPLY` when this cycle was already nudged, or while carts
    are paused (Saturday's message says so; nobody needs a check-in for a cart that won't come)."""
    cur = _current(env)
    cycle = cur.cycle
    if cur.pause is not None:
        return cycle_replies.NO_REPLY
    if cycle is None:
        return "⚠️ No grocery list is open this week, so there is no Friday check-in."
    if cycle.nudge_sent_at is not None:
        return cycle_replies.NO_REPLY
    env.api.cycle_status(cycle.id, "nudged", key=f"nudge:{cycle.id}")
    checkin = env.api.call("GET", "/api/grocery/checkin")
    assert isinstance(checkin, contracts.CheckinResponse)
    return cycle_replies.nudge(cycle, checkin, env.cfg.web_url)


WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def trip_date(when: str, today: date) -> date:
    """`2026-11-21`, `today`, `tomorrow`, or a weekday (`saturday`, `sat`): the next one on or
    after today, so "Saturday" said on a Saturday means today."""
    w = when.strip().lower()
    if w == "today":
        return today
    if w == "tomorrow":
        return today + timedelta(days=1)
    for i, name in enumerate(WEEKDAYS):
        if len(w) >= 3 and name.startswith(w):
            return today + timedelta(days=(i - today.weekday()) % 7)
    try:
        return date.fromisoformat(w)
    except ValueError as err:
        raise CliError(
            {"error": f"--when {when!r}: use YYYY-MM-DD, today, tomorrow or a weekday"}, 2
        ) from err


def cmd_costco_plan(env: Env) -> Any:
    """ "Going to Costco Saturday": plan (or move) the trip and print its list for Discord."""
    a = env.args
    body = contracts.CostcoTripPlanRequest(
        planned_for=trip_date(a.when, env.household_today()),
        actor_discord_id=a.actor,
        discord_thread_id=a.thread_id,
    )
    res = env.api.call("POST", "/api/costco/trip", body=api_mod.dump(body), idempotency_key=a.key)
    assert isinstance(res, contracts.CostcoTripPlanResponse)
    return cycle_replies.costco_list(res)


def _costco_close(env: Env, status: Literal["done", "cancelled"]) -> Any:
    a = env.args
    cur = env.api.call("GET", "/api/costco/trip")
    assert isinstance(cur, contracts.CostcoTripResponse)
    if cur.trip is None:
        if status == "done":
            # An unplanned run still has a receipt to import.
            today = env.household_today()
            costco_receipts.schedule_after_trip(env.loaded.state_dir(), today, today.isoformat())
            return (
                "✅ Welcome back. No Costco trip was planned, but I'll import the receipt "
                "tomorrow morning."
            )
        return "❓ No Costco trip is planned."
    body = contracts.CostcoTripStatusRequest(status=status, actor_discord_id=a.actor)
    res = env.api.call(
        "POST",
        f"/api/costco/trip/{cur.trip.id}/status",
        body=api_mod.dump(body),
        idempotency_key=a.key,
    )
    assert isinstance(res, contracts.CostcoTripStatusResponse)
    if status == "done" and res.changed:
        # Receipts "appear within 24 hours": the next morning's sweep, plus one retry (M10.3).
        costco_receipts.schedule_after_trip(
            env.loaded.state_dir(), env.household_today(), res.trip.planned_for.isoformat()
        )
    return cycle_replies.costco_closed(res)


def cmd_costco_done(env: Env) -> Any:
    """ "Back from Costco": close the planned trip and schedule the receipt sweep for the next
    morning, with one retry the day after (`receipts sweep --vendor costco --due`)."""
    return _costco_close(env, "done")


def cmd_costco_cancel(env: Env) -> Any:
    """ "Not going to Costco after all": cancel the planned trip."""
    return _costco_close(env, "cancelled")


def cmd_cart_finish(env: Env) -> Any:
    a = env.args
    raw = _json_arg(a.outcomes, None) or {}
    tier2: dict[int, Literal["tier2", "failed"]] = {}
    for k, v in raw.items():
        if v not in ("tier2", "failed"):
            raise CliError({"error": f"outcome for line {k} must be tier2 or failed"}, 2)
        tier2[int(k)] = v
    state = cart_injector.BuildState(env.loaded.state_dir(), a.cycle_id)
    try:
        return cart_injector.finish(env.api, a.cycle_id, state, tier2, a.order_id or None)
    except ValueError as err:
        raise CliError({"error": str(err)}) from err


def cmd_cart_search(env: Env) -> Any:
    """Tier 2: search candidates as JSON (one results page, no clicks)."""
    a = env.args
    member = _member(env, a.member)
    profile = env.loaded.profile(member)
    with (
        env.lock().held(member.profile_name(), "cart search"),
        env.driver_factory(profile.cdp_url) as driver,
    ):
        try:
            return cart_tier2.search(driver, a.query, a.store, env.cfg.cart, env.tel, a.limit)
        except NotSignedIn as err:
            raise CliError({"error": "not_signed_in", "member": member.name}) from err


def cmd_cart_add(env: Env) -> Any:
    """Tier 2: add one ASIN via the guarded add-to-cart path and check the cart count rose."""
    a = env.args
    member = _member(env, a.member)
    profile = env.loaded.profile(member)
    with (
        env.lock().held(member.profile_name(), "cart add"),
        env.driver_factory(profile.cdp_url) as driver,
    ):
        return cart_tier2.add(driver, a.asin, a.qty, a.store, env.cfg.cart, env.tel)


def cmd_cart_probe(env: Env) -> Any:
    """Weekly check: open one Amazon and one Whole Foods product page and confirm each ASIN's add
    control is still found (`layout_watch.probe`). Clicks nothing. `--reply`: one line for the
    ops channel, or `NO_REPLY` (an OpenClaw command payload). While carts are paused it loads
    nothing (`{"status": "paused"}`): no build needs the button, and each load risks a bot check."""
    a = env.args
    try:
        paused = _current(env).pause is not None
    except api_mod.ApiError:
        paused = False  # best effort: an API outage shouldn't hide a layout change
    if paused:
        return cycle_replies.NO_REPLY if a.reply else {"status": "paused"}
    member = _member(env, a.member)
    profile = env.loaded.profile(member)
    cfg = env.cfg.cart
    try:
        with (
            env.lock().held(member.profile_name(), "cart probe"),
            env.driver_factory(profile.cdp_url) as driver,
        ):
            asins = {str(store): asin for store, asin in cfg.probe_asins.items()}
            res = layout_watch.probe(driver, asins, env.tel, time.sleep, cfg.page_delay_seconds)
    except ProfileLocked as err:
        if not a.reply:
            raise
        return f"⚠️ Weekly Amazon check skipped: the cart browser was busy ({err.owner})."
    return layout_watch.probe_reply(res) if a.reply else res


def cmd_cart_url(env: Env) -> Any:
    items = []
    for spec in env.args.asin:
        asin, _, qty = spec.partition(":")
        items.append((asin, int(qty or "1")))
    return {"url": cart_injector.add_url(items)}


def cmd_receipts_sweep(env: Env) -> Any:
    a = env.args
    if a.vendor == "costco":
        return _costco_sweep(env)
    if a.due or a.reply:
        raise CliError({"error": "--due and --reply are for --vendor costco"}, 2)
    if not a.member:
        raise CliError({"error": "--member is required for Amazon / Whole Foods"}, 2)
    member = _member(env, a.member)
    profile = env.loaded.profile(member)
    tz = env.cfg.household_tz
    today = env.household_today()
    owner = f"receipts {'backfill' if a.backfill else 'sweep'}"
    with (
        env.lock().held(member.profile_name(), owner),
        env.driver_factory(profile.cdp_url) as driver,
    ):
        sweeper = receipt_parser.Sweeper(
            env.api,
            driver,
            env.cfg.receipts,
            member,
            tz,
            env.loaded.state_dir(),
            env.tel,
            today=today,
        )
        result = sweeper.run("backfill" if a.backfill else "sweep", max_orders=a.max_orders)
        out = asdict(result)
        # §4.9: the Subscribe & Save list, unless the orders already hit a sign-in page or a bot
        # check (loading more pages only makes a check worse) or this is a capped run.
        if env.cfg.receipts.sync_subscriptions and a.max_orders is None and not result.errors:
            try:
                out["subscriptions"] = subscriptions.as_dict(
                    subscriptions.sync(
                        env.api,
                        cast(subscriptions.SubscriptionsDriver, driver),
                        env.cfg.receipts,
                        member,
                        env.tel,
                        today=today,
                        sleep=time.sleep,
                    )
                )
            except Challenged:
                out["errors"].append(
                    {"error": "amazon_challenge", "profile": member.profile_name()}
                )
            except NotSignedIn:
                out["errors"].append({"error": "not_signed_in", "profile": member.profile_name()})
            except guard.UnsafeUrl as err:
                out["errors"].append({"error": f"refused_{err.reason}", "url": err.url})
    return out


def _costco_sweep(env: Env) -> Any:
    """Costco Orders & Purchases (M10.3). `--due`: only when "back from Costco" scheduled a sweep
    for today or earlier (the daily morning automation); otherwise nothing is loaded. `--reply`:
    one line for the ops channel, or NO_REPLY (a command payload, DESIGN §10 #60)."""
    a = env.args
    member = env.cfg.member(a.member) if a.member else env.cfg.cart_member()
    profile = env.loaded.profile(member)
    state_dir = env.loaded.state_dir()
    path = costco_receipts.state_path(state_dir)
    today = env.household_today().isoformat()
    if a.due:
        state = costco_receipts.CostcoState.load(path)
        if not any(d <= today for d in state.due):
            return costco_receipts.NO_REPLY if a.reply else {"status": "not_due"}
    owner = f"costco receipts {'backfill' if a.backfill else 'sweep'}"
    try:
        with (
            env.lock().held(member.profile_name(), owner),
            env.driver_factory(profile.cdp_url) as driver,
        ):
            sweeper = costco_receipts.CostcoSweeper(
                env.api,
                cast(costco_receipts.CostcoDriver, driver),
                env.cfg.receipts.costco,
                member,
                env.cfg.household_tz,
                state_dir,
                env.tel,
            )
            result = sweeper.run("backfill" if a.backfill else "sweep")
    except ProfileLocked:
        if not a.reply:
            raise
        return costco_receipts.NO_REPLY  # a scheduled sweep stays due; the next run takes it
    state = costco_receipts.CostcoState.load(path)
    last_try = False
    if a.due:
        if result.trip_receipts():
            state.due = []
        elif not result.errors:
            state.due = [d for d in state.due if d > today]
        last_try = not state.due and not result.trip_receipts() and not result.errors
    reply = costco_receipts.sweep_reply(result, state, env.now(), last_try=last_try)
    if a.due and not state.due:
        state.due_trip = None
    state.save(path)
    return reply if a.reply else asdict(result)


def cmd_receipts_ingest(env: Env) -> Any:
    """A receipt the agent extracted from `needs_agent_extraction` text: ingest + mark done."""
    a = env.args
    member = _member(env, a.member)
    body = _json_arg(a.json, a.input) or {}
    body.setdefault("source", "digital")
    body.setdefault("account", member.discord_id)
    body["actor_discord_id"] = member.discord_id
    req = contracts.ReceiptIngestRequest.model_validate(body)
    oid = req.external_order_id
    key = receipt_parser.ingest_key(member.discord_id, oid, req) if oid else None
    try:  # read first: once the ingest closes the cycle, `cycle/current` no longer returns it
        cycle = env.api.current_cycle()
    except api_mod.ApiError:
        cycle = None
    res = env.api.ingest_receipt(req, key=key)
    if oid:
        sweeper_state = env.loaded.state_dir() / f"receipts-{member.name}.json"
        state = receipt_parser.SweepState.load(sweeper_state)
        now = datetime.now(UTC).isoformat()
        if res.totals_check == "fail":  # §10 #90: applied as read; the next sweep re-reads it
            state.recheck.setdefault(oid, now)
        else:
            state.recheck.pop(oid, None)
            state.done[oid] = now
        state.save(sweeper_state)
    out = _model_json(res)
    closed = cycle is not None and res.closed_cycle_id == cycle.id
    out["closed_cycle_thread_id"] = cycle.discord_thread_id if closed and cycle else None
    return out


def cmd_photo_submit(env: Env) -> Any:
    a = env.args
    basis: photos.Basis | Literal["human"]
    if a.job_type:
        job_type, basis = a.job_type, "human"
    else:
        cls = photos.classify(a.caption, a.description)
        job_type, basis = cls.job_type, cls.basis
    if not a.file and not a.media_key:
        raise CliError({"error": "pass --file (new photo) or --media-key (re-file)"}, 2)
    return photos.submit(
        env.api,
        env.tel,
        file=Path(a.file or ""),
        actor=a.actor,
        channel_id=a.channel_id,
        message_id=a.message_id,
        job_type=job_type,
        basis=basis,
        cycle_id=a.cycle_id,
        media_r2_key=a.media_key,
    )


def cmd_photo_classify(env: Env) -> Any:
    cls = photos.classify(env.args.caption, env.args.description)
    return {"job_type": cls.job_type, "basis": cls.basis}


def summary_lines(markdown: str, limit: int = 3) -> list[str]:
    lines = markdown.splitlines()
    try:
        start = next(i for i, x in enumerate(lines) if re.match(r"^##\s+1\.\s+Summary", x))
    except StopIteration:
        return []
    out: list[str] = []
    for line in lines[start + 1 :]:
        if line.startswith("## "):
            break
        m = re.match(r"^\s*(?:\d+\.|[-*])\s+(.*)", line)
        if m:
            out.append(m.group(1).strip())
    return out[:limit]


def cmd_diagnostics_write(env: Env) -> Any:
    a = env.args
    if a.week and not WEEK.match(a.week):
        raise CliError({"error": "--week must look like 2026-W42"}, 2)
    res = env.api.diagnostics(a.week)
    if not WEEK.match(res.week):
        raise CliError({"error": f"unexpected week label {res.week!r}"})
    root = Path(a.dir or env.cfg.diagnostics_dir).expanduser()
    week_dir = root / res.week
    week_dir.mkdir(parents=True, exist_ok=True)
    report = root / f"{res.week}.md"
    report.write_text(res.markdown)
    files = [str(report)]
    for ex in res.extracts:
        if not EXTRACT_NAME.match(ex.name):
            raise CliError({"error": f"unexpected extract name {ex.name!r}"})
        name = ex.name if ex.name.endswith(".jsonl") else ex.name + ".jsonl"
        path = week_dir / name
        path.write_text(ex.jsonl if ex.jsonl.endswith("\n") or not ex.jsonl else ex.jsonl + "\n")
        files.append(str(path))
    return {"week": res.week, "files": files, "summary": summary_lines(res.markdown)}


def data_quality_reply(week: str, rows: list[dict[str, Any]], web_url: str | None) -> str:
    """One ops-channel message for the weekly data checks (`data_quality.jsonl`), or `NO_REPLY`
    when nothing is flagged. The checks exist because import bugs went unnoticed for weeks
    (2026-11: every order tagged Whole Foods, footer ads imported as purchases)."""
    out: list[str] = []
    for r in rows:
        if r.get("check") == "store_split" and r.get("flagged"):
            stores = sorted((r.get("by_store") or {}).items(), key=lambda kv: -kv[1])
            top = stores[0][0] if stores else "one store"
            out.append(
                f"{round(100 * float(r.get('top_share', 0)))}% of {r.get('lines')} receipt lines "
                f"were tagged {top}: check the importer's store tagging."
            )
    ads = [r for r in rows if r.get("check") == "ad_like_name"]
    if ads:
        planned = sum(1 for r in ads if r.get("planned"))
        names = ", ".join(str(r.get("item")) for r in ads[:3]) + (" …" if len(ads) > 3 else "")
        out.append(
            f"{len(ads)} item(s) look like ads or account lines"
            + (f", {planned} of them in this week's plan" if planned else "")
            + f": {names}."
        )
    stale = [r for r in rows if r.get("check") == "stale_runout_planned"]
    if stale:
        names = ", ".join(f"{r.get('item')} ({r.get('days_ago')} d)" for r in stale[:3])
        out.append(f"{len(stale)} planned item(s) ran out long ago: {names}.")
    if not out:
        return "NO_REPLY"
    link = f"\nDetails: {web_url.rstrip('/')}/insights" if web_url else ""
    return f"⚠️ Data check for {week}:\n" + "\n".join(f"- {line}" for line in out) + link


def cmd_diagnostics_check(env: Env) -> str:
    """Plain text for an OpenClaw command automation: the last complete week's data checks, or
    `NO_REPLY` when they're all clear."""
    res = env.api.diagnostics(env.args.week)
    ex = next((e for e in res.extracts if e.name in ("data_quality", "data_quality.jsonl")), None)
    rows = [json.loads(line) for line in (ex.jsonl if ex else "").splitlines() if line.strip()]
    return data_quality_reply(res.week, rows, env.cfg.web_url)


def reply_line(n: contracts.JobNotification, web_url: str | None) -> str:
    job = n.job
    if job.status == "failed":
        why = (job.error or n.summary).strip().rstrip(".")
        where = f" ({web_url.rstrip('/')}/cleanup)" if web_url else ""
        return f"⚠️ Couldn't read that photo: {why}. It's under Cleanup → failed jobs{where}."
    icon = "🧾" if job.job_type == "paper_receipt" else "🗑️"
    review = ""
    if n.review_ids and web_url:
        review = f" → {len(n.review_ids)} to review: {web_url.rstrip('/')}/cleanup"
    return f"{icon} {n.summary.strip()}{review}"


def cmd_jobs_replies(env: Env) -> str:
    """Plain text for an OpenClaw command automation: the replies to post, or `NO_REPLY`.

    Its stdout goes straight to Discord, so an API failure is never printed as JSON: it's
    `NO_REPLY` (the next run retries; unacknowledged jobs stay queued) until the outage has
    lasted `jobs.outage_alert_minutes`, then one ⚠️ line, and one ✅ line when it's back."""
    outage = OutageTracker(
        env.loaded.state_dir() / "jobs-replies-outage.json", env.cfg.jobs.outage_alert_minutes
    )
    try:
        res = env.api.call("GET", "/api/jobs/notifications")
    except api_mod.ApiError as err:
        alert, minutes = outage.failed(err, env.now(), "photo replies")
        env.log(f"jobs replies: API failed for {minutes} min: {err}")
        return alert or "NO_REPLY"
    back, lasted = outage.recovered(env.now())
    if lasted is not None:
        env.tel.emit("api_outage", command="jobs replies", minutes=lasted, alerted=bool(back))
    assert isinstance(res, contracts.JobNotificationsResponse)
    notes = res.notifications[: env.args.limit]
    guild = env.cfg.discord.guild_id
    lines: list[str] = []
    for n in notes:
        text = reply_line(n, env.cfg.web_url)
        job = n.job
        if len(notes) > 1 and job.discord_channel_id and job.discord_message_id:
            link = f"https://discord.com/channels/{guild}/{job.discord_channel_id}/{job.discord_message_id}"
            text = f"{text} ({link})"
        try:
            env.api.call(
                "POST",
                f"/api/jobs/{job.id}/notified",
                body={},
                idempotency_key=f"notified:{job.id}",
            )
        except api_mod.ApiError as err:
            # Post what's already acknowledged; this job and the rest stay queued for next run.
            env.log(f"jobs replies: notified {job.id} failed: {err}")
            break
        lines.append(text)
    if back:
        lines.insert(0, back)
    if not lines:
        return "NO_REPLY"
    only = notes[0].job
    if len(lines) == 1 and not back and only.discord_message_id:
        return f"[[reply_to:{only.discord_message_id}]] {lines[0]}"
    return "\n".join(lines)


def cmd_telemetry_emit(env: Env) -> Any:
    payload = _json_arg(env.args.payload, None) or {}
    if not isinstance(payload, dict):
        raise CliError({"error": "--payload must be a JSON object"}, 2)
    env.tel.emit(env.args.metric, **payload)
    return {"queued": 1}


def cmd_lock(env: Env) -> Any:
    a = env.args
    member = _member(env, a.member)
    lock = env.lock()
    if a.lock_cmd == "acquire":
        lease = lock.acquire(member.profile_name(), a.owner, a.ttl, hold_pid=False)
        return {"profile": lease.profile, "token": lease.token, "expires_at": lease.expires_at}
    if a.lock_cmd == "release":
        return {"released": lock.release(member.profile_name(), a.token)}
    return {"profile": member.profile_name(), "lease": lock.status(member.profile_name())}


def cmd_cdp_check(env: Env) -> Any:
    """Attach to a member's Chromium and open the cart page (read-only; smoke check)."""
    member = _member(env, env.args.member)
    profile = env.loaded.profile(member)
    with (
        env.lock().held(member.profile_name(), "cdp check"),
        env.driver_factory(profile.cdp_url) as driver,
    ):
        snap = driver.open("https://www.amazon.com/gp/cart/view.html")
    return {
        "member": member.name,
        "profile": member.profile_name(),
        "url": snap.url,
        "attached": True,
    }


def cmd_cdp_signin(env: Env) -> Any:
    """Hourly: is each PandaBase browser profile still signed in? Reads cookie names over CDP
    without opening a tab or a page, so it takes no profile lock (`signin_check.py`)."""
    cfg = env.cfg
    costco_profile = cfg.cart_member().profile if cfg.receipts.costco.orders_url else None
    results = []
    for profile_name in sorted({m.profile for m in cfg.members if m.profile}):
        profile = env.loaded.profiles[profile_name]
        results.append(
            signin_check.check(
                profile=profile_name,
                cdp_url=profile.cdp_url,
                sites=signin_check.sites_for(cfg.signin, costco=profile_name == costco_profile),
                cfg=cfg.signin,
                state_path=env.loaded.state_dir() / f"signin-{profile_name}.json",
                tel=env.tel,
                now=env.now(),
                tz=cfg.household_tz,
                read=env.jar_source,
            )
        )
    if env.args.reply:
        lines = [r.reply() for r in results if r.lines]
        return "\n".join(lines) if lines else "NO_REPLY"
    return {"profiles": [r.as_json() for r in results]}


def cmd_config_show(env: Env) -> Any:
    cfg = env.cfg
    return {
        "config_path": env.loaded.config_path,
        "api_base_url": cfg.api_base_url,
        "household_tz": cfg.household_tz,
        "today": env.household_today().isoformat(),
        "channels": cfg.discord.model_dump(),
        "members": [
            m.model_dump() | {"cdp_url": env.loaded.profile(m).cdp_url if m.profile else None}
            for m in cfg.members
        ],
        "token_set": bool(config_mod.setting(config_mod.TOKEN_ENV)),
    }


# Parser ----------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pandabase-tools", description=__doc__.split("\n")[0])
    p.add_argument("--config", help=f"pandabase.config.json (default ${config_mod.CONFIG_ENV})")
    sub = p.add_subparsers(dest="group", required=True)

    api_p = sub.add_parser("api", help="call one agent API route (contract-validated)")
    api_p.add_argument("method", choices=["get", "post", "GET", "POST"])
    api_p.add_argument("path")
    api_p.add_argument("-q", "--query", action="append", metavar="K=V")
    api_p.add_argument("--json")
    api_p.add_argument("--input", metavar="FILE")
    api_p.add_argument("--actor", metavar="DISCORD_ID")
    api_p.add_argument("--key", metavar="IDEMPOTENCY_KEY")
    api_p.set_defaults(fn=cmd_api)

    cart = sub.add_parser("cart").add_subparsers(dest="cmd", required=True)
    b = cart.add_parser("build", help="Saturday build: price checks → tier 1 → cart result")
    b.add_argument("--cycle-id")
    b.add_argument("--member", help="default: the cart member")
    b.add_argument("--reply", action="store_true", help="the Discord message, or NO_REPLY")
    b.set_defaults(fn=cmd_cart_build)
    pe = cart.add_parser("pending", help="lines the build left for tier 2 (reads state only)")
    pe.set_defaults(fn=cmd_cart_pending)
    f = cart.add_parser("finish", help="post the cart result after tier-2 fallback")
    f.add_argument("--cycle-id", required=True)
    f.add_argument("--outcomes", help='{"<line index>": "tier2"|"failed"}')
    f.add_argument("--order-id", action="append")
    f.set_defaults(fn=cmd_cart_finish)
    se = cart.add_parser("search", help="tier 2: search results as JSON candidates (no clicks)")
    se.add_argument("--member", help="default: the cart member")
    se.add_argument("--query", required=True)
    se.add_argument("--store", choices=sorted(cart_tier2.STORES), default="amazon")
    se.add_argument("--limit", type=int, help="≤ cart.tier2_search_limit")
    se.set_defaults(fn=cmd_cart_search)
    ad = cart.add_parser("add", help="tier 2: add one ASIN (guarded add-to-cart, never checkout)")
    ad.add_argument("--member", help="default: the cart member")
    ad.add_argument("--asin", required=True)
    ad.add_argument("--qty", type=int, default=1)
    ad.add_argument("--store", choices=sorted(cart_tier2.STORES), default="amazon")
    ad.set_defaults(fn=cmd_cart_add)
    pr = cart.add_parser("probe", help="weekly check: add buttons still found (no clicks)")
    pr.add_argument("--member", help="default: the cart member")
    pr.add_argument("--reply", action="store_true", help="ops-channel text or NO_REPLY")
    pr.set_defaults(fn=cmd_cart_probe)
    u = cart.add_parser("url", help="print the tier-1 add-to-cart URL (smoke)")
    u.add_argument("asin", nargs="+", metavar="ASIN[:QTY]")
    u.set_defaults(fn=cmd_cart_url)

    cyc = sub.add_parser("cycle").add_subparsers(dest="cmd", required=True)
    nu = cyc.add_parser("nudge", help="Friday: record the nudge, print the check-in (or NO_REPLY)")
    nu.set_defaults(fn=cmd_cycle_nudge)

    co = sub.add_parser("costco").add_subparsers(dest="cmd", required=True)
    cp = co.add_parser("plan", help="plan or move the Costco trip; prints its list for Discord")
    cp.add_argument("--when", required=True, help="YYYY-MM-DD, today, tomorrow or a weekday")
    cp.add_argument("--thread-id", help="the Discord message/thread the list is posted under")
    cp.set_defaults(fn=cmd_costco_plan)
    co.add_parser("done", help='"back from Costco": close the planned trip').set_defaults(
        fn=cmd_costco_done
    )
    co.add_parser("cancel", help="cancel the planned trip").set_defaults(fn=cmd_costco_cancel)
    for name in ("plan", "done", "cancel"):
        co.choices[name].add_argument("--actor", metavar="DISCORD_ID")
        co.choices[name].add_argument("--key", metavar="IDEMPOTENCY_KEY")

    rec = sub.add_parser("receipts").add_subparsers(dest="cmd", required=True)
    s = rec.add_parser("sweep", help="ingest final orders newer than the cursor (or --backfill)")
    s.add_argument("--vendor", choices=["amazon", "costco"], default="amazon")
    s.add_argument("--member", help="required for amazon; costco: default the cart member")
    s.add_argument("--backfill", action="store_true")
    s.add_argument("--due", action="store_true", help="costco: only if a sweep is scheduled")
    s.add_argument("--reply", action="store_true", help="costco: ops-channel text or NO_REPLY")
    s.add_argument("--max-orders", type=int)
    s.set_defaults(fn=cmd_receipts_sweep)
    i = rec.add_parser("ingest", help="ingest a receipt the agent extracted from page text")
    i.add_argument("--member", required=True)
    i.add_argument("--json")
    i.add_argument("--input", metavar="FILE")
    i.set_defaults(fn=cmd_receipts_ingest)

    ph = sub.add_parser("photo").add_subparsers(dest="cmd", required=True)
    ps = ph.add_parser("submit", help="classify, upload and create the audit job")
    ps.add_argument("--file")
    ps.add_argument("--media-key", help="re-file an uploaded photo (with --job-type)")
    ps.add_argument("--actor", required=True)
    ps.add_argument("--caption")
    ps.add_argument("--description", help="local (Ollama) image description, if any")
    ps.add_argument("--job-type", choices=["paper_receipt", "trash_cam"], help="human's choice")
    ps.add_argument("--channel-id")
    ps.add_argument("--message-id")
    ps.add_argument("--cycle-id")
    ps.set_defaults(fn=cmd_photo_submit)
    pc = ph.add_parser("classify")
    pc.add_argument("--caption")
    pc.add_argument("--description")
    pc.set_defaults(fn=cmd_photo_classify)

    d = sub.add_parser("diagnostics").add_subparsers(dest="cmd", required=True)
    dw = d.add_parser("write", help="fetch the weekly report and write /diagnostics")
    dw.add_argument("--week")
    dw.add_argument("--dir")
    dw.set_defaults(fn=cmd_diagnostics_write)
    dc = d.add_parser("check", help="ops message for flagged weekly data checks (or NO_REPLY)")
    dc.add_argument("--week")
    dc.set_defaults(fn=cmd_diagnostics_check)

    jb = sub.add_parser("jobs").add_subparsers(dest="cmd", required=True)
    jr = jb.add_parser("replies", help="text replies for finished photo jobs (or NO_REPLY)")
    jr.add_argument("--limit", type=int, default=10)
    jr.set_defaults(fn=cmd_jobs_replies)

    t = sub.add_parser("telemetry").add_subparsers(dest="cmd", required=True)
    te = t.add_parser("emit")
    te.add_argument("metric")
    te.add_argument("--payload", help="JSON object")
    te.set_defaults(fn=cmd_telemetry_emit)

    lk = sub.add_parser("lock", help="per-profile lease (manual browser work on a profile)")
    lk_sub = lk.add_subparsers(dest="lock_cmd", required=True)
    la = lk_sub.add_parser("acquire")
    la.add_argument("--member", required=True)
    la.add_argument("--owner", default="agent")
    la.add_argument("--ttl", type=float, default=900)
    lr = lk_sub.add_parser("release")
    lr.add_argument("--member", required=True)
    lr.add_argument("--token", required=True)
    ls = lk_sub.add_parser("status")
    ls.add_argument("--member", required=True)
    lk.set_defaults(fn=cmd_lock)

    cdp = sub.add_parser("cdp").add_subparsers(dest="cmd", required=True)
    cc = cdp.add_parser("check", help="attach to a member's Chromium (smoke)")
    cc.add_argument("--member", required=True)
    cc.set_defaults(fn=cmd_cdp_check)
    cs = cdp.add_parser(
        "signin", help="is each browser profile signed in? (cookie names only, loads no page)"
    )
    cs.add_argument("--reply", action="store_true", help="the ops-channel message, or NO_REPLY")
    cs.set_defaults(fn=cmd_cdp_signin)

    cfg = sub.add_parser("config").add_subparsers(dest="cmd", required=True)
    cfg.add_parser("show").set_defaults(fn=cmd_config_show)
    return p


def run(argv: Sequence[str] | None = None, env: Env | None = None) -> tuple[int, Any]:
    args = build_parser().parse_args(argv)
    if hasattr(args, "method"):
        args.method = args.method.upper()
    env = env or Env(args)
    env.args = args
    code, out = 0, None
    try:
        out = cast(Callable[[Env], Any], args.fn)(env)
    except CliError as err:
        code, out = err.code, err.payload
    except ProfileLocked as err:
        code, out = 3, {"error": "profile_locked", "profile": err.profile, "owner": err.owner}
    except guard.UnsafeUrl as err:
        code, out = 4, {"error": "refused_url", "reason": err.reason, "url": err.url}
    except api_mod.ApiError as err:
        code, out = 1, err.as_json()
    except ValidationError as err:
        code, out = 1, {"error": "invalid", "details": api_mod.validation_details(err)}
    except (KeyError, ValueError, FileNotFoundError) as err:
        code, out = 1, {"error": str(err).strip("'\"")}
    finally:
        if env._api is not None or env.tel.events:
            try:
                env.tel.flush(env.api, on_error=env.log)
            except Exception as err:
                env.log(f"telemetry dropped: {err}")
    return code, out


def main(argv: Sequence[str] | None = None, env: Env | None = None) -> int:
    code, out = run(argv, env)
    print(out if isinstance(out, str) else json.dumps(out, indent=1, default=str))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
