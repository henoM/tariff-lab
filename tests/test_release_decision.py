import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ci.release_decision import PUBLISH_JOB, decide_release, evaluate, find_baseline, main

UI_ONLY = [("M", ["frontend/app.js"]), ("M", ["frontend/style.css"])]
UI_AND_SQL = [("M", ["frontend/app.js"]), ("M", ["db/001_plans.sql"])]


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


class DecisionRuleTests(unittest.TestCase):
    def test_ui_only_patch_with_simulated_auto_is_released_by_ai(self):
        self.assertEqual(decide_release(UI_ONLY, "auto")[:2], ("auto", "ai"))

    def test_mixed_ui_and_sql_patch_cannot_be_released_even_with_auto(self):
        decision, decided_by, reason = decide_release(UI_AND_SQL, "auto")
        self.assertEqual((decision, decided_by), ("review", "code"))
        self.assertIn("db/001_plans.sql", reason)

    def test_ui_only_patch_without_ai_answer_needs_a_person(self):
        self.assertEqual(decide_release(UI_ONLY)[:2], ("review", "code"))

    def test_ai_can_ask_for_a_person(self):
        self.assertEqual(decide_release(UI_ONLY, "review")[:2], ("review", "ai"))

    def test_unknown_ai_answer_needs_a_person(self):
        self.assertEqual(decide_release(UI_ONLY, "ship it")[:2], ("review", "code"))

    def test_nothing_changed_needs_a_person(self):
        self.assertEqual(decide_release([], "auto")[:2], ("review", "code"))

    def test_rename_and_deletion_need_a_person_even_with_auto(self):
        renamed = [("R", ["db/001_plans.sql", "frontend/app.js"])]
        deleted = [("M", ["frontend/app.js"]), ("D", ["tests/test_catalog.py"])]
        self.assertEqual(decide_release(renamed, "auto")[:2], ("review", "code"))
        self.assertEqual(decide_release(deleted, "auto")[:2], ("review", "code"))


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class GitHistoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.repo = self.directory.name
        self.git("init", "-q")
        self.base = self.commit({"frontend/app.js": "v1\n", "db/001_plans.sql": "CREATE TABLE plans (id TEXT);\n"})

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

    def test_ui_only_patch_with_auto_is_released(self):
        candidate = self.commit({"frontend/app.js": "v2\n"})
        result = evaluate(self.repo, candidate, self.base, "auto")
        self.assertEqual((result.decision, result.decided_by), ("auto", "ai"))
        self.assertEqual(result.changes, [("M", ["frontend/app.js"])])

    def test_mixed_ui_and_sql_patch_with_auto_needs_a_person(self):
        candidate = self.commit({"frontend/app.js": "v2\n", "db/001_plans.sql": "DROP TABLE plans;\n"})
        result = evaluate(self.repo, candidate, self.base, "auto")
        self.assertEqual((result.decision, result.decided_by), ("review", "code"))

    def test_rejected_migration_stays_until_reverted_or_published(self):
        self.commit({"db/001_plans.sql": "DROP TABLE plans;\n"})   # rejected: never published
        ui_fix = self.commit({"frontend/app.js": "v2\n"})
        later = evaluate(self.repo, ui_fix, self.base, "auto")
        self.assertEqual(later.decision, "review")
        self.assertIn("db/001_plans.sql", later.reason)

        # Once a commit containing the migration is published, it is the new baseline.
        after_publish = self.commit({"frontend/app.js": "v3\n"})
        self.assertEqual(evaluate(self.repo, after_publish, ui_fix, "auto").decision, "auto")

        # Reverting the migration also removes it from the comparison.
        reverted = self.commit({"db/001_plans.sql": "CREATE TABLE plans (id TEXT);\n"})
        result = evaluate(self.repo, reverted, self.base, "auto")
        self.assertEqual((result.decision, result.decided_by), ("auto", "ai"))

    def test_no_baseline_needs_a_person(self):
        candidate = self.commit({"frontend/app.js": "v2\n"})
        result = evaluate(self.repo, candidate, None, "auto")
        self.assertEqual((result.decision, result.decided_by), ("review", "code"))

    def test_untrustworthy_baselines_need_a_person(self):
        candidate = self.commit({"frontend/app.js": "v2\n"})
        self.assertEqual(evaluate(self.repo, candidate, "0" * 40, "auto").decision, "review")
        self.git("checkout", "-q", "-b", "side", self.base)
        side = self.commit({"frontend/style.css": "body {}\n"})
        self.assertEqual(evaluate(self.repo, candidate, side, "auto").decision, "review")

    def test_report_shows_commits_paths_decision_reason_and_who_decided(self):
        candidate = self.commit({"frontend/app.js": "v2\n", "db/001_plans.sql": "DROP TABLE plans;\n"})
        with tempfile.TemporaryDirectory() as out:
            output, summary = Path(out, "output"), Path(out, "summary")
            env = {"GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary)}
            with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
                code = main(["--repo", self.repo, "--candidate", candidate,
                             "--baseline", self.base, "--ai-answer", "auto"])
            self.assertEqual(code, 0)
            outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
            self.assertEqual(outputs["decision"], "review")
            self.assertEqual(outputs["decided_by"], "code")
            self.assertEqual((outputs["baseline"], outputs["candidate"]), (self.base, candidate))
            text = summary.read_text(encoding="utf-8")
            for expected in (self.base, candidate, "frontend/app.js", "db/001_plans.sql",
                             "**review**", "| Decided by | code |", "A person must review"):
                self.assertIn(expected, text)

    def test_without_run_history_a_person_must_review(self):
        candidate = self.commit({"frontend/app.js": "v2\n"})
        with tempfile.TemporaryDirectory() as out:
            output = Path(out, "output")
            env = {"GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(Path(out, "summary")),
                   "GITHUB_TOKEN": "", "GITHUB_REPOSITORY": ""}
            with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()):
                main(["--repo", self.repo, "--candidate", candidate, "--ai-answer", "auto"])
            text = output.read_text(encoding="utf-8")
            self.assertIn("decision=review", text)
            self.assertIn("decided_by=code", text)


if __name__ == "__main__":
    unittest.main()
