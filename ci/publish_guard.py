"""Stop publishing if the candidate is no longer the latest commit on main.

Runs immediately before deploy-pages, after any reviewer approval, so an
older commit can never overwrite a newer one. Needs GITHUB_TOKEN
(contents: read), GITHUB_REPOSITORY and GITHUB_SHA.

Usage, from the repository root:
    python3 -m ci.publish_guard
"""
import os
import sys
import urllib.error

from ci.release_decision import github_api

BRANCH = "main"


class GuardError(Exception):
    """The candidate is not, or cannot be shown to be, the latest commit on main."""


def latest_commit(get, repository, branch=BRANCH):
    try:
        data = get(f"/repos/{repository}/git/ref/heads/{branch}")
    except urllib.error.HTTPError as error:
        raise GuardError(f"could not read {branch} (HTTP {error.code})") from None
    except (OSError, ValueError) as error:
        raise GuardError(f"could not read {branch} ({error})") from None
    target = data.get("object") if isinstance(data, dict) else None
    sha = target.get("sha") if isinstance(target, dict) else None
    if not (isinstance(sha, str) and len(sha) == 40):
        raise GuardError(f"GitHub returned no commit for {branch}")
    return sha.lower()


def check(get, repository, candidate, branch=BRANCH):
    """Return the latest commit if it is the candidate, else raise GuardError."""
    latest = latest_commit(get, repository, branch)
    if latest != candidate.lower():
        raise GuardError(f"{candidate} is no longer the latest commit on {branch}; {latest} replaced it")
    return latest


def main():
    token = os.environ.get("GITHUB_TOKEN")
    repository = os.environ.get("GITHUB_REPOSITORY")
    candidate = os.environ.get("GITHUB_SHA")
    try:
        if not (token and repository and candidate):
            raise GuardError("GITHUB_TOKEN, GITHUB_REPOSITORY or GITHUB_SHA is not set")
        check(github_api(token, os.environ.get("GITHUB_API_URL", "https://api.github.com")),
              repository, candidate)
    except GuardError as error:
        print(f"::error::Not publishing: {error}.")
        return 1
    print(f"{candidate} is still the latest commit on {BRANCH}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
