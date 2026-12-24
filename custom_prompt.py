import json
import logging
from fastapi import HTTPException
import pprint
from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy._types import UserAPIKeyAuth
import json
import random

logger = logging.getLogger("budget_fallback")

FALLBACK_CLAUDE_MODEL = "claude-haiku-5-5"
FALLBACK_GPT_MODEL = "gpt-5.4-nano"  # Állítsd be a LiteLLM config.yaml-ban szereplő pontos GPT nano névre
EXTRA_FALLBACK_BUDGET = 2.0
STATE_CACHE_TTL = 20
MAX_TOKENS_CAP = 4096


def _is_gpt_model(model_name: str | None) -> bool:
    if not model_name:
        return False
    normalized = model_name.lower()
    return normalized.startswith("gpt-") or "/gpt-" in normalized


class BudgetFallback(CustomLogger):
    async def async_pre_call_hook(
        self, user_api_key_dict: UserAPIKeyAuth, cache, data: dict, call_type: str
    ):
        print(call_type)
        # Nem chat hívás: ne menjen át (kiegészíti az allowed_routes-t)
        user_id = user_api_key_dict.user_id
        if not user_id:
            raise HTTPException(status_code=403, detail="Key is not bound to a user.")

        # Fail-closed: ha nem tudjuk ellenőrizni a keretet, nem engedünk át
        try:
            action = await self._decide(user_id, cache, data, call_type)
        except Exception as e:
            logger.error("budget check failed: %s", e)
            raise HTTPException(status_code=503, detail="Service temporarily unavailable.")

        if action == "block":
            raise HTTPException(
                status_code=403,
                detail="A keret (és a bónusz limit is) elfogyott.",
            )

        return data

    async def _get_budget_state(self, user_id: str, cache):
        key = f"fallback_state:{user_id}"
        cached = await cache.async_get_cache(key=key)
        if cached is not None:
            return tuple(cached)

        from litellm.proxy.proxy_server import prisma_client
        if prisma_client is None:
            raise RuntimeError("no db client")

        user = await prisma_client.db.litellm_usertable.find_unique(
            where={"user_id": user_id}
        )
        if not user:
            raise RuntimeError("user not found")

        meta = user.metadata or {}
        if isinstance(meta, str):
            meta = json.loads(meta)

        budget = meta.get("fallback_budget")
        state = (
            float(budget) if budget is not None else None,
            float(user.spend or 0.0),
        )
        await cache.async_set_cache(key=key, value=state, ttl=STATE_CACHE_TTL)
        return state

    async def _decide(self, user_id: str, cache, data: dict, call_type) -> str:
        budget, spend = await self._get_budget_state(user_id, cache)
        if budget is None:
            return "allow"
        if spend < budget:
            return "allow"
        if call_type not in ("completion", "acompletion"):
            return "block"
        if spend < budget + EXTRA_FALLBACK_BUDGET:
            requested_model = data.get("model")
            fallback_model = (
                FALLBACK_GPT_MODEL
                if _is_gpt_model(requested_model)
                else FALLBACK_CLAUDE_MODEL
            )
            data["model"] = fallback_model
            meta = data.setdefault("metadata", {})
            meta["budget_fallback"] = True
            meta["original_model"] = requested_model
            return "allow"
        return "block"



proxy_handler_instance = BudgetFallback()