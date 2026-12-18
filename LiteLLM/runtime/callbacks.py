"""LiteLLM callbacks shipped in the reviewed Azure runtime image.

The Stage 6 backend renderer registers them in ``litellm_settings.callbacks``.
LiteLLM 1.104.0 imports a dotted callback name with importlib when no file of
that path exists beside /app/config/config.yaml; the image sets PYTHONPATH=/opt/llmgw.
"""

from litellm.integrations.custom_logger import CustomLogger

from LiteLLM.runtime.codex_passthrough import strip_codex_passthrough
from LiteLLM.runtime.tool_schema_compat import flatten_tool_schemas


class CodexPassthroughCompatibility(CustomLogger):
    """Request-only Responses compatibility; it logs, stores and exports nothing.

    Removes Codex's client-only input metadata (all deployments) and flattens tool
    schemas Azure DeepSeek rejects (DeepSeek deployments only). Returns None when
    neither step changes the request.
    """

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        stripped = strip_codex_passthrough(kwargs, call_type)
        flattened = flatten_tool_schemas(kwargs if stripped is None else stripped, call_type)
        return stripped if flattened is None else flattened


codex_passthrough = CodexPassthroughCompatibility()
