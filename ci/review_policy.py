"""Decide whether a pull request may get AI review or needs a person.

AI review is allowed only when every changed path is one of the three
frontend files below. Any other path (api/, db/, tests/, the workflow,
this script) needs a person. Both sides of a rename or copy count, and
deleted files count too.

Usage in CI:
    git diff --name-status -z -M BASE...HEAD | python3 ci/review_policy.py

Prints "ai_review=true" or "ai_review=false" on stdout, ready for
$GITHUB_OUTPUT, and the reasons on stderr.
"""
import os
import sys

AI_REVIEWABLE = frozenset({
    "frontend/index.html",
    "frontend/style.css",
    "frontend/app.js",
})

# Added, copied, deleted, modified, renamed. Any other change type, such as
# a file turned into a symlink (T), needs a person.
KNOWN_STATUSES = frozenset("ACDMR")


def parse_name_status(raw):
    """Parse `git diff --name-status -z` output into (status, [paths]) pairs.

    Renames and copies carry two paths, the old one and the new one.
    """
    fields = raw.split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    changes = []
    i = 0
    while i < len(fields):
        status = fields[i]
        if not status:
            raise ValueError("empty status field")
        letter = status[0]
        count = 2 if letter in "RC" else 1
        paths = fields[i + 1:i + 1 + count]
        if len(paths) != count or not all(paths):
            raise ValueError(f"incomplete entry for status {status!r}")
        changes.append((letter, paths))
        i += 1 + count
    return changes


def decide(raw):
    """Return (ai_review_allowed, {path: reason}) for the paths that need a person."""
    changes = parse_name_status(raw)
    if not changes:
        return False, {"(none)": "no changed files"}
    person = {}
    for letter, paths in changes:
        for path in paths:
            if letter not in KNOWN_STATUSES:
                person.setdefault(path, f"change type {letter}")
            elif path not in AI_REVIEWABLE:
                person.setdefault(path, "outside the AI-reviewable frontend files")
    return not person, person


def main():
    raw = sys.stdin.buffer.read().decode("utf-8", "surrogateescape")
    try:
        allowed, person = decide(raw)
    except ValueError as error:
        print(f"Cannot read the diff: {error}", file=sys.stderr)
        return 2

    if allowed:
        lines = ["AI review allowed: every change is in the frontend files."]
    else:
        lines = ["A person must review. Paths outside the AI-reviewable files:"]
        lines += [f"- {path} ({reason})" for path, reason in person.items()]
    print("\n".join(lines), file=sys.stderr)

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8", errors="backslashreplace") as out:
            out.write("### Review policy\n\n" + "\n".join(lines) + "\n")

    print(f"ai_review={'true' if allowed else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
