"""LiteLLM callbacks shipped in the reviewed Azure runtime image.

The Stage 6 backend renderer registers them in ``litellm_settings.callbacks``.
LiteLLM 1.104.0 imports a dotted callback name with importlib when no file of
that path exists beside /app/config/config.yaml; the image sets PYTHONPATH=/opt/llmgw.
"""

import os

from fastapi import HTTPException
from litellm._logging import verbose_proxy_logger
from litellm.integrations.custom_logger import CustomLogger

from LiteLLM.runtime.codex_passthrough import strip_codex_passthrough
from LiteLLM.runtime import flagship_guard as guard


class CodexPassthroughCompatibility(CustomLogger):
    """Request-only Responses compatibility; it logs, stores and exports nothing."""

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        return strip_codex_passthrough(kwargs, call_type)


codex_passthrough = CodexPassthroughCompatibility()


GLOBAL_TEAM_ENV = "LLMGW_FLAGSHIP_GLOBAL_TEAM_ID"


class FlagshipGuard(CustomLogger):
    """Reject flagship-model calls once a user's spend reaches their threshold (see flagship_guard.py).

    Runs after authentication and LiteLLM's own budget checks, before a deployment is chosen. It reads
    only cached user/team objects and the shared spend counter, never request content, and lets the call
    through on any error of its own. A rejected call is a 400 that LiteLLM records in Spend Logs: Codex 0.164
    retries 401, 403 and 422 five times before showing them, but shows a 400 at once.
    """

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        try:
            message = await self._rejection(user_api_key_dict, data)
        except Exception:  # noqa: BLE001  # a guard failure must never block model access
            verbose_proxy_logger.exception("flagship_guard: evaluation failed; request allowed")
            return data
        if message:
            raise HTTPException(status_code=400, detail=message)
        return data

    async def _rejection(self, auth, data):
        global_team_id = os.environ.get(GLOBAL_TEAM_ENV, "").strip()
        model = data.get("model") if isinstance(data, dict) else None
        user_id = getattr(auth, "user_id", None)
        if not global_team_id or not isinstance(model, str) or not user_id:
            return ""  # guard not configured, no model name, or a service-account key (no holder)

        from litellm.proxy.auth.auth_checks import get_team_object, get_user_object
        from litellm.proxy.proxy_server import get_current_spend, llm_router, prisma_client, user_api_key_cache

        model = (getattr(llm_router, "model_group_alias", None) or {}).get(model, model)
        if isinstance(model, dict):  # alias entry with hidden flag: {"model": ..., "hidden": ...}
            model = model.get("model")

        async def team(team_id):
            try:
                return await get_team_object(team_id=team_id, prisma_client=prisma_client, user_api_key_cache=user_api_key_cache)
            except HTTPException:
                return None  # deleted team

        global_team = await team(global_team_id)
        global_metadata = None if global_team is None else (global_team.metadata or {})
        user = await get_user_object(user_id=user_id, prisma_client=prisma_client,
                                     user_api_key_cache=user_api_key_cache, user_id_upsert=False)
        if user is None:
            return ""
        team_metadata = {}
        for team_id in user.teams or []:
            if team_id == global_team_id:
                continue
            member_of = await team(team_id)
            if member_of is not None:
                team_metadata[member_of.team_alias or team_id] = member_of.metadata or {}

        policy = guard.resolve(global_metadata, team_metadata, user.metadata or {})
        if not policy.limited or model not in policy.models:
            return ""
        counter_key = f"spend:user:{user.user_id}"
        spend = await get_current_spend(counter_key=counter_key, fallback_spend=user.spend or 0.0, max_budget=user.max_budget)
        # LiteLLM 1.104 reserves this request's estimated maximum cost on the counter during auth; the threshold
        # is about money already spent, so take this request's own reservation back out.
        spend = max(0.0, float(spend or 0) - guard.own_reservation(getattr(auth, "budget_reservation", None), counter_key))
        resets = getattr(user, "budget_reset_at", None)
        resets_at = resets.strftime("%Y-%m-%d") if hasattr(resets, "strftime") else ""
        return guard.decide(policy, model, spend, user.max_budget, resets_at).message



flagship_guard = FlagshipGuard()
