"""The Claude client, against a fake SDK: no network, no key, no spend.

What is pinned here is the translation layer, because that is the part that
fails silently: a tool call stored by one provider's shape and replayed in
another's, or a request that the API rejects only once a real key is on the
device.
"""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from aipi5.core.config import LLMConfig
from aipi5.llm import anthropic_client as mod
from aipi5.llm.anthropic_client import AnthropicClient
from aipi5.llm.conversation import Conversation


def _response(blocks, stop="end_turn"):
    return SimpleNamespace(content=blocks, stop_reason=stop)


class FakeMessages:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        return self.responses.pop(0)


class FakeSDK:
    def __init__(self, responses):
        self.messages = FakeMessages(responses)

    def with_options(self, **_):
        return self

    def close(self):
        pass


class FakeToolbox:
    def __init__(self):
        self.calls = []

    def schemas(self):
        return [{"type": "function", "name": "get_weather",
                 "description": "The weather.",
                 "parameters": {"type": "object", "properties": {},
                                "required": [],
                                "additionalProperties": False}},
                {"type": "web_search"}]

    def call(self, name, arguments):
        self.calls.append((name, json.loads(arguments)))
        return json.dumps({"ok": True, "temp": 61})


def _client(responses, **cfg):
    client = AnthropicClient(LLMConfig(**cfg), api_key="")
    client._client = FakeSDK(responses)
    client._error = None
    return client


class TestARequest(unittest.TestCase):
    def test_no_key_is_a_clear_degraded_mode(self):
        client = AnthropicClient(LLMConfig(), api_key="")
        self.assertFalse(client.available)
        self.assertIn("ANTHROPIC_API_KEY", client.error)

    def test_thinking_has_room_and_effort_is_low(self):
        client = _client([_response([{"type": "text", "text": "Hi."}])],
                         max_output_tokens=400)
        conversation = Conversation(8, 600)
        conversation.user("hello")
        reply = client.respond(conversation, "Be brief.")
        self.assertTrue(reply.ok)
        self.assertEqual(reply.text, "Hi.")
        sent = client._client.messages.requests[0]
        self.assertEqual(sent["max_tokens"], 400 + mod.THINKING_HEADROOM)
        self.assertEqual(sent["output_config"], {"effort": "low"})
        self.assertEqual(sent["system"], "Be brief.")
        self.assertNotIn("thinking", sent)

    def test_web_search_uses_the_current_tool_version(self):
        tools = mod._anthropic_tools(FakeToolbox().schemas())
        self.assertEqual(tools[1]["type"], "web_search_20260318")
        self.assertEqual(tools[0]["input_schema"]["type"], "object")


class TestTheToolLoop(unittest.TestCase):
    def test_a_tool_call_runs_and_its_result_goes_back(self):
        client = _client([
            _response([{"type": "thinking", "thinking": "", "signature": "s"},
                       {"type": "tool_use", "id": "toolu_1",
                        "name": "get_weather", "input": {}}], stop="tool_use"),
            _response([{"type": "text", "text": "It is 61 degrees."}]),
        ])
        toolbox = FakeToolbox()
        conversation = Conversation(8, 600)
        conversation.user("weather?")
        reply = client.respond(conversation, "", toolbox)

        self.assertEqual(reply.text, "It is 61 degrees.")
        self.assertEqual(reply.tool_calls, ["get_weather"])
        self.assertEqual(toolbox.calls, [("get_weather", {})])
        second = client._client.messages.requests[1]["messages"]
        # The assistant turn goes back exactly as it came, thinking included,
        # and the result answers the call by its id.
        self.assertEqual(second[-2]["role"], "assistant")
        self.assertEqual(second[-2]["content"][0]["type"], "thinking")
        self.assertEqual(second[-1]["content"][0]["tool_use_id"], "toolu_1")

    def test_a_stored_tool_turn_replays_in_claude_shape(self):
        conversation = Conversation(8, 600)
        conversation.user("weather?")
        conversation.assistant_tool_calls([{
            "type": "function_call", "call_id": "toolu_1",
            "name": "get_weather", "arguments": "{}"}])
        conversation.tool_result("toolu_1", '{"ok": true}')
        conversation.assistant("61 degrees.")
        conversation.user("and tomorrow?")
        messages = mod._anthropic_messages(conversation.items())

        roles = [m["role"] for m in messages]
        self.assertEqual(roles, ["user", "assistant", "user", "assistant",
                                 "user"])
        self.assertEqual(messages[1]["content"][0]["type"], "tool_use")
        self.assertEqual(messages[2]["content"][0]["type"], "tool_result")

    def test_running_out_of_tokens_is_an_error_not_a_half_answer(self):
        client = _client([_response([{"type": "text", "text": "The"}],
                                    stop="max_tokens")])
        conversation = Conversation(8, 600)
        conversation.user("hello")
        self.assertFalse(client.respond(conversation, "").ok)


class TestDescribingAnImage(unittest.TestCase):
    def test_the_picture_is_sent_as_an_image_block(self):
        client = _client([_response([{"type": "text", "text": "A cat."}])])
        reply = client.describe_image("data:image/jpeg;base64,AAAA",
                                      "Describe it.", "What is this?")
        self.assertEqual(reply.text, "A cat.")
        content = client._client.messages.requests[0]["messages"][0]["content"]
        image = [c for c in content if c["type"] == "image"][0]
        self.assertEqual(image["source"]["media_type"], "image/jpeg")
        self.assertEqual(image["source"]["data"], "AAAA")

    def test_an_unknown_format_is_refused_locally(self):
        client = _client([])
        self.assertFalse(client.describe_image("data:text/plain;base64,AA",
                                               "x").ok)


if __name__ == "__main__":
    unittest.main()
