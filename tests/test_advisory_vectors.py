"""The advisory matcher against the vectors it shares with tool_camp
(camp-tools#97).

The registry decides with `version_matches` which releases an advisory
revokes; tool_camp decides with its own PHP matcher which sites are told.
fixtures/advisory-matcher-vectors.json is the one list of cases both are
tested against: tool_camp's tests carry a copy, so a change to how either
side matches has to change this file, and the other side with it.

Each case is {"version", "constraint", "matches"}: the first word of a
release string as a plugin declares it, a range as an advisory writes it,
and whether the range covers the version. The ranges are ones the advisory
schema accepts, and the same with spaces around a clause, which both
matchers read because another repository's feed may write them. The two
matchers differ on a clause neither can read (this one raises, tool_camp's
counts it as covering), so there are none.
"""

import json
from pathlib import Path

import pytest

from camp.advisory import version_matches

VECTORS_PATH = Path(__file__).parent / "fixtures" / "advisory-matcher-vectors.json"
VECTORS = json.loads(VECTORS_PATH.read_text())


def test_vectors_have_the_shared_shape():
    assert isinstance(VECTORS, list) and VECTORS
    for case in VECTORS:
        assert set(case) == {"version", "constraint", "matches"}, case
        assert isinstance(case["version"], str) and case["version"]
        assert isinstance(case["constraint"], str) and case["constraint"]
        assert isinstance(case["matches"], bool)
    pairs = [(case["version"], case["constraint"]) for case in VECTORS]
    assert len(pairs) == len(set(pairs)), "a case is listed twice"


@pytest.mark.parametrize(
    "case", VECTORS, ids=[f'{c["version"]} {c["constraint"]}' for c in VECTORS])
def test_matcher_agrees_with_the_vectors(case):
    assert version_matches(case["version"], case["constraint"]) is case["matches"]


def test_every_vector_range_is_one_the_schema_accepts():
    import re
    schema = json.loads((Path(__file__).parent.parent / "camp" / "schema"
                         / "advisory.schema.json").read_text())
    pattern = re.compile(schema["properties"]["affected-versions"]["pattern"])
    for case in VECTORS:
        # a record writes its range without spaces around the clauses
        unpadded = ",".join(clause.strip() for clause in case["constraint"].split(","))
        assert pattern.match(unpadded), case
