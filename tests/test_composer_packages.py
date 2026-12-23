"""packages.json must be consumable by a real Composer (camp-index#281-283)."""

import json

import pytest
import yaml

from camp.composer import (INSTALLER_PACKAGE, composer_constraint, composer_version,
                           generate, generate_advisories, package_metadata, write)


def _only_version(index_dir, **kwargs):
    doc = generate(index_dir, "https://repo.test", **kwargs)
    (name, versions), = doc["packages"].items()
    return name, versions


def _set_version(entry_path, version):
    entry = yaml.safe_load(entry_path.read_text())
    entry["releases"][0]["version"] = version
    entry_path.write_text(yaml.safe_dump(entry, sort_keys=False))


def test_requires_the_installer_that_exists_on_packagist(index_dir):
    _, versions = _only_version(index_dir)
    require = versions["1.0.0"]["require"]
    assert INSTALLER_PACKAGE == "moodle/composer-installer"
    assert require[INSTALLER_PACKAGE] == "*"
    assert "moodle/moodle-composer-installer" not in require


def test_no_shasum_because_composer_checks_sha1_only(index_dir):
    _, versions = _only_version(index_dir)
    definition = versions["1.0.0"]
    assert "shasum" not in definition["dist"]
    assert len(definition["extra"]["camp"]["zip-sha256"]) == 64
    assert definition["extra"]["camp"]["version"] == "1.0.0"


def test_release_suffix_rewritten_to_patch(index_dir, entry_path):
    _set_version(entry_path, "v5.2-r3")
    _, versions = _only_version(index_dir)
    assert list(versions) == ["v5.2-patch3"]
    definition = versions["v5.2-patch3"]
    assert definition["version"] == "v5.2-patch3"
    # the artifact was archived under the author's version string
    assert definition["dist"]["url"].endswith("/mod_example/mod_example-v5.2-r3.zip")
    assert definition["extra"]["camp"]["version"] == "v5.2-r3"


def test_unparseable_version_is_skipped_and_reported(index_dir, entry_path):
    _set_version(entry_path, "2026-summer-edition")
    skipped = []
    doc = generate(index_dir, "https://repo.test", skipped=skipped)
    assert doc["packages"] == {}
    assert skipped == ["mod_example 2026-summer-edition"]


def test_advisory_range_uses_the_same_rewrite(index_dir):
    advisories = index_dir / "advisories"
    advisories.mkdir()
    (advisories / "CAMP-2026-0001.yml").write_text(yaml.safe_dump({
        "id": "CAMP-2026-0001",
        "component": "mod_example",
        "title": "Withdrawn record",
        "severity": "low",
        "affected-versions": "=v5.2-r1",
        "fixed-in": "v5.2-r2",
        "revoke": True,
        "published": "2026-07-27T00:00:00Z",
        "description": "test",
    }, sort_keys=False))
    doc = generate_advisories(index_dir, "https://repo.test")
    (advisory,) = doc["advisories"]["tester/moodle-mod_example"]
    assert advisory["affectedVersions"] == "=v5.2-patch1"


@pytest.mark.parametrize("constraint, expected", [
    ("<5.0.3", "<5.0.3"),
    ("=v1.5.4", "=v1.5.4"),
    ("=v5.2-r1", "=v5.2-patch1"),
    (">=v5.2-r1 <v5.2-r4", ">=v5.2-patch1 <v5.2-patch4"),
    ("<1.0.0 || >=2.0.0-r2", "<1.0.0 || >=2.0.0-patch2"),
])
def test_composer_constraint_rewrite(constraint, expected):
    assert composer_constraint(constraint) == expected


@pytest.mark.parametrize("version, expected", [
    ("1.0.0", "1.0.0"),
    ("v1.64", "v1.64"),
    ("20.1", "20.1"),
    ("1.0.0-beta2", "1.0.0-beta2"),
    ("2.0.0-RC1", "2.0.0-RC1"),
    ("1.2.3+build.7", "1.2.3"),
    ("v5.2-r1", "v5.2-patch1"),
    ("5.2-r10", "5.2-patch10"),
    ("4.1.2_r2", "4.1.2-patch2"),
    ("2026.09.03", "2026.09.03"),
    ("1.2.3.4.5", None),
    ("2026-summer-edition", None),
    ("v5.2-r", None),
    ("release-1", None),
])
def test_composer_version_grammar(version, expected):
    assert composer_version(version) == expected


def _write_advisory(index_dir, **overrides):
    advisories = index_dir / "advisories"
    advisories.mkdir(exist_ok=True)
    doc = {
        "id": "CAMP-2026-0002", "component": "mod_example",
        "title": "Stored XSS in the example view", "severity": "high",
        "affected-versions": "<1.0.1", "fixed-in": "1.0.1",
        "published": "2026-08-01T00:00:00Z", "description": "test",
    }
    doc.update(overrides)
    (advisories / f"{doc['id']}.yml").write_text(yaml.safe_dump(doc, sort_keys=False))


def test_advisories_reach_composer_audit_through_v2_metadata(index_dir):
    """Composer reads a repository's advisories only under the v2 protocol,
    and a static host cannot answer the POST api-url, so packages.json
    declares metadata-url + available-packages + security-advisories.metadata
    and each package gets a /p2/ file carrying its advisories."""
    _write_advisory(index_dir)
    doc = generate(index_dir, "https://repo.test")
    (name,) = doc["packages"]
    assert doc["metadata-url"] == "/p2/%package%.json"
    assert doc["available-packages"] == [name]
    assert doc["security-advisories"] == {"metadata": True}

    files = package_metadata(doc, generate_advisories(index_dir, "https://repo.test"))
    metadata = files[f"p2/{name}.json"]
    assert isinstance(metadata["packages"][name], list)          # v2 shape
    assert metadata["packages"][name][0]["version"] == "1.0.0"
    # v2 loading keys versions by uid: present, integral, stable
    uid = doc["packages"][name]["1.0.0"]["uid"]
    assert isinstance(uid, int) and uid > 0
    assert generate(index_dir, "https://repo.test")["packages"][name]["1.0.0"]["uid"] == uid
    (advisory,) = metadata["security-advisories"]
    assert advisory["advisoryId"] == "CAMP-2026-0002"
    assert advisory["packageName"] == name
    assert advisory["affectedVersions"] == "<1.0.1"
    assert {"title", "sources", "reportedAt"} <= set(advisory)  # full advisory


def test_every_package_gets_a_metadata_file_even_without_advisories(index_dir, tmp_path):
    out = tmp_path / "dist" / "packages.json"
    assert write(index_dir, "https://repo.test", out) == 1
    doc = json.loads(out.read_text())
    (name,) = doc["packages"]
    per_package = json.loads((out.parent / "p2" / f"{name}.json").read_text())
    assert per_package["security-advisories"] == []
    assert [v["version"] for v in per_package["packages"][name]] == ["1.0.0"]
    # the whole-feed file tool_camp consumes is still written
    assert json.loads((out.parent / "security-advisories.json").read_text()) == \
        {"advisories": {}}


# --- requirements on other camp packages (camp-tools#51) -------------------

def _add_entry(index_dir, component, releases, maintainer="tester", tier=2):
    """A tier-2 entry with hand-written releases: generate() reads records,
    it does not verify them, so hashes can be placeholders here."""
    d = index_dir / "plugins" / component.partition("_")[0]
    d.mkdir(parents=True, exist_ok=True)
    recs = []
    for version, moodle_version, deps in releases:
        recs.append({"version": version, "tag": f"v{version}", "commit": "a" * 40,
                     "moodle-version": moodle_version, "supported-moodle": ["4.5", "5.0"],
                     "zip-sha256": "b" * 64, "listing-sha256": "c" * 64,
                     "published": "2026-09-01T00:00:00Z",
                     **({"dependencies": deps} if deps else {})})
    (d / f"{component}.yml").write_text(yaml.safe_dump({
        "component": component, "source": f"https://example.org/{component}",
        "maintainers": [{"github": maintainer}], "security-contact": "s@example.org",
        "tier": tier, "labels": ["fully-free"], "status": "active", "releases": recs}))


def _families(index_dir, families: dict):
    (index_dir / "discovery").mkdir(exist_ok=True)
    (index_dir / "discovery" / "subplugin-families.yml").write_text(yaml.safe_dump(families))


def _require(doc, name, version):
    return doc["packages"][name][version]["require"]


def test_subplugin_requires_its_listed_third_party_parent(index_dir):
    _families(index_dir, {"exampleelement": {"parent": "mod_example", "name": "Example elements"}})
    _add_entry(index_dir, "exampleelement_fancy", [("2.0.0", 2026020100, None)], maintainer="other")
    doc = generate(index_dir, "https://repo.test")
    req = _require(doc, "other/moodle-exampleelement_fancy", "2.0.0")
    assert req["tester/moodle-mod_example"] == "1.0.0"
    assert set(req) == {INSTALLER_PACKAGE, "php", "tester/moodle-mod_example"}
    # the parent itself gains nothing
    assert set(_require(doc, "tester/moodle-mod_example", "1.0.0")) == {INSTALLER_PACKAGE, "php"}


def test_core_parent_is_not_a_requirement(index_dir):
    _add_entry(index_dir, "quizaccess_fancy", [("1.0.0", 2026020100, None)])
    doc = generate(index_dir, "https://repo.test")
    assert set(_require(doc, "tester/moodle-quizaccess_fancy", "1.0.0")) == {INSTALLER_PACKAGE, "php"}


def test_declared_dependency_becomes_exact_versions_meeting_the_floor(index_dir):
    _add_entry(index_dir, "tool_lib", [("1.0.0", 2026010100, None), ("1.1.0", 2026030100, None),
                                       ("1.2.0", 2026050100, None)])
    _add_entry(index_dir, "local_user", [("3.0.0", 2026060100, {"tool_lib": 2026030100})])
    unlinked = []
    doc = generate(index_dir, "https://repo.test", unlinked=unlinked)
    assert _require(doc, "tester/moodle-local_user", "3.0.0")["tester/moodle-tool_lib"] == "1.1.0 || 1.2.0"
    assert unlinked == []


def test_floor_above_every_served_version_is_skipped_and_reported(index_dir):
    _add_entry(index_dir, "tool_lib", [("1.0.0", 2026010100, None)])
    _add_entry(index_dir, "local_user", [("3.0.0", 2026060100, {"tool_lib": 2026090100})])
    unlinked = []
    doc = generate(index_dir, "https://repo.test", unlinked=unlinked)
    assert "tester/moodle-tool_lib" not in _require(doc, "tester/moodle-local_user", "3.0.0")
    assert unlinked == ["local_user 3.0.0: depends on tool_lib >= 2026090100, above every version camp serves"]


def test_bundled_dependency_is_silent_and_unlisted_is_reported(index_dir):
    _add_entry(index_dir, "local_user", [("3.0.0", 2026060100, {"mod_forum": 2024100700, "local_nowhere": "any"})])
    unlinked = []
    doc = generate(index_dir, "https://repo.test", unlinked=unlinked)
    assert set(_require(doc, "tester/moodle-local_user", "3.0.0")) == {INSTALLER_PACKAGE, "php"}
    assert unlinked == ["local_user 3.0.0: depends on local_nowhere, which camp does not serve as a package"]


def test_requirement_follows_a_package_rename(index_dir):
    _add_entry(index_dir, "tool_lib", [("1.0.0", 2026010100, None)], maintainer="alice")
    _add_entry(index_dir, "local_user", [("3.0.0", 2026060100, {"tool_lib": "any"})])
    doc = generate(index_dir, "https://repo.test")
    assert "alice/moodle-tool_lib" in _require(doc, "tester/moodle-local_user", "3.0.0")
    _add_entry(index_dir, "tool_lib", [("1.0.0", 2026010100, None)], maintainer="bob")
    doc = generate(index_dir, "https://repo.test")
    req = _require(doc, "tester/moodle-local_user", "3.0.0")
    assert "bob/moodle-tool_lib" in req and "alice/moodle-tool_lib" not in req


def test_dependencies_are_visible_in_extra_camp(index_dir):
    _add_entry(index_dir, "local_user", [("3.0.0", 2026060100, {"tool_lib": 2026030100})])
    doc = generate(index_dir, "https://repo.test")
    assert doc["packages"]["tester/moodle-local_user"]["3.0.0"]["extra"]["camp"]["dependencies"] == {"tool_lib": 2026030100}


def test_requirements_switch_off(index_dir, tmp_path):
    _add_entry(index_dir, "tool_lib", [("1.0.0", 2026010100, None)])
    _add_entry(index_dir, "local_user", [("3.0.0", 2026060100, {"tool_lib": "any"})])
    doc = generate(index_dir, "https://repo.test", requirements=False)
    assert set(_require(doc, "tester/moodle-local_user", "3.0.0")) == {INSTALLER_PACKAGE, "php"}
    from camp.cli import main
    out = tmp_path / "out" / "packages.json"
    assert main(["composer", str(index_dir), "https://repo.test", str(out), "--no-requirements"]) == 0
    doc = json.loads(out.read_text())
    assert set(doc["packages"]["tester/moodle-local_user"]["3.0.0"]["require"]) == {INSTALLER_PACKAGE, "php"}


# --- name, summary and page (camp-tools#99) --------------------------------

def _write_listing(tmp_path, component="mod_example", **fields):
    listings = tmp_path / "listings"
    listings.mkdir(exist_ok=True)
    (listings / f"{component}.yml").write_text(yaml.safe_dump(fields))
    return listings


def _set_entry(entry_path, **fields):
    entry = yaml.safe_load(entry_path.read_text())
    entry.update(fields)
    entry_path.write_text(yaml.safe_dump(entry, sort_keys=False))


def test_package_carries_summary_page_and_display_name(index_dir, tmp_path):
    listings = _write_listing(tmp_path, name="Example Activity",
                              summary="An example plugin for tests.")
    _, versions = _only_version(index_dir, listings_dir=listings)
    definition = versions["1.0.0"]
    # Composer's own fields where it has them: composer show prints both
    assert definition["description"] == "An example plugin for tests."
    assert definition["homepage"] == "https://repo.test/plugin/mod_example.html"
    assert definition["extra"]["camp"]["name"] == "Example Activity"


def test_listing_summary_comes_before_the_entrys(index_dir, entry_path, tmp_path):
    """The entry's summary is what discovery took from the source platform;
    the listing's is the maintainer's own at the released tag."""
    _set_entry(entry_path, summary="Example plugin repository")
    listings = _write_listing(tmp_path, name="Example Activity",
                              summary="An example plugin for tests.")
    _, versions = _only_version(index_dir, listings_dir=listings)
    assert versions["1.0.0"]["description"] == "An example plugin for tests."


def test_without_a_listing_the_entry_summary_stands_in_and_there_is_no_name(
        index_dir, entry_path):
    _set_entry(entry_path, summary="Example plugin repository")
    _, versions = _only_version(index_dir)
    definition = versions["1.0.0"]
    assert definition["description"] == "Example plugin repository"
    assert "name" not in definition["extra"]["camp"]
    assert definition["homepage"] == "https://repo.test/plugin/mod_example.html"


def test_no_summary_anywhere_means_no_description_key(index_dir):
    _, versions = _only_version(index_dir)
    assert "description" not in versions["1.0.0"]


def test_summary_and_name_go_out_as_one_line_of_plain_text(index_dir, tmp_path):
    """The text is the author's. It is not escaped here: the feed is data,
    and a client that shows it escapes it."""
    listings = _write_listing(tmp_path, name="Example\n  <b>Activity</b>",
                              summary="Line one\nline two   <script>alert(1)</script>")
    _, versions = _only_version(index_dir, listings_dir=listings)
    definition = versions["1.0.0"]
    assert definition["description"] == "Line one line two <script>alert(1)</script>"
    assert definition["extra"]["camp"]["name"] == "Example <b>Activity</b>"


def test_every_version_of_a_package_carries_the_same_three(index_dir, tmp_path):
    _add_entry(index_dir, "block_two", [("1.0.0", 2026010100, None),
                                        ("1.1.0", 2026020100, None)])
    listings = _write_listing(tmp_path, component="block_two", name="Two",
                              summary="Second plugin.")
    doc = generate(index_dir, "https://repo.test", listings_dir=listings)
    versions = doc["packages"]["tester/moodle-block_two"]
    assert {(d["description"], d["homepage"], d["extra"]["camp"]["name"])
            for d in versions.values()} == {
        ("Second plugin.", "https://repo.test/plugin/block_two.html", "Two")}
    assert len(versions) == 2


def test_write_reads_the_listings_beside_packages_json(index_dir, tmp_path):
    """A publish copies the ingested listings to dist/listings/ before it
    runs `camp composer`, so the feed finds them with no option."""
    out = tmp_path / "dist" / "packages.json"
    listings = out.parent / "listings"
    listings.mkdir(parents=True)
    (listings / "mod_example.yml").write_text(yaml.safe_dump(
        {"name": "Example Activity", "summary": "An example plugin for tests."}))
    write(index_dir, "https://repo.test", out)
    (versions,) = json.loads(out.read_text())["packages"].values()
    assert versions["1.0.0"]["extra"]["camp"]["name"] == "Example Activity"
    # the per-package file is the same definition
    per_package = json.loads(
        (out.parent / "p2" / "tester" / "moodle-mod_example.json").read_text())
    assert per_package["packages"]["tester/moodle-mod_example"][0]["description"] == \
        "An example plugin for tests."


def test_listings_option_wins_over_the_directory_beside_the_output(index_dir, tmp_path):
    from camp import cli
    out = tmp_path / "dist" / "packages.json"
    beside = out.parent / "listings"
    beside.mkdir(parents=True)
    (beside / "mod_example.yml").write_text(yaml.safe_dump({"name": "Beside"}))
    named = _write_listing(tmp_path, name="Named")
    assert cli.main(["composer", str(index_dir), "https://repo.test", str(out),
                     "--listings", str(named)]) == 0
    (versions,) = json.loads(out.read_text())["packages"].values()
    assert versions["1.0.0"]["extra"]["camp"]["name"] == "Named"


def test_a_listing_file_that_is_not_a_mapping_is_no_listing(index_dir, tmp_path):
    listings = tmp_path / "listings"
    listings.mkdir()
    (listings / "mod_example.yml").write_text("- just\n- a list\n")
    _, versions = _only_version(index_dir, listings_dir=listings)
    assert "name" not in versions["1.0.0"]["extra"]["camp"]


# --- every version revoked (camp-tools#103) --------------------------------

def _advisory(index_dir, **fields):
    advisories = index_dir / "advisories"
    advisories.mkdir(exist_ok=True)
    record = {"id": "CAMP-2026-0001", "component": "mod_example",
              "title": "Release withdrawn", "severity": "low",
              "affected-versions": "<=1.0.0", "revoke": True,
              "published": "2026-08-01T00:00:00Z", "description": "test", **fields}
    (advisories / f"{record['id']}.yml").write_text(yaml.safe_dump(record))


def test_fully_revoked_package_keeps_its_name_and_its_advisories(index_dir):
    """Composer reads a package's advisories from its p2 file, and only for
    a name in available-packages. Without both, a site that locked the
    version before the withdrawal is told nothing by `composer audit`."""
    name = "tester/moodle-mod_example"
    _advisory(index_dir, kind="withdrawal")
    doc = generate(index_dir, "https://repo.test")
    assert doc["packages"] == {}                    # nothing to install
    assert doc["available-packages"] == [name]
    advisories_doc = generate_advisories(index_dir, "https://repo.test")
    files = package_metadata(doc, advisories_doc)
    assert files == {f"p2/{name}.json": {
        "packages": {name: []},
        "security-advisories": advisories_doc["advisories"][name]}}
    assert [a["advisoryId"] for a in advisories_doc["advisories"][name]] == ["CAMP-2026-0001"]


def test_write_puts_the_p2_file_of_a_fully_revoked_package_on_disk(index_dir, tmp_path):
    _advisory(index_dir)
    out = tmp_path / "dist" / "packages.json"
    assert write(index_dir, "https://repo.test", out) == 0     # packages written
    p2 = json.loads((out.parent / "p2" / "tester" / "moodle-mod_example.json").read_text())
    assert p2["packages"] == {"tester/moodle-mod_example": []}
    assert [a["advisoryId"] for a in p2["security-advisories"]] == ["CAMP-2026-0001"]


def test_a_package_never_served_is_not_listed_for_its_advisory(index_dir, entry_path):
    """Below Tier 2 nothing was ever in packages.json, so no Composer site
    has the package from here: its advisory stays in the whole feed only."""
    entry = yaml.safe_load(entry_path.read_text())
    entry["tier"] = 1
    entry_path.write_text(yaml.safe_dump(entry, sort_keys=False))
    _advisory(index_dir, revoke=False)
    doc = generate(index_dir, "https://repo.test")
    assert doc["packages"] == {} and doc["available-packages"] == []
    assert package_metadata(doc, generate_advisories(index_dir, "https://repo.test")) == {}
