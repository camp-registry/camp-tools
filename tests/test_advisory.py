"""Advisory pipeline: version matching, revocation, downstream effects."""

import yaml

from camp.advisory import (AdvisorySet, feed_facts, kind_of, next_id,
                           validate_advisory, version_matches)
from camp.composer import generate as composer_generate
from camp.site import generate as site_generate


def test_version_matching():
    assert version_matches("1.2.0", ">=1.0,<1.4.2")
    assert version_matches("1.4.1", ">=1.0,<1.4.2")
    assert not version_matches("1.4.2", ">=1.0,<1.4.2")
    assert not version_matches("0.9", ">=1.0,<1.4.2")
    assert version_matches("2.0", "<=2.0")
    assert version_matches("1.63", "=1.63")
    assert version_matches("v1.63", "=1.63")  # tag-style prefix ignored
    assert version_matches("1.10.0", ">1.9")  # numeric, not lexicographic


def _write_advisory(index_dir, component="mod_example", revoke=False,
                    affected="<=1.0.0", advisory_id="CAMP-2026-0001", **extra):
    path = index_dir / "advisories" / f"{advisory_id}.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    advisory = {
        "id": advisory_id,
        "component": component,
        "title": "SQL injection in report page",
        "severity": "high",
        "affected-versions": affected,
        "fixed-in": "1.1.0",
        "revoke": revoke,
        "published": "2026-07-11T00:00:00Z",
        "description": "Update immediately.",
    }
    advisory.update(extra)
    advisory = {key: value for key, value in advisory.items() if value is not None}
    with open(path, "w") as f:
        yaml.safe_dump(advisory, f, sort_keys=False)
    return path


def _add_releases(index_dir, releases, component="mod_example"):
    """Append (version, $plugin->version) releases to the fixture entry.
    Only the feed reads them here, and it does not verify hashes."""
    entry_path = index_dir / "plugins" / "mod" / f"{component}.yml"
    entry = yaml.safe_load(entry_path.read_text())
    for version, moodle_version in releases:
        release = dict(entry["releases"][0])
        release.update({"version": version, "tag": f"v{version}",
                        "moodle-version": moodle_version})
        entry["releases"].append(release)
    entry_path.write_text(yaml.safe_dump(entry, sort_keys=False))


def test_advisory_validates(index_dir):
    path = _write_advisory(index_dir)
    assert validate_advisory(path, index_dir=index_dir) == []


# --- a plugin the registry does not list (camp-tools#100) -------------------

SOURCES = ["https://example.org/block_ghost/releases"]


def test_advisory_for_an_unlisted_plugin_validates(index_dir):
    path = _write_advisory(index_dir, component="block_ghost", unlisted=True,
                           references=SOURCES)
    assert validate_advisory(path, index_dir=index_dir) == []
    assert validate_advisory(path) == []


def test_a_component_missing_from_the_index_must_say_it_is_unlisted(index_dir):
    """A plugin the registry does not list and a mistyped component look
    the same, so the record states which it is, and a typo is shown the
    listed name it is close to."""
    typo = _write_advisory(index_dir, component="mod_exampel")
    assert validate_advisory(typo, index_dir=index_dir) == [
        "component mod_exampel is not in the index (did you mean mod_example?); "
        "if CAMP does not list this plugin, set unlisted: true"]

    far = _write_advisory(index_dir, component="block_ghost",
                          advisory_id="CAMP-2026-0002")
    assert validate_advisory(far, index_dir=index_dir) == [
        "component block_ghost is not in the index; "
        "if CAMP does not list this plugin, set unlisted: true"]
    # without an index to look in, the record alone is all that is checked
    assert validate_advisory(far) == []


def test_unlisted_is_refused_for_a_component_that_is_in_the_index(index_dir):
    path = _write_advisory(index_dir, unlisted=True, references=SOURCES)
    assert validate_advisory(path, index_dir=index_dir) == [
        "component mod_example is in the index: remove unlisted"]


def test_unlisted_advisory_needs_references(index_dir):
    """It has no plugin page that says where the plugin comes from."""
    needs = ("an advisory for a plugin CAMP does not list needs references: "
             "where the plugin is distributed, and what the advisory rests on")
    path = _write_advisory(index_dir, component="block_ghost", unlisted=True)
    assert validate_advisory(path, index_dir=index_dir) == [needs]
    path = _write_advisory(index_dir, component="block_ghost", unlisted=True,
                           references=[])
    assert validate_advisory(path) == [needs]


def test_unlisted_advisory_cannot_revoke(index_dir):
    """Nothing of an unlisted plugin is in an installation channel, so
    there is nothing to withdraw. That rules out a withdrawal as well."""
    cannot = ("an advisory for a plugin CAMP does not list cannot revoke: "
              "there is nothing to withdraw")
    path = _write_advisory(index_dir, component="block_ghost", unlisted=True,
                           references=SOURCES, revoke=True)
    assert validate_advisory(path, index_dir=index_dir) == [cannot]
    path = _write_advisory(index_dir, component="block_ghost", unlisted=True,
                           references=SOURCES, revoke=True, kind="withdrawal")
    assert validate_advisory(path) == [cannot]


def test_unlisted_advisory_is_in_the_feed_under_the_camp_vendor(index_dir):
    from camp.composer import generate_advisories
    _write_advisory(index_dir, component="block_ghost", affected="<=3.7",
                    unlisted=True, references=SOURCES, **{"fixed-in": None})
    feed = generate_advisories(index_dir, "https://repo.test")["advisories"]
    (record,) = feed["camp/moodle-block_ghost"]
    assert record["packageName"] == "camp/moodle-block_ghost"
    assert record["advisoryId"] == "CAMP-2026-0001"
    assert record["affectedVersions"] == "<=3.7"
    assert record["link"] == "https://repo.test/advisories/CAMP-2026-0001.html"
    # no ledger behind it: no version numbers, and it revokes nothing
    assert record["camp"] == {"kind": "security", "affected-versions": "<=3.7",
                              "affected-moodle-versions": [], "revoked": False}
    # it is not a package: nothing to install, no per-package file
    assert "camp/moodle-block_ghost" not in \
        composer_generate(index_dir, "https://repo.test")["packages"]


# --- kind (camp-tools#98) ---------------------------------------------------

def test_kind_defaults_to_security():
    assert kind_of({}) == "security"
    assert kind_of({"kind": "withdrawal"}) == "withdrawal"


def test_withdrawal_validates_and_must_revoke(index_dir):
    path = _write_advisory(index_dir, revoke=True, kind="withdrawal")
    assert validate_advisory(path, index_dir=index_dir) == []

    path = _write_advisory(index_dir, revoke=False, kind="withdrawal")
    assert validate_advisory(path, index_dir=index_dir) == [
        "a withdrawal takes its versions out of installation: set revoke: true"]


def test_security_advisory_may_revoke_or_not(index_dir):
    for revoke in (True, False):
        path = _write_advisory(index_dir, revoke=revoke, kind="security")
        assert validate_advisory(path, index_dir=index_dir) == []


def test_unknown_kind_fails_the_schema(index_dir):
    path = _write_advisory(index_dir, kind="recall")
    (problem,) = validate_advisory(path, index_dir=index_dir)
    assert problem.startswith("kind: 'recall' is not one of")


def test_withdrawal_revokes_like_any_revoking_advisory(index_dir):
    """The kind is wording. What leaves the installation channels is
    decided by revoke alone."""
    _write_advisory(index_dir, revoke=True, kind="withdrawal")
    assert AdvisorySet.load(index_dir).is_revoked("mod_example", "1.0.0")
    assert "tester/moodle-mod_example" not in \
        composer_generate(index_dir, "https://repo.test")["packages"]


# --- the feed's camp object (camp-tools#97) ---------------------------------

def test_feed_facts_carry_the_range_as_written_and_the_ledger_numbers():
    releases = [{"version": "v5.2-r2", "moodle-version": 2026072500},
                {"version": "v5.2-r1 (Build: 2026033101)", "moodle-version": 2026033101}]
    advisory = {"affected-versions": "=v5.2-r1", "fixed-in": "v5.2-r2",
                "revoke": True, "kind": "withdrawal"}
    assert feed_facts(advisory, releases) == {
        "kind": "withdrawal",
        "affected-versions": "=v5.2-r1",
        "affected-moodle-versions": [2026033101],
        "revoked": True,
        "fixed-in": "v5.2-r2",
        "fixed-moodle-version": 2026072500,
    }


def test_feed_facts_list_is_ascending_whatever_the_ledger_order():
    """The ledger is in publication order, and a backfill appends an older
    release after a newer one."""
    releases = [{"version": "5.0.3", "moodle-version": 2025041402},
                {"version": "4.4.0", "moodle-version": 2024080100},
                {"version": "5.3.1", "moodle-version": 2026113101},
                {"version": "4.3.0", "moodle-version": 2023100900},
                {"version": "4.4.1", "moodle-version": 2024080101}]
    facts = feed_facts({"affected-versions": "<4.4.1", "fixed-in": "4.4.1"}, releases)
    assert facts["affected-moodle-versions"] == [2023100900, 2024080100]
    assert facts["fixed-moodle-version"] == 2024080101
    # the other release line has higher numbers and is not in the range
    facts = feed_facts({"affected-versions": ">=5.0.0,<5.3.1"}, releases)
    assert facts["affected-moodle-versions"] == [2025041402]


def test_feed_facts_without_a_fixed_version_or_without_it_in_the_ledger():
    releases = [{"version": "1.0.0", "moodle-version": 2026011500}]
    facts = feed_facts({"affected-versions": "<=1.0.0"}, releases)
    assert "fixed-in" not in facts and "fixed-moodle-version" not in facts
    assert facts["revoked"] is False and facts["kind"] == "security"

    # fixed upstream in a release the registry never published
    facts = feed_facts({"affected-versions": "<=1.0.0", "fixed-in": "1.1.0"}, releases)
    assert facts["fixed-in"] == "1.1.0"
    assert "fixed-moodle-version" not in facts

    # the record and the ledger may differ on the tag-style prefix
    facts = feed_facts({"affected-versions": "<=1.0.0", "fixed-in": "v1.0.0"}, releases)
    assert facts["fixed-moodle-version"] == 2026011500


def test_feed_keeps_composers_keys_and_adds_the_camp_object(index_dir):
    """Composer and tool_camp 0.5.x read the nine keys that were always
    there; none of them changes. `camp` is the one addition."""
    from camp.composer import (generate_advisories, generate_audit_advisories,
                               package_metadata)
    _add_releases(index_dir, [("1.1.0", 2026020100)])
    _write_advisory(index_dir, affected="=v1.0-r1", **{"fixed-in": "1.1.0"})
    # a range in the -rN style, to show both spellings side by side
    entry_path = index_dir / "plugins" / "mod" / "mod_example.yml"
    entry = yaml.safe_load(entry_path.read_text())
    entry["releases"][0]["version"] = "v1.0-r1"
    entry_path.write_text(yaml.safe_dump(entry, sort_keys=False))

    advisories_doc = generate_advisories(index_dir, "https://repo.test")
    (record,) = advisories_doc["advisories"]["tester/moodle-mod_example"]
    assert set(record) == {"advisoryId", "packageName", "title", "severity",
                           "affectedVersions", "link", "cve", "reportedAt",
                           "sources", "camp"}
    assert record["affectedVersions"] == "=v1.0-patch1"     # for Composer
    assert record["camp"] == {
        "kind": "security",
        "affected-versions": "=v1.0-r1",                   # as the record wrote it
        "affected-moodle-versions": [2026011500],
        "revoked": False,
        "fixed-in": "1.1.0",
        "fixed-moodle-version": 2026020100,
    }
    # the per-package file composer audit reads carries the same record,
    # with the covered release by name instead of the range (camp-tools#104)
    files = package_metadata(composer_generate(index_dir, "https://repo.test"),
                             generate_audit_advisories(index_dir, "https://repo.test"))
    assert files["p2/tester/moodle-mod_example.json"]["security-advisories"] == [
        {**record, "affectedVersions": "v1.0-patch1"}]


# --- a number in the suffix of a release name (camp-tools#102) ---------------

def test_a_number_in_the_suffix_is_compared_as_a_number():
    """As text, -r10 sorts below -r9, and a range that ends at -r10 lost
    -r2 to -r9."""
    assert version_matches("v5.3-r10", ">v5.3-r9")
    assert not version_matches("v5.3-r10", "<v5.3-r9")
    covered = [n for n in range(1, 12) if version_matches(f"v5.3-r{n}", "<v5.3-r10")]
    assert covered == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    # the word still decides before the number does
    assert version_matches("1.2.0-rc1", ">1.2.0-beta10")
    assert version_matches("1.2.0-rb1", ">1.2.0-ra10")


def test_feed_numbers_cover_every_release_below_r10():
    releases = [{"version": f"v5.3-r{n}", "moodle-version": 2026010100 + n}
                for n in range(1, 12)]
    facts = feed_facts({"affected-versions": "<v5.3-r10", "fixed-in": "v5.3-r10"}, releases)
    assert facts["affected-moodle-versions"] == [2026010100 + n for n in range(1, 10)]
    assert facts["fixed-moodle-version"] == 2026010110


def test_newest_release_is_r10_not_r9():
    from camp.validate import newest_release
    entry = {"releases": [{"version": "v5.3-r9"}, {"version": "v5.3-r10"},
                          {"version": "v5.3-r2"}]}
    assert newest_release(entry)["version"] == "v5.3-r10"


# --- a suffix that names a pre-release ---------------------------------------

def test_a_pre_release_is_below_the_same_version_without_a_suffix():
    for word in ("alpha", "beta", "rc", "RC", "Beta"):
        assert version_matches(f"1.1.0-{word}1", "<1.1.0"), word
        assert version_matches(f"1.1.0-{word}1", ">1.0.9"), word
        assert not version_matches(f"1.1.0-{word}1", ">=1.1.0"), word
    # any other suffix is a later release of the same numbers, as before
    assert version_matches("1.1.0-r1", ">1.1.0")
    assert version_matches("1.1.0-1", ">1.1.0")
    # and so is a letter: 1.1.0a is not an alpha of 1.1.0
    assert version_matches("1.1.0a", ">1.1.0")
    assert version_matches("1.1.0b2", ">1.1.0")


def test_versions_sort_in_the_order_they_are_released():
    from camp.advisory import _version_key
    in_order = ["1.0.9", "1.1.0-alpha", "1.1.0-alpha1", "1.1.0-alpha2",
                "1.1.0-beta1", "1.1.0-beta1-r2", "1.1.0-beta10", "1.1.0-RC1",
                "1.1.0-rc2", "1.1.0", "1.1.0-r1", "1.1.0-r2", "1.1.0-r10",
                "1.1.1-alpha1", "1.1.1"]
    assert sorted(reversed(in_order), key=_version_key) == in_order


def test_spellings_of_one_pre_release_are_one_version():
    """Composer reads all of these as 1.1.0-RC1, and the feed serves a
    pre-release under that one name."""
    for spelling in ("1.1.0-rc1", "1.1.0-RC1", "1.1.0rc1", "1.1.0-rc.1",
                     "1.1.0_RC-1", "v1.1.0-rc01"):
        assert version_matches(spelling, "=1.1.0-rc1"), spelling
    assert not version_matches("1.1.0-rc", "=1.1.0-rc1")
    assert not version_matches("1.1.0-rc1-r2", "=1.1.0-rc1")


def test_a_range_can_cover_the_pre_releases_and_stop_before_the_release():
    versions = ("1.0.0", "1.1.0-beta1", "1.1.0-rc1", "1.1.0", "1.1.1")
    assert [v for v in versions if version_matches(v, ">=1.1.0-beta1,<1.1.0")] == [
        "1.1.0-beta1", "1.1.0-rc1"]
    # "fixed in 1.1.0" covers the pre-releases of 1.1.0
    assert [v for v in versions if version_matches(v, "<1.1.0")] == [
        "1.0.0", "1.1.0-beta1", "1.1.0-rc1"]
    # and "fixed in the beta" does not
    assert [v for v in versions if version_matches(v, "<1.1.0-beta1")] == ["1.0.0"]


def test_feed_numbers_cover_the_pre_releases_of_the_fixed_version():
    releases = [{"version": "1.0.0", "moodle-version": 2026010100},
                {"version": "1.1.0-beta1", "moodle-version": 2026020100},
                {"version": "1.1.0", "moodle-version": 2026030100}]
    facts = feed_facts({"affected-versions": "<1.1.0", "fixed-in": "1.1.0"}, releases)
    assert facts["affected-moodle-versions"] == [2026010100, 2026020100]
    assert facts["fixed-moodle-version"] == 2026030100


def test_newest_release_is_the_release_not_its_pre_release():
    from camp.validate import newest_release
    entry = {"releases": [{"version": "1.0.0"}, {"version": "1.1.0-beta1"},
                          {"version": "1.1.0"}, {"version": "1.1.0-RC1"}]}
    assert newest_release(entry)["version"] == "1.1.0"


def test_advisory_misplaced_file_fails(index_dir, tmp_path):
    path = _write_advisory(index_dir)
    stray = tmp_path / "CAMP-2026-0001.yml"
    stray.write_text(path.read_text())
    assert "file belongs at advisories/CAMP-2026-0001.yml" in validate_advisory(stray)


def test_advisory_old_percomponent_layout_fails(index_dir):
    # pre-0.2.21 layout: advisories/<component>/<id>.yml is now misplaced
    path = _write_advisory(index_dir)
    old = index_dir / "advisories" / "mod_example" / "CAMP-2026-0001.yml"
    old.parent.mkdir(parents=True)
    old.write_text(path.read_text())
    assert any("belongs at" in p for p in validate_advisory(old))


def test_revocation_removes_version_from_composer(index_dir):
    before = composer_generate(index_dir, "https://repo.test")
    assert "1.0.0" in before["packages"]["tester/moodle-mod_example"]

    _write_advisory(index_dir, revoke=True)
    after = composer_generate(index_dir, "https://repo.test")
    assert "tester/moodle-mod_example" not in after["packages"]


def test_non_revoking_advisory_keeps_version_but_advertises(index_dir):
    from camp.composer import generate_advisories
    _write_advisory(index_dir, revoke=False)

    packages = composer_generate(index_dir, "https://repo.test")
    assert "1.0.0" in packages["packages"]["tester/moodle-mod_example"]

    advisories = generate_advisories(index_dir, "https://repo.test")
    published = advisories["advisories"]["tester/moodle-mod_example"]
    assert published[0]["advisoryId"] == "CAMP-2026-0001"
    assert published[0]["affectedVersions"] == "<=1.0.0"


def test_site_shows_advisory(index_dir, tmp_path):
    _write_advisory(index_dir)
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert "CAMP-2026-0001" in html
    assert "SQL injection in report page" in html
    assert "No published advisories" not in html
    assert 'id="advisories"' in html
    # whole card is a severity-classed link to the permalink
    assert 'class="adv open sev-high"' in html
    assert 'href="/advisories/CAMP-2026-0001.html"' in html


def test_site_advisory_follows_versions(index_dir, tmp_path):
    """The current release affected → full card + install-card line + row
    marker; a later fixed release → reassurance card with permalinks."""
    import yaml as yaml_mod
    _write_advisory(index_dir)  # affects <=1.0.0; 1.0.0 is current
    out = tmp_path / "site-active"
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert 'class="adv open sev-high"' in html          # active card
    assert 'id="adv-line"' in html and "adv-flag" in html
    assert 'class="vrow rel-row vrow-adv"' not in html  # single release: no rows table

    # append a fixed 1.1.0 release (registry data only; site rendering
    # does not re-verify hashes)
    entry_path = index_dir / "plugins" / "mod" / "mod_example.yml"
    entry = yaml_mod.safe_load(entry_path.read_text())
    fixed = dict(entry["releases"][0])
    fixed.update({"version": "1.1.0", "tag": "v1.1.0",
                  "published": "2026-02-01T12:30:00Z"})
    entry["releases"].append(fixed)
    entry_path.write_text(yaml_mod.safe_dump(entry, sort_keys=False))

    out2 = tmp_path / "site-fixed"
    site_generate(index_dir, "https://repo.test", out2)
    html2 = (out2 / "plugin" / "mod_example.html").read_text()
    assert "is not affected by any published advisory" in html2
    assert 'class="adv open sev-high"' not in html2     # no active card
    assert "Past advisories:" in html2
    assert "/advisories/CAMP-2026-0001.html" in html2   # permalink survives
    assert 'class="vrow rel-row vrow-adv"' in html2     # old row marked
    assert '<span class="advtag">· advisory</span>' in html2


def test_site_generates_advisory_permalinks(index_dir, tmp_path):
    _write_advisory(index_dir)
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out)

    page = (out / "advisories" / "CAMP-2026-0001.html").read_text()
    assert "SQL injection in report page" in page
    assert "mod_example" in page
    assert "Update immediately." in page

    listing = (out / "advisories" / "index.html").read_text()
    assert "CAMP-2026-0001" in listing


def test_composer_advisory_link_resolves_to_permalink(index_dir):
    from camp.composer import generate_advisories
    _write_advisory(index_dir)
    advisories = generate_advisories(index_dir, "https://repo.test")
    published = advisories["advisories"]["tester/moodle-mod_example"]
    assert published[0]["link"] == "https://repo.test/advisories/CAMP-2026-0001.html"


def test_next_id_is_sequential(index_dir):
    assert next_id(index_dir, 2026) == "CAMP-2026-0001"
    _write_advisory(index_dir, advisory_id="CAMP-2026-0001")
    _write_advisory(index_dir, advisory_id="CAMP-2026-0007")
    assert next_id(index_dir, 2026) == "CAMP-2026-0008"
    assert next_id(index_dir, 2027) == "CAMP-2027-0001"
