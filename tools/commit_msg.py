"""commit-msg hook: the repository's commit-message conventions.

- Conventional Commits subject: "<type>[(scope)][!]: <description>"
- types and the subject limit from [tool.commit-msg] in pyproject.toml
- a single line, no body
- no Co-Authored-By trailer
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"
_rules = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["commit-msg"]
TYPES: list[str] = _rules["types"]
MAX_SUBJECT: int = _rules["max-subject"]
SUBJECT_RE = re.compile(rf"^({'|'.join(map(re.escape, TYPES))})(\([a-z0-9._/-]+\))?!?: .+")
# Git's own messages for merges, reverts and autosquash targets
GIT_GENERATED = ("Merge ", "Revert ", "fixup!", "squash!")
# `git commit -v` appends the diff below this line; git drops it, so it is not part of the message
SCISSORS = "# ------------------------ >8 ------------------------"
CO_AUTHOR_RE = re.compile(r"^\s*Co-Authored-By:", re.IGNORECASE)


def content_lines(message: str) -> list[str]:
    lines = message.split(SCISSORS, 1)[0].splitlines()
    return [line for line in lines if line.strip() and not line.lstrip().startswith("#")]


def problems(message: str) -> list[str]:
    lines = content_lines(message)
    if not lines:
        return ["the message is empty"]
    subject = lines[0]
    if subject.startswith(GIT_GENERATED):
        return []

    found = []
    if not SUBJECT_RE.match(subject):
        found.append(
            "subject must follow Conventional Commits: <type>[(scope)][!]: <description>\n"
            f"    types: {' '.join(TYPES)}\n"
            f'    got:   "{subject}"'
        )
    if len(subject) > MAX_SUBJECT:
        found.append(f"subject is {len(subject)} characters; keep it within {MAX_SUBJECT}")
    if len(lines) > 1:
        found.append(f"the message must be a single line, no body; got {len(lines)} lines")
    if any(CO_AUTHOR_RE.match(line) for line in lines):
        found.append("remove the Co-Authored-By trailer")
    return found


def main(argv: list[str]) -> int:
    message = Path(argv[1]).read_text(encoding="utf-8")
    found = problems(message)
    for problem in found:
        print(f"commit-msg: {problem}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
