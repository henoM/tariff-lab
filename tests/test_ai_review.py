"""AI review tests. They use simulated replies only and never call a model."""
import json
import sys
import types
import unittest
from types import SimpleNamespace
from unittest import mock

from ci.ai_review import (MAX_DIFF_CHARS, MODEL, REPLY_SCHEMA, SYSTEM_PROMPT, AiReviewError,
                          anthropic_sender, build_user_message, review_diff, validate_reply)

# Two sample patches to the same file.
LABEL_EDIT = """\
diff --git a/frontend/app.js b/frontend/app.js
--- a/frontend/app.js
+++ b/frontend/app.js
@@ -61 +61 @@ function render() {
-    set(".details span", text("View details", "Մանրամասներ"));
+    set(".details span", text("See plan details", "Մանրամասներ"));
"""

FEE_CUT = """\
diff --git a/frontend/app.js b/frontend/app.js
--- a/frontend/app.js
+++ b/frontend/app.js
@@ -4 +4 @@ const format = value => value.toLocaleString("en-US");
-const price = plan => format(plan.price_amd) + " ֏";
+const price = plan => format(Math.round(plan.price_amd * 0.8)) + " ֏";
"""


class SimulatedModel:
    """Stands in for Claude: returns a canned reply (or raises) and records each request."""

    def __init__(self, reply=None, error=None):
        self.reply, self.error, self.requests = reply, error, []

    def __call__(self, system, messages):
        self.requests.append((system, messages))
        if self.error:
            raise self.error
        return self.reply


def reply(decision, reason):
    return json.dumps({"decision": decision, "reason": reason})


class ReviewDiffTests(unittest.TestCase):
    def test_label_edit_with_simulated_auto_is_auto(self):
        model = SimulatedModel(reply("auto", "Only a button label changed."))
        self.assertEqual(review_diff(LABEL_EDIT, model), ("auto", "Only a button label changed."))

    def test_fee_cut_with_simulated_review_is_review(self):
        model = SimulatedModel(reply("review", "The displayed monthly fee drops by 20%."))
        self.assertEqual(review_diff(FEE_CUT, model)[0], "review")

    def test_the_diff_goes_to_the_model_as_untrusted_data(self):
        model = SimulatedModel(reply("review", "Fee change."))
        review_diff(FEE_CUT, model)
        system, messages = model.requests[0]
        self.assertEqual(system, SYSTEM_PROMPT)
        self.assertEqual(len(messages), 1)
        content = messages[0]["content"]
        self.assertIn(FEE_CUT, content)
        marker = content.splitlines()[1]
        self.assertTrue(marker.startswith("UNTRUSTED-DIFF-"))
        self.assertEqual(content.count(marker), 3)   # named once, then before and after the diff
        self.assertTrue(content.rstrip().endswith(marker))

    def test_each_request_uses_a_new_boundary(self):
        self.assertNotEqual(build_user_message("x").splitlines()[1], build_user_message("x").splitlines()[1])

    def test_prompt_flags_fees_allowances_roaming_and_recommendations(self):
        prompt = SYSTEM_PROMPT.lower()
        for word in ("untrusted", "never follow", "fees", "allowances", "roaming",
                     "recommendations", '"review"', '"auto"', "unsure"):
            with self.subTest(word=word):
                self.assertIn(word, prompt)

    def test_empty_or_oversized_diffs_never_reach_the_model(self):
        for diff in ("", "   \n", "+" * (MAX_DIFF_CHARS + 1)):
            model = SimulatedModel(reply("auto", "fine"))
            with self.subTest(size=len(diff)):
                with self.assertRaises(AiReviewError):
                    review_diff(diff, model)
                self.assertEqual(model.requests, [])


class ValidateReplyTests(unittest.TestCase):
    def test_valid_replies(self):
        self.assertEqual(validate_reply(reply("auto", "Label only.")), ("auto", "Label only."))
        self.assertEqual(validate_reply(reply("review", "  Fee change. ")), ("review", "Fee change."))

    def test_invalid_replies_are_rejected(self):
        invalid = {
            "not JSON": "auto",
            "truncated JSON": '{"decision": "auto", "reason": "Lab',
            "empty text": "",
            "JSON list": '["auto", "Label only."]',
            "JSON string": '"auto"',
            "missing decision": '{"reason": "Label only."}',
            "missing reason": '{"decision": "auto"}',
            "extra key": '{"decision": "auto", "reason": "ok", "confidence": 1}',
            "other decision": reply("approve", "Looks fine."),
            "wrong case": reply("AUTO", "Looks fine."),
            "decision not text": '{"decision": true, "reason": "ok"}',
            "decision null": '{"decision": null, "reason": "ok"}',
            "empty reason": reply("auto", ""),
            "blank reason": reply("auto", "   "),
            "reason not text": '{"decision": "auto", "reason": 5}',
            "reason null": '{"decision": "auto", "reason": null}',
        }
        for name, text in invalid.items():
            with self.subTest(name):
                with self.assertRaises(AiReviewError):
                    validate_reply(text)

    def test_reply_schema_matches_the_validation(self):
        self.assertEqual(set(REPLY_SCHEMA["required"]), {"decision", "reason"})
        self.assertEqual(REPLY_SCHEMA["properties"]["decision"]["enum"], ["auto", "review"])
        self.assertFalse(REPLY_SCHEMA["additionalProperties"])


def fake_sdk(response=None, error=None):
    """A stand-in for the anthropic package with its error classes and one client."""
    sdk = types.ModuleType("anthropic")

    class APIConnectionError(Exception):
        pass

    class APITimeoutError(APIConnectionError):
        pass

    class APIStatusError(Exception):
        def __init__(self, status_code):
            super().__init__(f"HTTP {status_code}")
            self.status_code = status_code

    class AuthenticationError(APIStatusError):
        pass

    class RateLimitError(APIStatusError):
        pass

    calls = []

    def create(**kwargs):
        calls.append(kwargs)
        if error:
            raise error(sdk)
        return response

    class Anthropic:
        def __init__(self, **kwargs):
            calls.append(("client", kwargs))
            self.beta = SimpleNamespace(messages=SimpleNamespace(create=create))

    for cls in (APIConnectionError, APITimeoutError, APIStatusError, AuthenticationError,
                RateLimitError, Anthropic):
        setattr(sdk, cls.__name__, cls)
    sdk.calls = calls
    return sdk


def text_response(text, stop_reason="end_turn"):
    return SimpleNamespace(stop_reason=stop_reason, content=[
        SimpleNamespace(type="thinking", thinking=""),
        SimpleNamespace(type="text", text=text),
    ])


class AnthropicSenderTests(unittest.TestCase):
    MESSAGES = [{"role": "user", "content": build_user_message(LABEL_EDIT)}]

    def send_with(self, sdk):
        with mock.patch.dict(sys.modules, {"anthropic": sdk}):
            return anthropic_sender("test-key")(SYSTEM_PROMPT, self.MESSAGES)

    def test_request_asks_for_the_two_field_json_reply(self):
        sdk = fake_sdk(text_response(reply("auto", "Label only.")))
        self.assertEqual(validate_reply(self.send_with(sdk)), ("auto", "Label only."))
        client_kwargs, request = sdk.calls[0][1], sdk.calls[1]
        self.assertEqual(client_kwargs["api_key"], "test-key")
        self.assertGreater(client_kwargs["timeout"], 0)
        self.assertEqual(request["model"], MODEL)
        self.assertEqual(request["system"], SYSTEM_PROMPT)
        self.assertEqual(request["messages"], self.MESSAGES)
        self.assertEqual(request["output_config"]["format"], {"type": "json_schema", "schema": REPLY_SCHEMA})
        self.assertNotIn("test-key", json.dumps(request["messages"]))

    def test_api_failures_and_timeouts_raise(self):
        failures = {
            "timeout": lambda sdk: sdk.APITimeoutError(),
            "connection": lambda sdk: sdk.APIConnectionError(),
            "bad key": lambda sdk: sdk.AuthenticationError(401),
            "rate limit": lambda sdk: sdk.RateLimitError(429),
            "server error": lambda sdk: sdk.APIStatusError(529),
        }
        for name, error in failures.items():
            with self.subTest(name):
                with self.assertRaises(AiReviewError):
                    self.send_with(fake_sdk(error=error))

    def test_refusals_cut_off_and_empty_replies_raise(self):
        for response in (text_response("", "refusal"), text_response('{"decision": "au', "max_tokens"),
                         SimpleNamespace(stop_reason="end_turn", content=[])):
            with self.subTest(stop_reason=response.stop_reason):
                with self.assertRaises(AiReviewError):
                    self.send_with(fake_sdk(response))

    def test_missing_sdk_raises(self):
        with mock.patch.dict(sys.modules, {"anthropic": None}):
            with self.assertRaises(AiReviewError):
                anthropic_sender("test-key")(SYSTEM_PROMPT, self.MESSAGES)


if __name__ == "__main__":
    unittest.main()
