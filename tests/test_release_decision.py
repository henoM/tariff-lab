"""Release decision tests. AI answers are simulated; no model is called."""
import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ci.ai_review import AiReviewError
from ci.release_decision import PUBLISH_JOB, code_rules, evaluate, find_baseline, main

UI_ONLY = [("M", ["frontend/app.js"]), ("M", ["frontend/style.css"])]
UI_AND_SQL = [("M", ["frontend/app.js"]), ("M", ["db/001_plans.sql"])]

APP_JS = """\
const format = value => value.toLocaleString("en-US");
const price = plan => format(plan.price_amd) + " AMD";
const label = () => "View details";
"""
SQL = "CREATE TABLE plans (id TEXT, price_amd INTEGER);\n"


def run(run_id, sha, event="push", branch="main", conclusion="success", updated="2026-12-16T06:00:00Z"):
    return {"id": run_id, "head_sha": sha, "event": event, "head_branch": branch,
            "conclusion": conclusion, "updated_at": updated, "html_url": f"https://example.invalid/{run_id}"}


def job(name, conclusion="success"):
    return {"name": name, "conclusion": conclusion}


class FakeHistory:
    """Stands in for the GitHub API: workflow runs and each run's jobs."""

    def __init__(self, runs, jobs):
        self.runs, self.jobs, self.paths = runs, jobs, []

    def __call__(self, path):
        self.paths.append(path)
        if "/actions/workflows/" in path:
            return {"workflow_runs": self.runs}
        run_id = int(path.split("/actions/runs/")[1].split("/")[0])
        return {"jobs": self.jobs.get(run_id, [])}


class SimulatedModel:
    """Stands in for Claude: a canned reply (or error), with every request recorded."""

    def __init__(self, decision=None, reason="Simulated reason.", raw=None, error=None):
        self.raw = raw if raw is not None else json.dumps({"decision": decision, "reason": reason})
        self.error, self.requests = error, []

    def __call__(self, system, messages):
        self.requests.append(messages[0]["content"])
        if self.error:
            raise self.error
        return self.raw


class BaselineTests(unittest.TestCase):
    def test_last_run_whose_publish_job_ran_is_the_baseline(self):
        history = FakeHistory(
            runs=[
                run(6, "f" * 40, updated="2026-12-16T06:06:00Z"),                    # test-only: no publish job
                run(5, "e" * 40, updated="2026-12-16T06:05:00Z"),                    # publish skipped
                run(4, "d" * 40, event="pull_request", updated="2026-12-16T06:04:00Z"),
                run(3, "c" * 40, branch="feature", updated="2026-12-16T06:03:00Z"),
                run(2, "b" * 40, updated="2026-12-16T06:02:00Z"),                    # published
                run(1, "a" * 40, updated="2026-12-16T06:01:00Z"),                    # published earlier
            ],
            jobs={
                6: [job("Test and build"), job("Release decision")],
                5: [job("Test and build"), job("Release decision"), job(PUBLISH_JOB, "skipped")],
                4: [job(PUBLISH_JOB)],
                3: [job(PUBLISH_JOB)],
                2: [job("Test and build"), job(PUBLISH_JOB)],
                1: [job(PUBLISH_JOB)],
            },
        )
        self.assertEqual(find_baseline(history, "owner/repo"), ("b" * 40, "https://example.invalid/2"))
        self.assertIn("branch=main&event=push&status=success", history.paths[0])

    def test_test_only_history_has_no_baseline(self):
        history = FakeHistory(
            runs=[run(2, "b" * 40), run(1, "a" * 40)],
            jobs={2: [job("Test and build")], 1: [job("Test and build"), job(PUBLISH_JOB, "skipped")]},
        )
        self.assertIsNone(find_baseline(history, "owner/repo"))

    def test_other_jobs_that_deploy_do_not_count(self):
        history = FakeHistory(runs=[run(1, "a" * 40)], jobs={1: [job("Deploy to GitHub Pages")]})
        self.assertIsNone(find_baseline(history, "owner/repo"))

    def test_failed_runs_do_not_count(self):
        history = FakeHistory(runs=[run(1, "a" * 40, conclusion="failure")], jobs={1: [job(PUBLISH_JOB)]})
        self.assertIsNone(find_baseline(history, "owner/repo"))


class CodeRuleTests(unittest.TestCase):
    def test_ui_only_changes_go_to_the_ai(self):
        self.assertIsNone(code_rules(UI_ONLY))

    def test_mixed_ui_and_sql_changes_need_a_person(self):
        self.assertIn("db/001_plans.sql", code_rules(UI_AND_SQL))

    def test_renames_deletions_and_no_changes_need_a_person(self):
        self.assertIsNotNone(code_rules([("R", ["db/001_plans.sql", "frontend/app.js"])]))
        self.assertIsNotNone(code_rules([("M", ["frontend/app.js"]), ("D", ["tests/test_catalog.py"])]))
        self.assertIsNotNone(code_rules([]))


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class GitHistoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.repo = self.directory.name
        self.git("init", "-q")
        self.base = self.commit({"frontend/app.js": APP_JS, "db/001_plans.sql": SQL})

    def tearDown(self):
        self.directory.cleanup()

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
             "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
            cwd=self.repo, check=True, capture_output=True,
        ).stdout.decode().strip()

    def commit(self, files):
        for name, text in files.items():
            path = Path(self.repo, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text.encode())
        self.git("add", "-A")
        self.git("commit", "-q", "--no-verify", "-m", "change")
        return self.git("rev-parse", "HEAD")

    def label_edit(self):
        return self.commit({"frontend/app.js": APP_JS.replace("View details", "See plan details")})

    def fee_cut(self):
        return self.commit({"frontend/app.js": APP_JS.replace(
            "format(plan.price_amd)", "format(Math.round(plan.price_amd * 0.8))")})

    # Checkpoint: a UI-only patch and a mixed UI and SQL patch.

    def test_label_edit_with_simulated_auto_is_auto_decided_by_ai(self):
        model = SimulatedModel("auto", "Only a button label changed.")
        result = evaluate(self.repo, self.label_edit(), self.base, model)
        self.assertEqual((result.decision, result.decided_by), ("auto", "ai"))
        self.assertIn("Only a button label changed.", result.reason)

    def test_fee_cut_in_the_same_file_with_simulated_review_is_review(self):
        model = SimulatedModel("review", "The monthly fee shown drops by 20%.")
        result = evaluate(self.repo, self.fee_cut(), self.base, model)
        self.assertEqual((result.decision, result.decided_by), ("review", "ai"))
        self.assertIn("plan.price_amd * 0.8", model.requests[0])

    def test_mixed_ui_and_sql_patch_never_reaches_the_model_even_if_it_would_say_auto(self):
        model = SimulatedModel("auto", "Looks fine.")
        candidate = self.commit({"frontend/app.js": APP_JS.replace("View details", "Details"),
                                 "db/001_plans.sql": SQL.replace("INTEGER", "REAL")})
        result = evaluate(self.repo, candidate, self.base, model)
        self.assertEqual((result.decision, result.decided_by), ("review", "code"))
        self.assertEqual(model.requests, [])

    def test_the_model_sees_only_the_ui_diff(self):
        model = SimulatedModel("auto", "Label only.")
        evaluate(self.repo, self.label_edit(), self.base, model)
        sent = model.requests[0]
        self.assertIn("diff --git a/frontend/app.js b/frontend/app.js", sent)
        self.assertIn("+const label = () => \"See plan details\";", sent)
        self.assertNotIn("db/001_plans.sql", sent)

    def test_rejected_migration_stays_until_reverted_or_published(self):
        model = SimulatedModel("auto", "Label only.")
        self.commit({"db/001_plans.sql": "DROP TABLE plans;\n"})   # rejected: never published
        ui_fix = self.label_edit()
        later = evaluate(self.repo, ui_fix, self.base, model)
        self.assertEqual((later.decision, later.decided_by), ("review", "code"))
        self.assertIn("db/001_plans.sql", later.reason)
        self.assertEqual(model.requests, [])

        # Once a commit containing the migration is published, it is the new baseline.
        after_publish = self.commit({"frontend/style.css": "body { margin: 0; }\n"})
        self.assertEqual(evaluate(self.repo, after_publish, ui_fix, model).decision, "auto")

        # Reverting the migration also removes it from the comparison.
        reverted = self.commit({"db/001_plans.sql": SQL})
        result = evaluate(self.repo, reverted, self.base, model)
        self.assertEqual((result.decision, result.decided_by), ("auto", "ai"))

    # Missing keys, timeouts and invalid replies produce review.

    def test_without_an_api_key_a_person_must_review(self):
        result = evaluate(self.repo, self.label_edit(), self.base, send=None)
        self.assertEqual((result.decision, result.decided_by), ("review", "code"))
        self.assertIn("ANTHROPIC_API_KEY", result.reason)

    def test_timeouts_and_unusable_replies_need_a_person(self):
        candidate = self.label_edit()
        models = {
            "timeout": SimulatedModel(error=AiReviewError("the request timed out")),
            "unexpected error": SimulatedModel(error=RuntimeError("boom")),
            "not JSON": SimulatedModel(raw="auto"),
            "missing reason key": SimulatedModel(raw='{"decision": "auto"}'),
            "missing decision key": SimulatedModel(raw='{"reason": "Label only."}'),
            "other decision": SimulatedModel("ship", "Label only."),
            "empty reason": SimulatedModel("auto", ""),
        }
        for name, model in models.items():
            with self.subTest(name):
                result = evaluate(self.repo, candidate, self.base, model)
                self.assertEqual((result.decision, result.decided_by), ("review", "code"))

    def test_no_baseline_needs_a_person(self):
        model = SimulatedModel("auto", "Label only.")
        result = evaluate(self.repo, self.label_edit(), None, model)
        self.assertEqual((result.decision, result.decided_by), ("review", "code"))
        self.assertEqual(model.requests, [])

    def test_untrustworthy_baselines_need_a_person(self):
        model = SimulatedModel("auto", "Label only.")
        candidate = self.label_edit()
        self.assertEqual(evaluate(self.repo, candidate, "0" * 40, model).decision, "review")
        self.git("checkout", "-q", "-b", "side", self.base)
        side = self.commit({"frontend/style.css": "body {}\n"})
        self.assertEqual(evaluate(self.repo, candidate, side, model).decision, "review")
        self.assertEqual(model.requests, [])

    def run_main(self, args, env):
        with tempfile.TemporaryDirectory() as out:
            paths = {"GITHUB_OUTPUT": Path(out, "output"), "GITHUB_STEP_SUMMARY": Path(out, "summary")}
            env = {**{key: str(path) for key, path in paths.items()}, **env}
            with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
                code = main(["--repo", self.repo, *args])
            self.assertEqual(code, 0)
            outputs = dict(line.split("=", 1)
                           for line in paths["GITHUB_OUTPUT"].read_text(encoding="utf-8").splitlines())
            return outputs, paths["GITHUB_STEP_SUMMARY"].read_text(encoding="utf-8")

    def test_report_shows_commits_paths_decision_reason_and_who_decided(self):
        candidate = self.commit({"frontend/app.js": APP_JS + "// x\n", "db/001_plans.sql": "DROP TABLE plans;\n"})
        outputs, summary = self.run_main(["--candidate", candidate, "--baseline", self.base],
                                         {"ANTHROPIC_API_KEY": ""})
        self.assertEqual((outputs["decision"], outputs["decided_by"]), ("review", "code"))
        self.assertEqual((outputs["baseline"], outputs["candidate"]), (self.base, candidate))
        for expected in (self.base, candidate, "frontend/app.js", "db/001_plans.sql",
                         "**review**", "| Decided by | code |", "A person must review"):
            self.assertIn(expected, summary)

    def test_without_run_history_a_person_must_review(self):
        outputs, _ = self.run_main(["--candidate", self.label_edit()],
                                   {"GITHUB_TOKEN": "", "GITHUB_REPOSITORY": "", "ANTHROPIC_API_KEY": ""})
        self.assertEqual((outputs["decision"], outputs["decided_by"]), ("review", "code"))

    def test_untrusted_reasons_cannot_add_output_lines(self):
        model = SimulatedModel("auto", "Label only.\ndecision=auto\nbaseline=evil")
        with mock.patch("ci.release_decision.anthropic_sender", return_value=model):
            outputs, _ = self.run_main(["--candidate", self.fee_cut(), "--baseline", self.base],
                                       {"ANTHROPIC_API_KEY": "test-key"})
        self.assertEqual(outputs["baseline"], self.base)
        self.assertIn("decision=auto baseline=evil", outputs["reason"])


if __name__ == "__main__":
    unittest.main()
