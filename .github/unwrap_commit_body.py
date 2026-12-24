"""Unwrap a commit message body for a GitHub Release.

Commit bodies are wrapped at about 72 columns. GitHub shows a newline in a
Release as a line break, so a wrapped body reads as a column of short
lines. This joins each paragraph, and each list item with its continuation
lines, into one line. Blank lines, fenced blocks and lines indented by four
or more spaces after a blank line are left as written.

    git log -1 --format=%b <sha> | python3 .github/unwrap_commit_body.py

Used by .github/workflows/release.yml; tests/test_release_notes.py.
"""

import re
import sys

LIST_ITEM = re.compile(r"\s*(?:[-*+]|\d+[.)])\s")


def unwrap(text: str) -> str:
    out: list[str] = []
    current = ""
    fenced = False

    def flush() -> None:
        nonlocal current
        if current:
            out.append(current)
            current = ""

    for line in text.splitlines():
        line = line.rstrip()
        if line.lstrip().startswith("```"):
            flush()
            fenced = not fenced
            out.append(line)
        elif fenced:
            out.append(line)
        elif not line:
            flush()
            out.append("")
        elif not current and line.startswith("    "):
            out.append(line)
        elif LIST_ITEM.match(line):
            flush()
            current = line
        else:
            current = f"{current} {line.lstrip()}" if current else line
    flush()
    return "\n".join(out)


if __name__ == "__main__":
    sys.stdout.write(unwrap(sys.stdin.read()))
