"""Release decision for a push to main: may this commit be published
without a person?

1. Compare the candidate commit with the last successfully published
   commit: the newest successful push to main in this workflow's run
   history whose publish job actually ran and succeeded. Runs where that
   job was skipped or absent (test-only runs) are ignored. Without a
   trustworthy baseline, a person must review.
2. AI review is allowed only when every change is in the three frontend
   files (see ci/review_policy.py). Anything else needs a person.
3. The decision, its reason and who made it (code or AI) go to the job
   outputs and the run summary.

Usage, from the repository root:
    python3 -m ci.release_decision [--candidate SHA] [--baseline SHA]
                                   [--ai-answer auto|review]

Without --baseline the run history is read from the GitHub API, which
needs GITHUB_TOKEN and GITHUB_REPOSITORY. --ai-answer simulates an AI
review's answer; this script never calls a model.
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, field

from ci.review_policy import needs_person, parse_name_status

PUBLISH_JOB = "Publish"      # the job that publishes the site; a later step adds it
WORKFLOW_FILE = "release.yml"
MAX_RUNS = 100               # how many successful main pushes to look back through
AI_ANSWERS = ("auto", "review")


@dataclass
class Decision:
    decision: str            # "auto": may publish without a person; "review": a person must approve
    decided_by: str          # "code" or "ai"
    reason: str
    baseline: str = ""
    candidate: str = ""
    changes: list = field(default_factory=list)


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True).stdout


def resolve(repo, rev):
    """Full commit ID for rev; raises CalledProcessError if it is not a commit here."""
    return git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}").decode().strip()


def is_ancestor(repo, older, newer):
    result = subprocess.run(["git", "merge-base", "--is-ancestor", older, newer],
                            cwd=repo, capture_output=True)
    return result.returncode == 0


def github_api(token, api_url="https://api.github.com"):
    """Return get(path) -> parsed JSON for the GitHub REST API."""
    def get(path):
        request = urllib.request.Request(api_url.rstrip("/") + path, headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "tariff-lab-release-decision",
        })
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    return get


def find_baseline(get, repository, workflow=WORKFLOW_FILE, max_runs=MAX_RUNS):
    """Return (commit, run_url) of the last successful main push whose publish
    job ran and succeeded, or None. get(path) returns GitHub API JSON."""
    runs = get(f"/repos/{repository}/actions/workflows/{workflow}/runs"
               f"?branch=main&event=push&status=success&per_page={max_runs}")["workflow_runs"]
    runs = sorted(runs, key=lambda run: run.get("updated_at") or "", reverse=True)
    for run in runs[:max_runs]:
        if (run.get("event"), run.get("head_branch"), run.get("conclusion")) != ("push", "main", "success"):
            continue
        jobs = get(f"/repos/{repository}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100")["jobs"]
        if any(job.get("name") == PUBLISH_JOB and job.get("conclusion") == "success" for job in jobs):
            return run["head_sha"], run.get("html_url", "")
    return None


def decide_release(changes, ai_answer=None):
    """Combine the path rule with an AI answer. Returns (decision, decided_by, reason)."""
    if not changes:
        return "review", "code", "Nothing changed since the last published commit."
    person = needs_person(changes)
    if person:
        listed = "; ".join(f"{path} ({why})" for path, why in person.items())
        return "review", "code", f"A person must review: {listed}."
    if ai_answer is None:
        return ("review", "code", "Only AI-reviewable frontend files changed, "
                "but there is no AI answer yet, so a person must review.")
    if ai_answer == "auto":
        return "auto", "ai", "AI review approved a change to AI-reviewable frontend files only."
    if ai_answer == "review":
        return "review", "ai", "AI review asked for a person."
    return "review", "code", f"The AI answer {ai_answer!r} is not 'auto' or 'review'."


def evaluate(repo, candidate, baseline, ai_answer=None, no_baseline_reason=None):
    """Compare candidate with the published baseline and decide."""
    if baseline is None:
        reason = no_baseline_reason or "No trustworthy baseline, so a person must review."
        return Decision("review", "code", reason, "", candidate)
    try:
        baseline = resolve(repo, baseline)
    except subprocess.CalledProcessError:
        return Decision("review", "code", f"The baseline {baseline} is not in this repository's "
                        "history, so a person must review.", baseline, candidate)
    if not is_ancestor(repo, baseline, candidate):
        return Decision("review", "code", f"The baseline {baseline} is not an ancestor of the "
                        "candidate (history was rewritten?), so a person must review.",
                        baseline, candidate)
    raw = git(repo, "diff", "--name-status", "-z", "-M", baseline, candidate)
    changes = parse_name_status(raw.decode("utf-8", "surrogateescape"))
    decision, decided_by, reason = decide_release(changes, ai_answer)
    return Decision(decision, decided_by, reason, baseline, candidate, changes)


def describe(letter, paths):
    return f"{letter} {' -> '.join(paths)}"


def report(result, baseline_url=""):
    """Print the decision, and write job outputs and the run summary when in Actions."""
    changed = [describe(letter, paths) for letter, paths in result.changes]
    published = result.baseline or "none found"
    print(f"Last published commit: {published}")
    print(f"Candidate commit:      {result.candidate}")
    print("Changed paths:" + ("".join(f"\n  {line}" for line in changed) or " none"))
    print(f"Decision: {result.decision} (decided by {result.decided_by})")
    print(f"Reason: {result.reason}")

    one_line = lambda text: " ".join(str(text).split())
    outputs = os.environ.get("GITHUB_OUTPUT")
    if outputs:
        with open(outputs, "a", encoding="utf-8", errors="backslashreplace") as out:
            for key in ("decision", "decided_by", "reason", "baseline", "candidate"):
                out.write(f"{key}={one_line(getattr(result, key))}\n")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        cell = lambda text: one_line(text).replace("|", "\\|")
        baseline = f"`{result.baseline}`" if result.baseline else "none found"
        if baseline_url:
            baseline += f" ([publish run]({baseline_url}))"
        lines = [
            "### Release decision",
            "",
            "| | |",
            "|---|---|",
            f"| Last published commit | {baseline} |",
            f"| Candidate commit | `{result.candidate}` |",
            f"| Decision | **{result.decision}** |",
            f"| Decided by | {result.decided_by} |",
            f"| Reason | {cell(result.reason)} |",
            "",
            "Changed paths:",
            "",
        ]
        lines += [f"- `{cell(line)}`" for line in changed] or ["- none"]
        lines += ["", "Nothing was published: this job only reports its decision."]
        with open(summary, "a", encoding="utf-8", errors="backslashreplace") as out:
            out.write("\n".join(lines) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--candidate", default=os.environ.get("GITHUB_SHA", "HEAD"))
    parser.add_argument("--baseline", help="compare with this commit instead of reading the run history")
    parser.add_argument("--ai-answer", choices=AI_ANSWERS, help="simulated AI review answer")
    parser.add_argument("--repo", default=".", help="path of the git checkout")
    args = parser.parse_args(argv)

    try:
        candidate = resolve(args.repo, args.candidate)
    except subprocess.CalledProcessError:
        print(f"The candidate {args.candidate} is not a commit in {args.repo}.", file=sys.stderr)
        return 2

    baseline, baseline_url, no_baseline_reason = args.baseline, "", None
    if baseline is None:
        token, repository = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
        if not token or not repository:
            no_baseline_reason = ("No run history to read (GITHUB_TOKEN or GITHUB_REPOSITORY "
                                  "is not set), so a person must review.")
        else:
            try:
                api = github_api(token, os.environ.get("GITHUB_API_URL", "https://api.github.com"))
                found = find_baseline(api, repository)
            except (OSError, ValueError, KeyError, TypeError) as error:
                found = None
                no_baseline_reason = f"Could not read the run history ({error}), so a person must review."
            if found:
                baseline, baseline_url = found
            elif no_baseline_reason is None:
                no_baseline_reason = (f"No trustworthy baseline: none of the last {MAX_RUNS} successful "
                                      f"pushes to main ran the {PUBLISH_JOB!r} job, so a person must review.")

    result = evaluate(args.repo, candidate, baseline, args.ai_answer, no_baseline_reason)
    report(result, baseline_url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
