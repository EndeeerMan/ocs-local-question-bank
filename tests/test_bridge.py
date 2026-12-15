import unittest
from copy import deepcopy

from ocs_proxy.bridge import convert_request, convert_response


IMAGE = "data:image/jpeg;base64,/9j/"
CHAT = {
    "model": "old-model", "temperature": 0, "top_p": 0.9, "max_tokens": 200,
    "messages": [
        {"role": "system", "content": "规则"},
        {"role": "user", "content": "问题"},
        {"role": "assistant", "content": "前一轮"},
        {"role": "user", "content": [
            {"type": "text", "text": "图一"},
            {"type": "image_url", "image_url": {"url": IMAGE, "detail": "high"}},
            {"type": "text", "text": "问题二"},
        ]},
    ],
}


class BridgeTests(unittest.TestCase):
    def test_openai_image_round_trip(self):
        original = deepcopy(CHAT)
        body = convert_request(CHAT, "chat", "responses", "upstream")
        self.assertEqual(body["model"], "upstream")
        self.assertEqual(body["instructions"], "规则")
        self.assertEqual(body["max_output_tokens"], 200)
        self.assertEqual(body["input"][-1]["content"][1],
                         {"type": "input_image", "image_url": IMAGE, "detail": "high"})
        back = convert_request(body, "responses", "chat", "model-b")
        self.assertEqual(back["messages"][0], CHAT["messages"][0])
        self.assertEqual(back["messages"][-1], CHAT["messages"][-1])
        self.assertEqual(back["max_completion_tokens"], 200)
        self.assertEqual(CHAT, original)

    def test_anthropic_defaults_and_images(self):
        body = convert_request({"input": "问题", "instructions": "规则"}, "responses", "anthropic", "a")
        self.assertEqual(body["max_tokens"], 4096)
        self.assertEqual(body["system"], "规则")
        self.assertEqual(body["messages"][0]["content"], [{"type": "text", "text": "问题"}])
        body = convert_request({**CHAT, "stop": "END"}, "chat", "anthropic", "a")
        self.assertEqual(body["stop_sequences"], ["END"])
        self.assertEqual(body["max_tokens"], 200)
        self.assertEqual(body["messages"][-1]["content"][1], {
            "type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "/9j/"},
        })

    def test_genai_both_openai_formats(self):
        body = convert_request(CHAT, "chat", "genai", "g")
        self.assertNotIn("model", body)
        self.assertEqual(body["systemInstruction"], {"parts": [{"text": "规则"}]})
        self.assertEqual(body["generationConfig"], {"temperature": 0, "topP": 0.9, "maxOutputTokens": 200})
        self.assertEqual(body["contents"][1], {"role": "model", "parts": [{"text": "前一轮"}]})
        self.assertEqual(body["contents"][2]["parts"], [
            {"text": "图一"}, {"inlineData": {"mimeType": "image/jpeg", "data": "/9j/"}}, {"text": "问题二"},
        ])
        responses = convert_request(CHAT, "chat", "responses", "r")
        self.assertEqual(convert_request(responses, "responses", "genai", "g"), body)

    def test_unsupported_inputs(self):
        for payload in ({"input": "问题", "previous_response_id": "private"},
                        {"input": [{"role": "user", "content": [{"type": "input_image", "file_id": "private"}]}]},
                        {"input": "问题", "tools": [{"name": "private"}]},
                        {"input": "问题", "max_output_tokens": -1},
                        {"input": [{"role": "user", "content": []}]},
                        {"input": [None]}, {}):
            with self.assertRaises(ValueError) as caught:
                convert_request(payload, "responses", "genai", "g")
            self.assertNotIn("private", str(caught.exception))

    def test_responses_to_chat_excludes_reasoning(self):
        data = {"output": [{"type": "reasoning", "summary": "hidden"},
                           {"type": "message", "content": [{"type": "output_text", "text": "答案"}]}],
                "usage": {"input_tokens": 20, "output_tokens": 5}}
        reply = convert_response(data, "chat", "responses", "r")
        self.assertEqual(reply["choices"][0]["message"]["content"], "答案")
        self.assertEqual(reply["usage"], {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25})
        self.assertNotIn("hidden", str(reply))

    def test_chat_to_responses(self):
        data = {"choices": [{"message": {"content": "片段"}, "finish_reason": "length"}]}
        reply = convert_response(data, "responses", "chat", "c")
        self.assertEqual(reply["output"][0]["content"][0]["text"], "片段")
        self.assertEqual(reply["output_text"], "片段")
        self.assertEqual(reply["incomplete_details"]["reason"], "max_output_tokens")
        self.assertEqual(reply["status"], "incomplete")

    def test_partial_replies_are_not_marked_as_successful_stops(self):
        partial = {"type": "message", "status": "incomplete",
                   "content": [{"type": "output_text", "text": "private-fragment"}]}
        for protocol, body in (
            ("responses", {"output_text": "private-fragment", "status": "incomplete"}),
            ("responses", {"output_text": "private-fragment", "status": "in_progress"}),
            ("responses", {"status": "completed", "output": [partial]}),
            ("anthropic", {"content": [{"type": "text", "text": "private-fragment"}], "stop_reason": "tool_use"}),
            ("genai", {"candidates": [{"content": {"parts": [{"text": "private-fragment"}]},
                                       "finishReason": "OTHER"}]}),
        ):
            with self.subTest(protocol=protocol, body=body):
                with self.assertRaises(ValueError) as error:
                    convert_response(body, "chat", protocol, "test")
                self.assertNotIn("private-fragment", str(error.exception))

    def test_known_incomplete_reasons_survive_conversion(self):
        for reason, expected in (("max_output_tokens", "length"), ("content_filter", "content_filter")):
            data = {"status": "incomplete", "output_text": "片段", "incomplete_details": {"reason": reason}}
            choice, = convert_response(data, "chat", "responses", "test")["choices"]
            self.assertEqual(choice["finish_reason"], expected)
            self.assertEqual(choice["message"]["content"], "片段")

    def test_usage_aliases_and_reported_total_are_not_added_twice(self):
        data = {"choices": [{"message": {"content": "A"}}],
                "usage": {"prompt_tokens": 12, "input_tokens": 12, "completion_tokens": 7,
                          "output_tokens": 7, "total_tokens": 20}}
        self.assertEqual(convert_response(data, "responses", "chat", "m")["usage"],
                         {"input_tokens": 12, "output_tokens": 7, "total_tokens": 20})
        data = {"output_text": "A", "usage": {"input_tokens": 0, "prompt_tokens": 1, "output_tokens": 5}}
        self.assertEqual(convert_response(data, "chat", "responses", "m")["usage"],
                         {"prompt_tokens": 0, "completion_tokens": 5, "total_tokens": 5})

    def test_usage_includes_tool_inputs_and_cache_creation_once(self):
        gemini = {"candidates": [{"content": {"parts": [{"text": "A"}]}}],
                  "usageMetadata": {"promptTokenCount": 90, "toolUsePromptTokenCount": 3,
                                    "candidatesTokenCount": 5, "thoughtsTokenCount": 4, "totalTokenCount": 102}}
        self.assertEqual(convert_response(gemini, "chat", "genai", "m")["usage"],
                         {"prompt_tokens": 93, "completion_tokens": 9, "total_tokens": 102})
        anthropic = {"content": [{"type": "text", "text": "A"}],
                     "usage": {"input_tokens": 7, "cache_read_input_tokens": 10, "output_tokens": 8,
                               "cache_creation": {"ephemeral_1h_input_tokens": 3, "ephemeral_5m_input_tokens": 9}}}
        self.assertEqual(convert_response(anthropic, "responses", "anthropic", "m")["usage"],
                         {"input_tokens": 29, "output_tokens": 8, "total_tokens": 37})

    def test_unknown_usage_is_not_reported_as_zero(self):
        data = {"output_text": "A", "usage": {"input_tokens": -1, "output_tokens": True}}
        self.assertNotIn("usage", convert_response(data, "chat", "responses", "m"))
        data["usage"] = {"total_tokens": 21}
        self.assertEqual(convert_response(data, "chat", "responses", "m")["usage"], {"total_tokens": 21})

    def test_thoughts_and_multiple_blocks(self):
        anthropic = {"content": [{"type": "thinking", "thinking": "hidden"},
                                 {"type": "text", "text": "A"}, {"type": "text", "text": "B"}]}
        genai = {"candidates": [{"content": {"parts": [
            {"thought": True, "text": "hidden"}, {"text": "A"}, {"text": "B"},
        ]}}], "usageMetadata": {"promptTokenCount": 2, "thoughtsTokenCount": 5, "candidatesTokenCount": 2}}
        for data, protocol in ((anthropic, "anthropic"), (genai, "genai")):
            chat = convert_response(data, "chat", protocol, "m")
            self.assertEqual(chat["choices"][0]["message"]["content"], "AB")
            response = convert_response(data, "responses", protocol, "m")
            self.assertEqual(response["output_text"], "AB")
            self.assertNotIn("hidden", str(response))
        self.assertEqual(response["usage"]["total_tokens"], 9)

    def test_unusable_responses(self):
        for data, protocol in (({"content": [{"type": "thinking", "thinking": "private"}]}, "anthropic"),
                               ({"error": {"message": "private"}}, "chat"),
                               ({"candidates": []}, "genai"),
                               ({"choices": [{"message": {}}]}, "chat"),
                               ({"output": [None]}, "responses")):
            with self.assertRaises(ValueError) as caught:
                convert_response(data, "chat", protocol, "m")
            self.assertNotIn("private", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
