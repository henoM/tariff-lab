"""Path rule: may AI review a change, or does it need a person?

AI review is allowed only when every changed path is one of the three
frontend files below. Any other path (api/, db/, tests/, the workflow,
these scripts) needs a person. Both sides of a rename or copy count, and
deleted files count too.

The input is the output of `git diff --name-status -z -M OLD NEW`.
"""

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


def needs_person(changes):
    """Return {path: reason} for every path that needs a person."""
    if not changes:
        return {"(none)": "no changed files"}
    person = {}
    for letter, paths in changes:
        for path in paths:
            if letter not in KNOWN_STATUSES:
                person.setdefault(path, f"change type {letter}")
            elif path not in AI_REVIEWABLE:
                person.setdefault(path, "outside the AI-reviewable frontend files")
    return person


def decide(raw):
    """Return (ai_review_allowed, {path: reason}) for a raw -z diff."""
    person = needs_person(parse_name_status(raw))
    return not person, person
