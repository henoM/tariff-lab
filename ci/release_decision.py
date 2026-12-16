"""Release decision for a push to main: may this commit be published
without a person?

1. Compare the candidate commit with the last successfully published
   commit: the newest successful push to main in this workflow's run
   history whose publish job actually ran and succeeded. Runs where that
   job was skipped or absent (test-only runs) are ignored. Without a
   trustworthy baseline, a person must review.
2. AI review is allowed only when every change is in the three frontend
   files (ci/review_policy.py). Anything else needs a person, whatever an
   AI would say.
3. Only then is the UI diff sent to Claude (ci/ai_review.py). Without
   ANTHROPIC_API_KEY, or when the reply is unusable, a person must review.
4. The decision, its reason and who made it (code or AI) go to the job
   outputs and the run summary.

Usage, from the repository root:
    python -m ci.release_decision [--candidate SHA] [--baseline SHA]

Without --baseline the run history is read from the GitHub API, which
needs GITHUB_TOKEN and GITHUB_REPOSITORY.
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, field

from ci.ai_review import MODEL, AiReviewError, anthropic_sender, review_diff
from ci.review_policy import AI_REVIEWABLE, needs_person, parse_name_status

PUBLISH_JOB = "Publish catalog"   # the name of the job that publishes the site
WORKFLOW_FILE = "release.yml"
MAX_RUNS = 100               # how many successful main pushes to look back through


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


def ui_diff(repo, baseline, candidate):
    """The unified diff of the AI-reviewable files only: what the model may see."""
    raw = git(repo, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "-M",
              baseline, candidate, "--", *sorted(AI_REVIEWABLE))
    return raw.decode("utf-8", "replace")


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


def code_rules(changes):
    """Return why code requires a person, or None when the AI may decide."""
    if not changes:
        return "Nothing changed since the last published commit, so a person must decide."
    person = needs_person(changes)
    if person:
        listed = "; ".join(f"{path} ({why})" for path, why in person.items())
        return f"A person must review: {listed}."
    return None


def evaluate(repo, candidate, baseline, send=None, no_baseline_reason=None):
    """Compare candidate with the published baseline and decide.

    send(system, messages) asks the model and returns its reply text; None
    means no AI review is available (no key), so a person must review.
    """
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
    decided = lambda decision, by, reason: Decision(decision, by, reason, baseline, candidate, changes)

    blocked = code_rules(changes)
    if blocked:
        return decided("review", "code", blocked)
    if send is None:
        return decided("review", "code", "Only AI-reviewable frontend files changed, but AI review "
                       "is not available (no ANTHROPIC_API_KEY), so a person must review.")
    try:
        decision, reason = review_diff(ui_diff(repo, baseline, candidate), send)
    except AiReviewError as error:
        return decided("review", "code", f"AI review gave no usable answer ({error}), "
                       "so a person must review.")
    except Exception as error:  # never let an AI failure release anything
        return decided("review", "code", f"AI review failed unexpectedly ({type(error).__name__}), "
                       "so a person must review.")
    return decided(decision, "ai", f"AI review ({MODEL}): {reason}")


def describe(letter, paths):
    return f"{letter} {' -> '.join(paths)}"


def one_line(text):
    """Collapse whitespace so untrusted text cannot add lines to job outputs."""
    return " ".join(str(text).split())


def report(result, baseline_url=""):
    """Print the decision, and write job outputs and the run summary when in Actions."""
    changed = [describe(letter, paths) for letter, paths in result.changes]
    print(f"Last published commit: {result.baseline or 'none found'}")
    print(f"Candidate commit:      {result.candidate}")
    print("Changed paths:" + ("".join(f"\n  {line}" for line in changed) or " none"))
    print(f"Decision: {result.decision} (decided by {result.decided_by})")
    print(f"Reason: {result.reason}")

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
        environment = "github-pages" if result.decision == "auto" else "review-required"
        lines += ["", f"This job only decides. Publish catalog runs in the `{environment}` environment."]
        with open(summary, "a", encoding="utf-8", errors="backslashreplace") as out:
            out.write("\n".join(lines) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--candidate", default=os.environ.get("GITHUB_SHA", "HEAD"))
    parser.add_argument("--baseline", help="compare with this commit instead of reading the run history")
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

    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    send = anthropic_sender(api_key) if api_key else None
    result = evaluate(args.repo, candidate, baseline, send, no_baseline_reason)
    report(result, baseline_url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
