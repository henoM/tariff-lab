import contextlib
import io
import os
import unittest
import urllib.error
from unittest import mock

from ci import environment_check
from ci.environment_check import EnvironmentCheckError, required_reviewers


def environment(*rules):
    return {"name": "review-required", "protection_rules": list(rules)}


def reviewers_rule(*logins, prevent_self_review=False):
    return {"type": "required_reviewers", "prevent_self_review": prevent_self_review,
            "reviewers": [{"type": "User", "reviewer": {"login": login}} for login in logins]}


def respond(value):
    """A fake GitHub API: returns value, or raises it if it is an exception."""
    def get(path):
        get.paths.append(path)
        if isinstance(value, Exception):
            raise value
        return value
    get.paths = []
    return get


class RequiredReviewersTests(unittest.TestCase):
    def test_reviewer_rule_is_read_from_the_environment(self):
        get = respond(environment({"type": "branch_policy"}, reviewers_rule("henoM")))
        self.assertEqual(required_reviewers(get, "henoM/tariff-lab"), (["henoM"], False))
        self.assertEqual(get.paths, ["/repos/henoM/tariff-lab/environments/review-required"])

    def test_teams_and_prevent_self_review_are_reported(self):
        rule = {"type": "required_reviewers", "prevent_self_review": True,
                "reviewers": [{"type": "Team", "reviewer": {"slug": "release-team"}}]}
        self.assertEqual(required_reviewers(respond(environment(rule)), "o/r"), (["release-team"], True))

    def test_absent_or_unverifiable_rules_stop_the_run(self):
        cases = {
            "environment missing": urllib.error.HTTPError("u", 404, "Not Found", None, None),
            "no permission": urllib.error.HTTPError("u", 403, "Forbidden", None, None),
            "network down": urllib.error.URLError("unreachable"),
            "bad JSON": ValueError("Expecting value"),
            "no rules": environment(),
            "only other rules": environment({"type": "branch_policy"}, {"type": "wait_timer", "wait_timer": 5}),
            "rule without reviewers": environment(reviewers_rule()),
            "reviewers without names": environment({"type": "required_reviewers", "reviewers": [{"type": "User"}]}),
            "rules missing from reply": {"name": "review-required"},
            "rules not a list": {"protection_rules": "required_reviewers"},
            "reply not an object": ["required_reviewers"],
        }
        for name, value in cases.items():
            with self.subTest(name):
                with self.assertRaises(EnvironmentCheckError):
                    required_reviewers(respond(value), "o/r")


class MainTests(unittest.TestCase):
    def run_main(self, env, value=None):
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(environment_check, "github_api", return_value=respond(value)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            return environment_check.main(), out.getvalue()

    def test_verified_rule_passes(self):
        code, out = self.run_main({"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r", "GITHUB_STEP_SUMMARY": ""},
                                  environment(reviewers_rule("henoM")))
        self.assertEqual(code, 0)
        self.assertIn("henoM", out)

    def test_missing_rule_fails_the_step(self):
        code, out = self.run_main({"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r", "GITHUB_STEP_SUMMARY": ""},
                                  environment())
        self.assertEqual(code, 1)
        self.assertIn("::error::", out)

    def test_missing_token_fails_the_step(self):
        code, _ = self.run_main({"GITHUB_TOKEN": "", "GITHUB_REPOSITORY": "o/r", "GITHUB_STEP_SUMMARY": ""})
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
