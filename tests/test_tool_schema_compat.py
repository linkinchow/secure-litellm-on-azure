import asyncio
import copy
import importlib.util
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from LiteLLM.runtime.codex_passthrough import CODEX_PASSTHROUGH, RESPONSES_CALL_TYPES
from LiteLLM.runtime.tool_schema_compat import (
    deepseek_deployment, flatten_parameters, flatten_tool_schemas, rejected_shape,
)


CALLBACK = "LiteLLM.runtime.callbacks.codex_passthrough"

# Shapes as sent by the Codex desktop app (codex-app-tools plugin, 2026-12-18); automation_update is
# condensed to its four $ref branches, the shared $ref chain and the nullable anyOf fields.
REMOVE_ATTACHMENT = {
    "type": "object",
    "properties": {},
    "oneOf": [
        {"type": "object",
         "properties": {"attachment_type": {"type": "string", "enum": ["worktree"]},
                        "path": {"type": "string", "description": "Absolute path to the existing Git worktree."}},
         "required": ["attachment_type", "path"], "additionalProperties": False},
        {"type": "object",
         "properties": {"attachment_type": {"type": "string", "enum": ["pull_request"]}, "url": {"type": "string"}},
         "required": ["attachment_type", "url"], "additionalProperties": False},
    ],
}
AUTOMATION_UPDATE = {
    "type": "object",
    "properties": {},
    "oneOf": [{"$ref": "#/$defs/view"}, {"$ref": "#/$defs/create"}, {"$ref": "#/$defs/update"}, {"$ref": "#/$defs/delete"}],
    "$defs": {
        "id": {"$ref": "#/$defs/string"},
        "string": {"type": "string"},
        "nullableString": {"anyOf": [{"$ref": "#/$defs/string"}, {"type": "null"}]},
        "createMode": {"type": "string", "enum": ["create", "suggested_create"]},
        "view": {"type": "object", "properties": {"id": {"$ref": "#/$defs/id"}, "mode": {"type": "string", "enum": ["view"]}},
                 "required": ["mode", "id"], "additionalProperties": False},
        "create": {"type": "object",
                   "properties": {"mode": {"$ref": "#/$defs/createMode"}, "name": {"$ref": "#/$defs/string"},
                                  "prompt": {"type": "string"}, "rrule": {"$ref": "#/$defs/string"},
                                  "projectId": {"$ref": "#/$defs/nullableString"}},
                   "required": ["mode", "name", "prompt", "rrule"], "additionalProperties": False},
        "update": {"type": "object",
                   "properties": {"id": {"$ref": "#/$defs/id"}, "mode": {"type": "string", "enum": ["update", "suggested_update"]},
                                  "rrule": {"$ref": "#/$defs/nullableString"}},
                   "required": ["mode", "id"], "additionalProperties": False},
        "delete": {"type": "object", "properties": {"id": {"$ref": "#/$defs/id"}, "mode": {"const": "delete", "type": "string"}},
                   "required": ["mode", "id"], "additionalProperties": False},
    },
}
EXEC_COMMAND = {"type": "object", "properties": {"cmd": {"type": "string"}}, "required": ["cmd"], "additionalProperties": False}


def function(name, parameters, **extra):
    return {"type": "function", "name": name, "description": name + " tool", "parameters": copy.deepcopy(parameters), **extra}


def codex_app_request(model="DeepSeek-V4-Flash"):
    return {
        "model": model,
        "stream": True,
        "litellm_metadata": {"model_group": "DeepSeek-V4-Flash"},
        "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "tools": [
            function("exec_command", EXEC_COMMAND),
            {"type": "custom", "name": "apply_patch", "format": {"type": "grammar"}},
            {"type": "namespace", "name": "mcp__codex_app", "description": "app tools", "tools": [
                function("list_threads", {"type": "object", "properties": {}}),
                function("automation_update", AUTOMATION_UPDATE, strict=False),
                function("remove_attachment", REMOVE_ATTACHMENT),
            ]},
            {"type": "web_search"},
        ],
    }


def assert_accepted_by_azure_deepseek(testcase, tools):
    for tool in tools:
        if tool.get("type") == "function":
            testcase.assertFalse(rejected_shape(tool["parameters"]), tool["name"])
        for nested in tool.get("tools", ()):
            testcase.assertFalse(rejected_shape(nested["parameters"]), nested["name"])


class RejectedShapeTests(unittest.TestCase):
    def test_matches_the_azure_rule(self):
        self.assertFalse(rejected_shape(EXEC_COMMAND))
        self.assertFalse(rejected_shape({"type": "object", "properties": {"a": {"anyOf": [{"type": "string"}, {"type": "null"}]}}}))
        self.assertTrue(rejected_shape(REMOVE_ATTACHMENT))
        self.assertTrue(rejected_shape(AUTOMATION_UPDATE))
        for schema in ({"properties": {}}, {"type": "string"}, {"type": "object", "enum": [{}]},
                       {"type": "object", "const": {}}, {"type": "object", "not": {}}, {"type": "object", "allOf": []}):
            with self.subTest(schema=schema):
                self.assertTrue(rejected_shape(schema))
        self.assertFalse(rejected_shape(None))


class FlattenParametersTests(unittest.TestCase):
    def test_branches_merge_into_one_object(self):
        result = flatten_parameters(REMOVE_ATTACHMENT)
        self.assertEqual(result, {
            "type": "object",
            "properties": {
                "attachment_type": {"type": "string", "enum": ["worktree", "pull_request"]},
                "path": {"type": "string", "description": "Absolute path to the existing Git worktree."},
                "url": {"type": "string"},
            },
            "required": ["attachment_type"],
        })

    def test_ref_branches_resolve_and_defs_are_kept(self):
        result = flatten_parameters(AUTOMATION_UPDATE)
        self.assertFalse(rejected_shape(result))
        self.assertEqual(list(result["properties"]), ["id", "mode", "name", "prompt", "rrule", "projectId"])
        # Enum and const values of the shared discriminator are unioned, so every mode stays reachable.
        self.assertEqual(result["properties"]["mode"],
                         {"type": "string", "enum": ["view", "create", "suggested_create", "update", "suggested_update", "delete"]})
        # Same definition everywhere: kept as is, nested $ref still resolves through the kept $defs.
        self.assertEqual(result["properties"]["id"], {"$ref": "#/$defs/id"})
        # Different definitions: a nested anyOf, which Azure accepts below the top level.
        self.assertEqual(result["properties"]["rrule"], {"anyOf": [{"$ref": "#/$defs/string"}, {"$ref": "#/$defs/nullableString"}]})
        self.assertEqual(result["required"], ["mode"])
        self.assertEqual(result["$defs"], AUTOMATION_UPDATE["$defs"])
        self.assertNotIn("oneOf", result)
        self.assertNotIn("additionalProperties", result)

    def test_all_of_requires_every_branch(self):
        schema = {"allOf": [{"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]},
                            {"type": "object", "properties": {"b": {"type": "integer"}}, "required": ["b"]}],
                  "description": "both"}
        self.assertEqual(flatten_parameters(schema), {
            "type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "integer"}},
            "required": ["a", "b"], "description": "both"})

    def test_own_properties_and_nested_composition_are_kept(self):
        schema = {"type": "object", "properties": {"common": {"type": "string"}}, "required": ["common"],
                  "anyOf": [{"oneOf": [{"properties": {"x": {"type": "string"}}, "required": ["x"]},
                                       {"properties": {"x": {"type": "string"}, "y": {"type": "number"}}, "required": ["x", "y"]}]},
                            {"properties": {"x": {"type": "string"}}, "required": ["x"]}]}
        result = flatten_parameters(schema)
        self.assertEqual(result["properties"], {"common": {"type": "string"}, "x": {"type": "string"}, "y": {"type": "number"}})
        self.assertEqual(result["required"], ["common", "x"])

    def test_unresolvable_and_cyclic_references_do_not_fail(self):
        schema = {"oneOf": [{"$ref": "https://example.invalid/schema.json"}, {"$ref": "#/$defs/missing"},
                            {"$ref": "#/$defs/loop"}, {"type": "object", "properties": {"q": {"type": "string"}}}],
                  "$defs": {"loop": {"$ref": "#/$defs/loop"}}}
        result = flatten_parameters(schema)
        self.assertEqual(result["properties"], {"q": {"type": "string"}})
        self.assertNotIn("required", result)
        self.assertFalse(rejected_shape(result))

    def test_top_level_enum_or_type_without_properties_becomes_an_empty_object(self):
        for schema in ({"type": "string", "enum": ["a"]}, {}, {"type": "object", "not": {"required": ["a"]}}):
            with self.subTest(schema=schema):
                self.assertEqual(flatten_parameters(schema), {"type": "object", "properties": {}})

    def test_input_is_not_modified(self):
        schema = copy.deepcopy(AUTOMATION_UPDATE)
        result = flatten_parameters(schema)
        self.assertEqual(schema, AUTOMATION_UPDATE)
        result["$defs"]["string"]["type"] = "integer"
        self.assertEqual(schema, AUTOMATION_UPDATE)


class DeepSeekDeploymentTests(unittest.TestCase):
    def test_deployment_names_and_base_models(self):
        for kwargs in ({"model": "DeepSeek-V4-Flash"}, {"model": "azure/deepseek-v4-flash"},
                       {"model": "azure/ds-coding", "base_model": "azure/deepseek-v4-flash"},
                       {"model": "x", "litellm_params": {"model": "azure/DeepSeek-R2"}},
                       {"model": "x", "model_info": {"base_model": "azure/deepseek-v4-flash"}}):
            with self.subTest(kwargs=kwargs):
                self.assertTrue(deepseek_deployment(kwargs))
        for kwargs in ({"model": "gpt-6-luna"}, {"model": "azure/gpt-6.1"}, {}, {"model": None, "litellm_params": "deepseek"}):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(deepseek_deployment(kwargs))


class FlattenToolSchemasTests(unittest.TestCase):
    def test_deepseek_responses_request_is_rewritten_on_all_routes(self):
        for route in sorted(RESPONSES_CALL_TYPES):
            with self.subTest(route=route):
                request = codex_app_request()
                result = flatten_tool_schemas(request, route)
                self.assertEqual(request, codex_app_request())
                assert_accepted_by_azure_deepseek(self, result["tools"])
                app = result["tools"][2]
                self.assertEqual({key: value for key, value in app.items() if key != "tools"},
                                 {"type": "namespace", "name": "mcp__codex_app", "description": "app tools"})
                self.assertEqual([tool["name"] for tool in app["tools"]], ["list_threads", "automation_update", "remove_attachment"])
                self.assertEqual(app["tools"][1]["parameters"], flatten_parameters(AUTOMATION_UPDATE))
                self.assertEqual(app["tools"][2]["parameters"], flatten_parameters(REMOVE_ATTACHMENT))
                self.assertEqual(app["tools"][1]["description"], "automation_update tool")
                self.assertFalse(app["tools"][1]["strict"])
                # Valid tools and everything else in the request are unchanged.
                original = codex_app_request()
                self.assertEqual(result["tools"][0], original["tools"][0])
                self.assertEqual(result["tools"][1], original["tools"][1])
                self.assertEqual(result["tools"][3], original["tools"][3])
                self.assertEqual(app["tools"][0], original["tools"][2]["tools"][0])
                self.assertEqual({key: value for key, value in result.items() if key != "tools"},
                                 {key: value for key, value in original.items() if key != "tools"})

    def test_enum_call_type_and_compact_fallback(self):
        route = SimpleNamespace(value="aresponses")
        self.assertIsNotNone(flatten_tool_schemas(codex_app_request(), route))
        request = codex_app_request()
        request["litellm_logging_obj"] = SimpleNamespace(call_type="acompact_responses")
        self.assertIsNotNone(flatten_tool_schemas(request, None))

    def test_strict_tools_lose_strict_mode(self):
        request = codex_app_request()
        request["tools"] = [function("remove_attachment", REMOVE_ATTACHMENT, strict=True)]
        result = flatten_tool_schemas(request, "aresponses")
        self.assertFalse(result["tools"][0]["strict"])
        self.assertTrue(request["tools"][0]["strict"])

    def test_result_shares_no_objects_with_the_caller(self):
        request = codex_app_request()
        result = flatten_tool_schemas(request, "aresponses")
        result["tools"][0]["parameters"]["properties"]["cmd"]["type"] = "integer"
        result["tools"][2]["tools"][0]["parameters"]["properties"]["added"] = {}
        self.assertEqual(request, codex_app_request())

    def test_gpt_deployments_keep_their_schemas(self):
        for model in ("gpt-6-luna", "azure/gpt-6.1", "gpt-6.3-astra"):
            with self.subTest(model=model):
                request = codex_app_request(model)
                self.assertIsNone(flatten_tool_schemas(request, "aresponses"))

    def test_other_call_types_and_valid_requests_are_untouched(self):
        for route in ("acompletion", "completion", "aembedding", None, "unknown"):
            with self.subTest(route=route):
                self.assertIsNone(flatten_tool_schemas(codex_app_request(), route))
        request = codex_app_request()
        request["tools"] = [function("exec_command", EXEC_COMMAND), {"type": "namespace", "name": "n", "tools": [function("t", EXEC_COMMAND)]}]
        self.assertIsNone(flatten_tool_schemas(request, "aresponses"))
        for tools in (None, "tools", [], ["raw", 3, None]):
            with self.subTest(tools=tools):
                request = codex_app_request()
                request["tools"] = tools
                self.assertIsNone(flatten_tool_schemas(request, "aresponses"))
        self.assertIsNone(flatten_tool_schemas(["not", "a", "mapping"], "aresponses"))

    def test_non_function_tools_with_parameters_are_left_alone(self):
        request = codex_app_request()
        request["tools"] = [{"type": "custom", "name": "c", "parameters": {"oneOf": []}}]
        self.assertIsNone(flatten_tool_schemas(request, "aresponses"))

    def test_non_mapping_tools_are_preserved_in_order(self):
        request = codex_app_request()
        request["tools"] = ["raw", function("remove_attachment", REMOVE_ATTACHMENT), ["nested"], 3]
        result = flatten_tool_schemas(request, "aresponses")
        self.assertEqual(result["tools"][0], "raw")
        self.assertEqual(result["tools"][2], ["nested"])
        self.assertIsNot(result["tools"][2], request["tools"][2])
        self.assertEqual(result["tools"][3], 3)
        assert_accepted_by_azure_deepseek(self, [result["tools"][1]])


@unittest.skipUnless(importlib.util.find_spec("litellm") or os.environ.get("RUN_RUNTIME_CALLBACK_TESTS") == "1",
                     "LiteLLM is installed in the reviewed runtime image")
class ToolSchemaCallbackTests(unittest.TestCase):
    def load_callback(self):
        from litellm.proxy.types_utils.utils import get_instance_fn

        with tempfile.TemporaryDirectory() as directory:
            return get_instance_fn(value=CALLBACK, config_file_path=os.path.join(directory, "config.yaml"))

    def test_litellm_dispatch_flattens_deepseek_and_keeps_gpt(self):
        import litellm
        from litellm.utils import async_pre_call_deployment_hook

        hook = self.load_callback()
        with patch.object(litellm, "callbacks", [hook]):
            request = codex_app_request("azure/DeepSeek-V4-Flash")
            result = asyncio.run(async_pre_call_deployment_hook(request, "aresponses"))
            assert_accepted_by_azure_deepseek(self, result["tools"])
            self.assertEqual(request, codex_app_request("azure/DeepSeek-V4-Flash"))

            gpt = asyncio.run(async_pre_call_deployment_hook(codex_app_request("azure/gpt-6.1"), "aresponses"))
            self.assertEqual(gpt["tools"], codex_app_request()["tools"])

    def test_passthrough_strip_and_schema_flattening_combine(self):
        hook = self.load_callback()
        request = codex_app_request()
        request["input"][0][CODEX_PASSTHROUGH] = {"content_item_metadata": []}
        result = asyncio.run(hook.async_pre_call_deployment_hook(request, "aresponses"))
        self.assertNotIn(CODEX_PASSTHROUGH, result["input"][0])
        assert_accepted_by_azure_deepseek(self, result["tools"])
        self.assertIn(CODEX_PASSTHROUGH, request["input"][0])

        only_strip = codex_app_request("gpt-6-luna")
        only_strip["input"][0][CODEX_PASSTHROUGH] = {"content_item_metadata": []}
        result = asyncio.run(hook.async_pre_call_deployment_hook(only_strip, "aresponses"))
        self.assertNotIn(CODEX_PASSTHROUGH, result["input"][0])
        self.assertEqual(result["tools"], codex_app_request()["tools"])

        self.assertIsNone(asyncio.run(hook.async_pre_call_deployment_hook(codex_app_request("gpt-6-luna"), "aresponses")))
        self.assertIsNone(asyncio.run(hook.async_pre_call_deployment_hook(codex_app_request(), "acompletion")))


if __name__ == "__main__":
    unittest.main()
