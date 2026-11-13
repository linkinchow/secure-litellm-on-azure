"""Flagship-model guard: stop a user's flagship-model calls once their spend reaches a threshold.

Policy lives in LiteLLM Metadata under ``flagship_guard`` at three levels: a dedicated global-policy team,
the user's teams, and the user. Two rules:

* Switch: for one user, if the global policy, the user's team level or the user turns it off
  (``"enabled": false``), the user is not limited. The team level is off only when every team the user
  belongs to is off. Not writing ``enabled`` (or leaving Metadata empty) never turns anything off.
* Values: thresholds, ``models`` and ``suggest_models`` come from the user if set, else from the user's
  teams, else from the global policy. Thresholds are taken as one group from the nearest level that sets
  any. Across several teams the strictest wins: lowest thresholds, union of model lists.

Bad configuration never blocks: a level whose ``flagship_guard`` is not an object is ignored, a field with
an unknown name or a wrong type is ignored, and a missing or malformed global policy disables the guard.

This module has no LiteLLM dependency; ``LiteLLM.runtime.callbacks.flagship_guard`` wires it in.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from math import isfinite
from zoneinfo import ZoneInfo

FIELD = "flagship_guard"
PREFIX = "[Flagship limit]"
_THRESHOLDS = ("threshold_percent", "threshold_usd")
_LISTS = ("models", "suggest_models")


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) and value > 0


def _names(value):
    return isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)


def level_policy(metadata):
    """The valid ``flagship_guard`` fields of one level, or None when the level is ignored.

    Returns {} for an absent policy (not written), a dict of the valid fields otherwise, and None when
    ``flagship_guard`` is present but not an object.
    """
    if not isinstance(metadata, Mapping) or FIELD not in metadata:
        return {}
    raw = metadata[FIELD]
    if not isinstance(raw, Mapping):
        return None
    policy = {}
    if isinstance(raw.get("enabled"), bool):
        policy["enabled"] = raw["enabled"]
    for name in _THRESHOLDS:
        if _number(raw.get(name)):
            policy[name] = float(raw[name])
    for name in _LISTS:
        if _names(raw.get(name)):
            policy[name] = [item.strip() for item in raw[name]]
    return policy


def unknown_fields(metadata):
    """Field names in ``flagship_guard`` that are misspelt or carry a wrong type (for the --check report)."""
    if not isinstance(metadata, Mapping) or not isinstance(metadata.get(FIELD), Mapping):
        return []
    valid = level_policy(metadata) or {}
    return sorted(str(name) for name in metadata[FIELD] if name not in valid)


@dataclass(frozen=True)
class Source:
    level: str            # "user", "team" or "global"
    team: str = ""        # team alias (or id) when level == "team"


@dataclass(frozen=True)
class Effective:
    limited: bool
    models: tuple = ()
    suggest: tuple = ()
    threshold_percent: float | None = None
    threshold_usd: float | None = None
    source: Source | None = None          # where the thresholds came from
    teams: tuple = field(default_factory=tuple)


def resolve(global_metadata, team_metadata, user_metadata):
    """Effective policy for one user.

    ``global_metadata`` is the global-policy team's Metadata, or None when that team is missing (guard off).
    ``team_metadata`` maps team label -> Metadata for every team the user belongs to (excluding the global
    team). ``user_metadata`` is the user's Metadata.
    """
    off = Effective(limited=False)
    if global_metadata is None:
        return off
    glob = level_policy(global_metadata)
    if glob is None or glob.get("enabled") is False:
        return off
    user = level_policy(user_metadata) or {}
    if user.get("enabled") is False:
        return off
    teams = {label: (level_policy(meta) or {}) for label, meta in (team_metadata or {}).items()}
    if teams and all(policy.get("enabled") is False for policy in teams.values()):
        return off

    def nearest_list(name):
        if name in user:
            return tuple(user[name])
        from_teams = [item for policy in teams.values() for item in policy.get(name, [])]
        if from_teams:
            return tuple(dict.fromkeys(from_teams))
        return tuple(glob.get(name, []))

    percent = usd = None
    source = None
    if any(name in user for name in _THRESHOLDS):
        percent, usd, source = user.get("threshold_percent"), user.get("threshold_usd"), Source("user")
    else:
        setting = {label: policy for label, policy in teams.items() if any(name in policy for name in _THRESHOLDS)}
        if setting:
            percents = {label: p["threshold_percent"] for label, p in setting.items() if "threshold_percent" in p}
            usds = {label: p["threshold_usd"] for label, p in setting.items() if "threshold_usd" in p}
            percent = min(percents.values()) if percents else None
            usd = min(usds.values()) if usds else None
            # Name the team behind the lower percent (or the lower amount when no percent is set).
            label = min(percents, key=percents.get) if percents else min(usds, key=usds.get)
            source = Source("team", label)
        elif any(name in glob for name in _THRESHOLDS):
            percent, usd, source = glob.get("threshold_percent"), glob.get("threshold_usd"), Source("global")

    return Effective(limited=True, models=nearest_list("models"), suggest=nearest_list("suggest_models"),
                     threshold_percent=percent, threshold_usd=usd, source=source, teams=tuple(teams))


def own_reservation(reservation, counter_key):
    """This request's budget reservation on ``counter_key`` (LiteLLM 1.104 ``budget_reservation``), 0 when none."""
    if not isinstance(reservation, Mapping):
        return 0.0
    total = 0.0
    for entry in reservation.get("entries") or []:
        if isinstance(entry, Mapping) and entry.get("counter_key") == counter_key:
            try:
                total += float(entry.get("reserved_cost") or 0.0)
            except (TypeError, ValueError):
                pass
    return total


def reset_date(resets_at, timezone_name):
    """The calendar date a budget restarts, in the budget-reset timezone (``litellm_settings.timezone``).

    LiteLLM stores ``budget_reset_at`` in UTC; with ``Asia/Shanghai`` a monthly budget restarts at 2026-12-01 00:00
    local, stored as 2026-11-30 16:00 UTC, so formatting the UTC value would name the day before. An unknown or
    empty name means UTC, as in LiteLLM. Returns "" when the reset time is unknown.
    """
    if not isinstance(resets_at, datetime):
        return ""
    try:
        zone = ZoneInfo(timezone_name) if timezone_name else timezone.utc
    except Exception:  # noqa: BLE001  # LiteLLM falls back to UTC on any bad name
        zone = timezone.utc
    moment = resets_at if resets_at.tzinfo else resets_at.replace(tzinfo=timezone.utc)
    return moment.astimezone(zone).strftime("%Y-%m-%d")


@dataclass(frozen=True)
class Decision:
    block: bool
    message: str = ""


def decide(policy, model, spend, max_budget, resets_at=""):
    """Block the call when ``model`` is a flagship model for this user and ``spend`` reached a threshold.

    ``max_budget`` is the user's total budget (None or 0 when unset, which disables the percent threshold).
    ``resets_at`` is a display date for when the period restarts ("" when unknown).
    """
    if not policy.limited or model not in policy.models:
        return Decision(False)
    limits = []
    if policy.threshold_percent is not None and _number(max_budget):
        limits.append(("percent", max_budget * policy.threshold_percent / 100))
    if policy.threshold_usd is not None:
        limits.append(("usd", policy.threshold_usd))
    if not limits:
        return Decision(False)
    kind, limit = min(limits, key=lambda item: item[1])
    if spend < limit:
        return Decision(False)
    return Decision(True, message(policy, model, spend, max_budget, kind, resets_at))


def _source_text(source):
    if source is None or source.level == "global":
        return "(default)"
    if source.level == "user":
        return "set for you"
    return f'set for team "{source.team}"'


def _money(value):
    """$2,460.00 for amounts of a dollar or more; small amounts keep their significant digits ($0.00032)."""
    if abs(value) >= 1 or value == 0:
        return f"${value:,.2f}"
    return "$" + f"{value:.6f}".rstrip("0").rstrip(".")


def message(policy, model, spend, max_budget, kind, resets_at):
    where = _source_text(policy.source)
    if kind == "percent":
        used = spend / max_budget * 100
        head = (f"You have used {used:.0f}% of this period's budget ({_money(spend)} / {_money(max_budget)}), "
                f"reaching the {policy.threshold_percent:g}% limit {where}.")
    else:
        head = f"You have spent {_money(spend)} this period, reaching the {_money(policy.threshold_usd)} limit {where}."
    until = f"until {resets_at}" if resets_at else "until your budget resets"
    alternatives = ", ".join(name for name in policy.suggest if name != model)
    advice = f"Please use {alternatives} or another model, or contact your administrator." if alternatives \
        else "Please use a non-flagship model, or contact your administrator."
    return f"{PREFIX} {head} Flagship model {model} is paused {until}. {advice}"
