import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from ci.review_policy import decide, parse_name_status


def diff(*entries):
    """Build `git diff --name-status -z` output from (status, path, ...) tuples."""
    return "".join("\0".join(entry) + "\0" for entry in entries)


class ReviewPolicyTests(unittest.TestCase):
    def assertPerson(self, raw, *paths):
        allowed, person = decide(raw)
        self.assertFalse(allowed)
        for path in paths:
            self.assertIn(path, person)

    def test_frontend_files_allow_ai_review(self):
        allowed, person = decide(diff(
            ("M", "frontend/index.html"),
            ("M", "frontend/style.css"),
            ("M", "frontend/app.js"),
        ))
        self.assertTrue(allowed)
        self.assertEqual(person, {})

    def test_any_other_path_needs_a_person(self):
        for path in ("api/plans.py", "db/001_plans.sql", "tests/test_catalog.py",
                     ".github/workflows/release.yml", "ci/review_policy.py",
                     "app.py", "README.md", ".gitignore", "frontend/sevan.svg"):
            with self.subTest(path=path):
                self.assertPerson(diff(("M", "frontend/app.js"), ("M", path)), path)

    def test_new_files_outside_the_list_need_a_person(self):
        self.assertPerson(diff(("A", "frontend/extra.js")), "frontend/extra.js")

    def test_lookalike_paths_need_a_person(self):
        for path in ("Frontend/app.js", "frontend/APP.JS", "./frontend/app.js",
                     "frontend/app.js.bak", "frontend/sub/app.js", "frontend/app.js "):
            with self.subTest(path=path):
                self.assertPerson(diff(("M", path)), path)

    def test_both_sides_of_a_rename_count(self):
        self.assertPerson(diff(("R100", "api/plans.py", "frontend/app.js")), "api/plans.py")
        self.assertPerson(diff(("R100", "frontend/app.js", "tests/app.js")), "tests/app.js")
        allowed, _ = decide(diff(("R087", "frontend/style.css", "frontend/app.js")))
        self.assertTrue(allowed)

    def test_both_sides_of_a_copy_count(self):
        self.assertPerson(diff(("C075", "db/001_plans.sql", "frontend/app.js")), "db/001_plans.sql")

    def test_deletions_count(self):
        self.assertPerson(diff(("M", "frontend/app.js"), ("D", "tests/test_catalog.py")),
                          "tests/test_catalog.py")
        self.assertPerson(diff(("D", ".github/workflows/release.yml")),
                          ".github/workflows/release.yml")
        allowed, _ = decide(diff(("D", "frontend/style.css")))
        self.assertTrue(allowed)

    def test_type_change_needs_a_person(self):
        self.assertPerson(diff(("T", "frontend/app.js")), "frontend/app.js")

    def test_no_changes_need_a_person(self):
        allowed, _ = decide("")
        self.assertFalse(allowed)

    def test_unusual_file_names_are_read_whole(self):
        name = "frontend/app.js\tREADME.md\nfrontend/style.css"
        self.assertEqual(parse_name_status(diff(("M", name))), [("M", [name])])
        self.assertPerson(diff(("M", name)), name)

    def test_incomplete_input_is_rejected(self):
        for raw in ("R100\0frontend/app.js\0", "M\0", "\0frontend/app.js\0"):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    decide(raw)


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class GitRenameTests(unittest.TestCase):
    def test_real_git_rename_reports_both_sides(self):
        with tempfile.TemporaryDirectory() as directory:
            def git(*args):
                return subprocess.run(
                    ["git", "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
                     "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
                    cwd=directory, check=True, capture_output=True,
                ).stdout.decode("utf-8")

            git("init", "-q")
            (Path(directory) / "api").mkdir()
            (Path(directory) / "api" / "plans.py").write_bytes(b"PLANS = []\n" * 20)
            git("add", "-A")
            git("commit", "-q", "--no-verify", "-m", "base")
            (Path(directory) / "frontend").mkdir()
            git("mv", "api/plans.py", "frontend/app.js")
            git("commit", "-q", "--no-verify", "-m", "rename")

            raw = git("diff", "--name-status", "-z", "-M", "HEAD~1", "HEAD")
            self.assertEqual(parse_name_status(raw), [("R", ["api/plans.py", "frontend/app.js"])])
            allowed, person = decide(raw)
            self.assertFalse(allowed)
            self.assertIn("api/plans.py", person)


if __name__ == "__main__":
    unittest.main()
