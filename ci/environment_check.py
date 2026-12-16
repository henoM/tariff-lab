"""Stop the run unless the review-required environment has a reviewer rule.

Any "review" decision is published through the review-required
environment, so it must hold the run for a named reviewer. This reads the
rule from GitHub and exits with an error if the environment is missing,
has no required reviewers, or cannot be read.

Usage, from the repository root (needs GITHUB_TOKEN and GITHUB_REPOSITORY):
    python -m ci.environment_check
"""
import os
import sys
import urllib.error
from urllib.parse import quote

from ci.release_decision import github_api

REVIEW_ENVIRONMENT = "review-required"


class EnvironmentCheckError(Exception):
    """The reviewer rule is absent or could not be verified."""


def reviewer_name(entry):
    reviewer = entry.get("reviewer") if isinstance(entry, dict) else None
    if not isinstance(reviewer, dict):
        return None
    return reviewer.get("login") or reviewer.get("slug") or reviewer.get("name")


def required_reviewers(get, repository, environment=REVIEW_ENVIRONMENT):
    """Return (reviewer names, prevent_self_review) or raise EnvironmentCheckError."""
    try:
        data = get(f"/repos/{repository}/environments/{quote(environment, safe='')}")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise EnvironmentCheckError(f"the {environment!r} environment does not exist") from None
        raise EnvironmentCheckError(f"could not read the {environment!r} environment "
                                    f"(HTTP {error.code})") from None
    except (OSError, ValueError) as error:
        raise EnvironmentCheckError(f"could not read the {environment!r} environment ({error})") from None

    rules = data.get("protection_rules") if isinstance(data, dict) else None
    if not isinstance(rules, list):
        raise EnvironmentCheckError(f"GitHub returned no protection rules for {environment!r}")
    for rule in rules:
        if isinstance(rule, dict) and rule.get("type") == "required_reviewers":
            names = [name for name in map(reviewer_name, rule.get("reviewers") or []) if name]
            if not names:
                raise EnvironmentCheckError(f"the {environment!r} reviewer rule lists no reviewers")
            return names, bool(rule.get("prevent_self_review"))
    raise EnvironmentCheckError(f"the {environment!r} environment has no required reviewers rule")


def main():
    token, repository = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    try:
        if not token or not repository:
            raise EnvironmentCheckError("GITHUB_TOKEN or GITHUB_REPOSITORY is not set")
        api = github_api(token, os.environ.get("GITHUB_API_URL", "https://api.github.com"))
        names, prevent_self_review = required_reviewers(api, repository)
    except EnvironmentCheckError as error:
        print(f"::error::Reviewer rule not verified: {error}. Stopping the run.")
        return 1

    line = (f"Reviewer rule verified: {REVIEW_ENVIRONMENT!r} requires one of "
            f"{', '.join(names)} (prevent self-review: {'on' if prevent_self_review else 'off'}).")
    print(line)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"{line}\n\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
