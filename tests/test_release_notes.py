"""The Release workflow joins the wrapped lines of each commit body
(.github/unwrap_commit_body.py), because GitHub shows a newline in a
Release as a line break."""

import importlib.util
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).parent.parent / ".github" / "unwrap_commit_body.py"


def _unwrap(text: str) -> str:
    spec = importlib.util.spec_from_file_location("unwrap_commit_body", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.unwrap(text)


def test_a_wrapped_paragraph_becomes_one_line():
    body = ("The version key compared everything after the dotted numbers as text. As\n"
            "text, -r10 comes before -r9, so a range ending at -r10 covered -r1 and\n"
            "missed -r2 to -r9.\n"
            "\n"
            "The suffix is now read as alternating runs of text and digits.")
    assert _unwrap(body) == (
        "The version key compared everything after the dotted numbers as text. As "
        "text, -r10 comes before -r9, so a range ending at -r10 covered -r1 and "
        "missed -r2 to -r9.\n"
        "\n"
        "The suffix is now read as alternating runs of text and digits.")


def test_each_list_item_is_one_line_with_its_continuation_lines():
    body = ("Three steps:\n"
            "- build: steward public keys under root, online role keys from a keys\n"
            "  dir, threshold and expiry\n"
            "- check: what a signer confirms before signing\n"
            "1. first\n"
            "   and more\n"
            "2. second")
    assert _unwrap(body).split("\n") == [
        "Three steps:",
        "- build: steward public keys under root, online role keys from a keys dir, threshold and expiry",
        "- check: what a signer confirms before signing",
        "1. first and more",
        "2. second",
    ]


def test_a_line_that_starts_with_a_hyphenated_word_is_not_a_list_item():
    assert _unwrap("so that\n-r10 is above\n-r9") == "so that -r10 is above -r9"


def test_fenced_and_indented_blocks_stay_as_written():
    body = ("Run:\n"
            "\n"
            "    camp composer . https://example.org out.json\n"
            "    camp site . https://example.org dist\n"
            "\n"
            "```\n"
            "one\n"
            "two\n"
            "```\n"
            "after the\n"
            "block")
    assert _unwrap(body) == (
        "Run:\n"
        "\n"
        "    camp composer . https://example.org out.json\n"
        "    camp site . https://example.org dist\n"
        "\n"
        "```\n"
        "one\n"
        "two\n"
        "```\n"
        "after the block")


def test_the_words_are_unchanged():
    body = "a  b\n  c\n\n- d\n  e\n"
    assert _unwrap(body).split() == body.split()


def test_runs_as_a_filter_the_way_the_workflow_calls_it():
    result = subprocess.run([sys.executable, str(SCRIPT)], input="one\ntwo\n\nthree\n",
                            capture_output=True, text=True, check=True)
    assert result.stdout == "one two\n\nthree"
