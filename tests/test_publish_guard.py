import contextlib
import io
import os
import unittest
import urllib.error
from unittest import mock

from ci import publish_guard
from ci.publish_guard import GuardError, check

CANDIDATE = "a" * 40
NEWER = "b" * 40


def respond(value):
    """A fake GitHub API: returns value, or raises it if it is an exception."""
    def get(path):
        get.paths.append(path)
        if isinstance(value, Exception):
            raise value
        return value
    get.paths = []
    return get


def ref(sha):
    return {"ref": "refs/heads/main", "object": {"type": "commit", "sha": sha}}


class GuardTests(unittest.TestCase):
    def test_latest_candidate_may_publish(self):
        get = respond(ref(CANDIDATE))
        self.assertEqual(check(get, "henoM/tariff-lab", CANDIDATE), CANDIDATE)
        self.assertEqual(get.paths, ["/repos/henoM/tariff-lab/git/ref/heads/main"])
        self.assertEqual(check(respond(ref(CANDIDATE.upper())), "o/r", CANDIDATE), CANDIDATE)

    def test_replaced_candidate_stops(self):
        with self.assertRaisesRegex(GuardError, "no longer the latest"):
            check(respond(ref(NEWER)), "o/r", CANDIDATE)

    def test_unverifiable_main_stops(self):
        cases = {
            "branch missing": urllib.error.HTTPError("u", 404, "Not Found", None, None),
            "no permission": urllib.error.HTTPError("u", 403, "Forbidden", None, None),
            "network down": urllib.error.URLError("unreachable"),
            "bad JSON": ValueError("Expecting value"),
            "no object": {"ref": "refs/heads/main"},
            "short sha": ref("abc123"),
            "sha not text": ref(None),
            "reply not an object": [ref(CANDIDATE)],
        }
        for name, value in cases.items():
            with self.subTest(name):
                with self.assertRaises(GuardError):
                    check(respond(value), "o/r", CANDIDATE)


class MainTests(unittest.TestCase):
    def run_main(self, env, value=None):
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(publish_guard, "github_api", return_value=respond(value)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            return publish_guard.main(), out.getvalue()

    ENV = {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r", "GITHUB_SHA": CANDIDATE}

    def test_still_latest_passes(self):
        self.assertEqual(self.run_main(self.ENV, ref(CANDIDATE))[0], 0)

    def test_replaced_fails_the_step(self):
        code, out = self.run_main(self.ENV, ref(NEWER))
        self.assertEqual(code, 1)
        self.assertIn("::error::Not publishing", out)

    def test_missing_settings_fail_the_step(self):
        self.assertEqual(self.run_main({**self.ENV, "GITHUB_SHA": ""}, ref(CANDIDATE))[0], 1)


if __name__ == "__main__":
    unittest.main()
