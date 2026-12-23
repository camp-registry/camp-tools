"""`camp advisory` scaffold flags for withdrawals (camp-tools#58)."""

import yaml

from camp import cli
from camp.advisory import validate_advisory


def test_scaffold_withdrawal_sets_revoke_and_fixed_in(tmp_path, capsys):
    rc = cli.main(["advisory", str(tmp_path), "mod_x", "--severity", "low",
                   "--affected", "=1.0.0", "--revoke", "--fixed-in", "1.0.1",
                   "--title", "Defective release, withdrawn"])
    assert rc == 0
    out = capsys.readouterr().out
    path = tmp_path / "advisories" / "CAMP-{}-0001.yml".format(
        __import__("datetime").datetime.now(__import__("datetime").UTC).year)
    assert str(path) in out
    doc = yaml.safe_load(path.read_text())
    assert doc["revoke"] is True
    assert doc["fixed-in"] == "1.0.1"
    # schema key order: affected-versions, fixed-in, revoke, published
    keys = list(doc)
    assert keys.index("affected-versions") < keys.index("fixed-in") < keys.index("revoke") < keys.index("published")
    assert validate_advisory(path) == []


def test_scaffold_default_is_not_a_withdrawal(tmp_path):
    assert cli.main(["advisory", str(tmp_path), "mod_x", "--severity", "low"]) == 0
    doc = yaml.safe_load(next((tmp_path / "advisories").glob("*.yml")).read_text())
    assert doc["revoke"] is False
    assert "fixed-in" not in doc
    assert doc["kind"] == "security"


def test_scaffold_kind_withdrawal_revokes_without_being_told(tmp_path):
    """camp-tools#98: a withdrawal always revokes, so --kind is enough."""
    assert cli.main(["advisory", str(tmp_path), "mod_x", "--severity", "low",
                     "--kind", "withdrawal", "--affected", "=1.0.0",
                     "--fixed-in", "1.0.1"]) == 0
    path = next((tmp_path / "advisories").glob("*.yml"))
    doc = yaml.safe_load(path.read_text())
    assert doc["kind"] == "withdrawal"
    assert doc["revoke"] is True
    keys = list(doc)
    assert keys.index("component") < keys.index("kind") < keys.index("title")
    assert validate_advisory(path) == []


def test_scaffold_unlisted_marks_the_record_and_asks_for_references(tmp_path, capsys):
    """camp-tools#100: an advisory for a plugin the registry does not list
    says so, and names its sources because no plugin page does."""
    index = tmp_path / "index"
    (index / "plugins" / "mod").mkdir(parents=True)
    (index / "plugins" / "mod" / "mod_example.yml").write_text("component: mod_example\n")
    assert cli.main(["advisory", str(index), "block_ghost", "--severity", "high",
                     "--unlisted"]) == 0
    path = next((index / "advisories").glob("*.yml"))
    doc = yaml.safe_load(path.read_text())
    assert doc["unlisted"] is True
    assert doc["references"] == []
    keys = list(doc)
    assert keys.index("component") < keys.index("unlisted") < keys.index("kind")
    capsys.readouterr()

    # the scaffold is not publishable until the sources are filled in
    assert cli.main(["validate-advisory", str(path), "--index-dir", str(index)]) == 1
    assert "needs references" in capsys.readouterr().out

    doc["references"] = ["https://example.org/block_ghost"]
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    assert cli.main(["validate-advisory", str(path), "--index-dir", str(index)]) == 0
    assert f"ok   {path}" in capsys.readouterr().out


def test_validate_advisory_fails_a_mistyped_component_with_a_hint(tmp_path, capsys):
    index = tmp_path / "index"
    (index / "plugins" / "mod").mkdir(parents=True)
    (index / "plugins" / "mod" / "mod_example.yml").write_text("component: mod_example\n")
    assert cli.main(["advisory", str(index), "mod_exampel", "--severity", "low"]) == 0
    path = next((index / "advisories").glob("*.yml"))
    assert "unlisted" not in yaml.safe_load(path.read_text())
    capsys.readouterr()

    assert cli.main(["validate-advisory", str(path), "--index-dir", str(index)]) == 1
    out = capsys.readouterr().out
    assert f"FAIL {path}" in out
    assert "mod_exampel is not in the index (did you mean mod_example?)" in out
