"""Flatten top-level union tool schemas before a Responses request reaches an Azure DeepSeek deployment.

The Codex desktop app (ChatGPT desktop, Codex 26.12) ships the bundled plugin
``codex-app-tools``. Two of its tools, ``automation_update`` and
``remove_attachment``, declare ``parameters`` as ``{"type": "object", "oneOf": [...]}``
with the branches behind ``$ref``. Azure GPT deployments accept that. Azure
DeepSeek-V4-Flash rejects the whole request with 400 ``invalid_function_parameters``:
"schema must have type 'object' and not have 'oneOf'/'anyOf'/'allOf'/'enum'/'const'/'not'
at the top level". One such tool among the ~68 Codex sends is enough to fail every turn.

For DeepSeek deployments only, each function tool with a rejected top-level shape
gets an equivalent-but-looser object schema: the properties of all branches are
merged (enum values of a shared property are unioned, other differing definitions
become a nested ``anyOf``, which Azure accepts below the top level), ``required``
keeps what every alternative requires, and ``$defs``/``definitions`` are kept so
nested ``$ref`` still resolve. The client validates the arguments it receives, so
the looser schema only widens what the model may propose. Tools that are already
valid, other deployments and other call types are left untouched.

Like ``codex_passthrough`` this module has no LiteLLM dependency, works on a copy
and returns None when nothing changes. The callback is registered through
``LiteLLM.runtime.callbacks.codex_passthrough``.
"""

from collections.abc import Mapping
from copy import deepcopy

from LiteLLM.runtime.codex_passthrough import responses_route


COMPOSITION_KEYS = ("oneOf", "anyOf", "allOf")
REJECTED_TOP_LEVEL_KEYS = COMPOSITION_KEYS + ("enum", "const", "not")
DEFINITION_KEYS = ("$defs", "definitions")
MAX_DEPTH = 16
MAX_NAMESPACE_DEPTH = 4


def deepseek_deployment(kwargs):
    """Return whether the selected deployment serves a DeepSeek model.

    The hook sees the deployment's model (``DeepSeek-V4-Flash`` on the HTTP
    handler path, ``azure/DeepSeek-V4-Flash`` on the client wrapper path) and,
    when the model entry sets ``baseModel``, ``base_model``.
    """
    names = [kwargs.get("model"), kwargs.get("base_model")]
    for key in ("litellm_params", "model_info"):
        nested = kwargs.get(key)
        if isinstance(nested, Mapping):
            names += [nested.get("model"), nested.get("base_model")]
    return any(isinstance(name, str) and "deepseek" in name.lower() for name in names)


def rejected_shape(parameters):
    """Return whether Azure DeepSeek rejects this ``parameters`` schema at the top level."""
    return isinstance(parameters, Mapping) and (
        parameters.get("type") != "object" or any(key in parameters for key in REJECTED_TOP_LEVEL_KEYS))


def _pointer(root, ref):
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return None
    node = root
    for part in ref[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, Mapping) or part not in node:
            return None
        node = node[part]
    return node


def _resolve(root, node):
    """Follow local ``$ref`` chains; None for external, missing or cyclic references."""
    seen = set()
    while isinstance(node, Mapping) and "$ref" in node:
        ref = node["$ref"]
        if ref in seen or len(seen) >= MAX_DEPTH:
            return None
        seen.add(ref)
        node = _pointer(root, ref)
    return node if isinstance(node, Mapping) else None


def _shape(root, node, depth=0):
    """Return ``(properties, required)`` accepted by ``node`` and its composition branches.

    ``properties`` maps each name to every definition seen, in first-seen order.
    """
    node = _resolve(root, node)
    if node is None or depth > MAX_DEPTH:
        return {}, set()
    properties = {}
    own = node.get("properties")
    if isinstance(own, Mapping):
        for name, schema in own.items():
            properties.setdefault(name, []).append(schema)
    required = {name for name in node.get("required") or () if isinstance(name, str)}
    for key in COMPOSITION_KEYS:
        branches = node.get(key)
        if not isinstance(branches, list) or not branches:
            continue
        shapes = [_shape(root, branch, depth + 1) for branch in branches]
        for branch_properties, _ in shapes:
            for name, schemas in branch_properties.items():
                properties.setdefault(name, []).extend(schemas)
        branch_required = [names for _, names in shapes]
        # allOf: every branch applies. oneOf/anyOf: only what all alternatives require.
        required |= set.union(*branch_required) if key == "allOf" else set.intersection(*branch_required)
    return properties, required


def _enum_values(schema):
    if isinstance(schema.get("enum"), list):
        return schema["enum"]
    return [schema["const"]] if "const" in schema else None


def _merge_property(root, schemas):
    distinct = []
    for schema in schemas:
        if schema not in distinct:
            distinct.append(schema)
    if len(distinct) == 1:
        return deepcopy(distinct[0])
    resolved = [_resolve(root, schema) for schema in distinct]
    if all(item is not None and _enum_values(item) is not None
           and set(item) <= {"type", "enum", "const", "description"} for item in resolved):
        types = {item.get("type") for item in resolved}
        if len(types) == 1:
            values = []
            for item in resolved:
                values += [value for value in _enum_values(item) if value not in values]
            merged = {"type": types.pop()} if None not in types else {}
            merged["enum"] = deepcopy(values)
            descriptions = list(dict.fromkeys(item["description"] for item in resolved if isinstance(item.get("description"), str)))
            if descriptions:
                merged["description"] = " ".join(descriptions)
            return merged
    return {"anyOf": deepcopy(distinct)}


def flatten_parameters(parameters):
    """Return one ``type: object`` schema accepting the union of the given schema's alternatives."""
    properties, required = _shape(parameters, parameters)
    result = {"type": "object",
              "properties": {name: _merge_property(parameters, schemas) for name, schemas in properties.items()}}
    names = [name for name in properties if name in required]
    if names:
        result["required"] = names
    if isinstance(parameters.get("description"), str):
        result["description"] = parameters["description"]
    for key in DEFINITION_KEYS:
        if key in parameters:
            result[key] = deepcopy(parameters[key])
    return result


def _needs_rewrite(tools, depth=0):
    for tool in tools:
        if not isinstance(tool, Mapping):
            continue
        if tool.get("type") == "function" and rejected_shape(tool.get("parameters")):
            return True
        nested = tool.get("tools")
        if isinstance(nested, list) and depth < MAX_NAMESPACE_DEPTH and _needs_rewrite(nested, depth + 1):
            return True
    return False


def _rewrite(tools, depth=0):
    result = []
    for tool in tools:
        if not isinstance(tool, Mapping):
            result.append(deepcopy(tool))
            continue
        item = {key: deepcopy(value) for key, value in tool.items() if key not in ("parameters", "tools")}
        if tool.get("type") == "function" and rejected_shape(tool.get("parameters")):
            item["parameters"] = flatten_parameters(tool["parameters"])
            if item.get("strict") is True:
                # Strict mode needs every property required; the merged schema cannot satisfy that.
                item["strict"] = False
        elif "parameters" in tool:
            item["parameters"] = deepcopy(tool["parameters"])
        if "tools" in tool:
            nested = tool["tools"]
            item["tools"] = _rewrite(nested, depth + 1) if isinstance(nested, list) and depth < MAX_NAMESPACE_DEPTH else deepcopy(nested)
        result.append(item)
    return result


def flatten_tool_schemas(kwargs, call_type):
    """Return a request copy with DeepSeek-compatible tool schemas, or None when nothing changes.

    Function tools inside ``namespace`` tools are covered. The caller's request and
    tools are never modified.
    """
    if not isinstance(kwargs, Mapping) or not responses_route(kwargs, call_type) or not deepseek_deployment(kwargs):
        return None
    tools = kwargs.get("tools")
    if not isinstance(tools, list) or not _needs_rewrite(tools):
        return None
    return {**kwargs, "tools": _rewrite(tools)}
