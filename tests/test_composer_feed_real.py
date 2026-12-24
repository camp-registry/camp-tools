"""The published feed read by the real Composer: `camp.composer.write` output
served over HTTP on this machine, and the pinned composer.phar run against
it from the PHP on the PATH.

The feed carries things Composer did not ask for (the `camp` object on each
advisory, camp-tools#97) and things it should show (description and homepage,
camp-tools#99), and it lists a package that has no version left so that its
advisories are still read (camp-tools#103). It tells Composer which releases
an advisory covers by name, because a pre-release is not served under its
release string (camp-tools#104). The other tests check the files we write;
these check what Composer does with them.

It needs PHP, and the network once to download composer.phar, so it runs only
when CAMP_TEST_COMPOSER=1, as tests/test_composer_build_real.py does.
Packagist is not used and no package is downloaded or installed: the tests
only write a lock file, audit it, and show a package."""

import functools
import json
import os
import subprocess
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from camp.advisory import version_matches
from camp.composer import INSTALLER_PACKAGE, write
from camp.composerbuild import _composer_command

pytestmark = pytest.mark.skipif(
    os.environ.get("CAMP_TEST_COMPOSER") != "1",
    reason="needs PHP and the network; set CAMP_TEST_COMPOSER=1 to run it")

PACKAGE = "tester/moodle-mod_example"
SUMMARY = "An example plugin for tests."


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


class Feed:
    """The index, and the feed generated from it at `url`."""

    def __init__(self, index_dir, listings_dir, dist, url):
        self.index_dir = index_dir
        self.listings_dir = listings_dir
        self.dist = dist
        self.url = url

    def publish(self):
        write(self.index_dir, self.url, self.dist / "packages.json",
              listings_dir=self.listings_dir)

    def add_advisory(self, **fields):
        advisories = self.index_dir / "advisories"
        advisories.mkdir(exist_ok=True)
        (advisories / f"{fields['id']}.yml").write_text(yaml.safe_dump({
            "component": "mod_example", "published": "2026-08-01T00:00:00Z",
            "description": "test", **fields}))

    def set_releases(self, *releases):
        """Replace the ledger with these releases, in publication order.
        Each is a release string, or (release string, maturity) for a
        pre-release."""
        path = self.index_dir / "plugins" / "mod" / "mod_example.yml"
        entry = yaml.safe_load(path.read_text())
        first = {key: value for key, value in entry["releases"][0].items()
                 if key != "maturity"}
        entry["releases"] = []
        for number, release in enumerate(releases):
            version, maturity = (release, None) if isinstance(release, str) else release
            entry["releases"].append({
                **first, "version": version, "tag": f"tag-{version}",
                "moodle-version": first["moodle-version"] + number * 100,
                **({"maturity": maturity} if maturity else {})})
        path.write_text(yaml.safe_dump(entry, sort_keys=False))

    def publish_only(self, affected_versions, **fields):
        """Publish the feed with one advisory, this one, and no other."""
        for path in (self.index_dir / "advisories").glob("*.yml") \
                if (self.index_dir / "advisories").is_dir() else []:
            path.unlink()
        self.add_advisory(**{"id": "CAMP-2026-0001", "title": "One advisory",
                             "severity": "high",
                             "affected-versions": affected_versions, **fields})
        self.publish()

    def versions(self):
        document = json.loads((self.dist / "packages.json").read_text())
        return set(document["packages"][PACKAGE])

    def advisories(self):
        """What `composer audit` is given: the per-package file's list."""
        document = json.loads((self.dist / "p2" / f"{PACKAGE}.json").read_text())
        return document["security-advisories"]


@pytest.fixture(scope="module")
def phar_cache(tmp_path_factory):
    """An empty cache, so the pinned composer.phar is downloaded and checked
    once for this file's tests."""
    return tmp_path_factory.mktemp("cache")


@pytest.fixture
def feed(index_dir, entry_path, tmp_path):
    """A published feed with mod_example 1.0.0 and 1.1.0 and no advisory."""
    entry = yaml.safe_load(entry_path.read_text())
    first = entry["releases"][0]
    # The generator does not verify the record, so the hashes can stay.
    entry["releases"].append({**first, "version": "1.1.0", "tag": "v1.1.0",
                              "moodle-version": first["moodle-version"] + 100})
    entry_path.write_text(yaml.safe_dump(entry, sort_keys=False))
    listings = tmp_path / "listings"
    listings.mkdir()
    (listings / "mod_example.yml").write_text(yaml.safe_dump(
        {"name": "Example Activity", "summary": SUMMARY}))
    dist = tmp_path / "dist"
    dist.mkdir()

    # Over HTTP because the feed's metadata-url has no host: Composer
    # resolves "/p2/..." against the host, and a file:// URL has none.
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(dist)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    feed = Feed(index_dir, listings, dist, f"http://127.0.0.1:{server.server_address[1]}")
    feed.publish()
    yield feed
    server.shutdown()
    server.server_close()


@pytest.fixture
def composer(feed, phar_cache, tmp_path, monkeypatch):
    """Runs Composer in a site project that requires mod_example 1.0.0."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(phar_cache))
    monkeypatch.delenv("CAMP_COMPOSER", raising=False)
    command = _composer_command()
    site = tmp_path / "site"
    site.mkdir()
    (site / "composer.json").write_text(json.dumps({
        "name": "tester/site",
        "require": {PACKAGE: "1.0.0"},
        "config": {"secure-http": False},
        "repositories": [
            {"type": "composer", "url": feed.url},
            # Every camp package requires the installer, which lives on
            # Packagist. A stand-in here keeps Packagist out of the test.
            {"type": "package", "package": {
                "name": INSTALLER_PACKAGE, "version": "1.0.0", "type": "metapackage"}},
            {"packagist.org": False},
        ],
    }))
    # A fresh environment, so nobody's own Composer settings take part.
    home = tmp_path / "home"
    home.mkdir()
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home),
           "COMPOSER_HOME": str(home / "composer"), "COMPOSER_NO_INTERACTION": "1"}

    def run(*args):
        # --no-cache: a feed published twice in the same second has the same
        # Last-Modified, and Composer would go on using the first one.
        return subprocess.run([*command, *args, "--no-cache", "--no-ansi"], cwd=site,
                              env=env, capture_output=True, text=True, timeout=300)
    run.manifest = site / "composer.json"
    return run


@pytest.fixture
def locked_site(composer):
    """The same project with 1.0.0 in its lock, from before any advisory:
    Composer refuses to lock a version that already has one."""
    result = composer("update", "--no-install")
    assert result.returncode == 0, result.stderr
    assert audit(composer) == (0, [])
    return composer


def require(composer, version):
    """Make the project require this version of mod_example and write the
    lock file again. Returns Composer's result: it refuses a version that
    has an advisory."""
    manifest = json.loads(composer.manifest.read_text())
    manifest["require"] = {PACKAGE: version}
    composer.manifest.write_text(json.dumps(manifest))
    return composer("update", "--no-install")


def lock(composer, version):
    """The project with this version in its lock file and a clean audit."""
    result = require(composer, version)
    assert result.returncode == 0, result.stdout + result.stderr
    assert audit(composer) == (0, [])


def reported(feed, composer, ranges):
    """{range: whether `composer audit` reports it} for the project as it
    is locked, with one advisory published at a time."""
    answers = {}
    for affected_versions in ranges:
        feed.publish_only(affected_versions)
        result = audit(composer)
        assert result in [(0, []), (1, ["CAMP-2026-0001"])], result
        answers[affected_versions] = bool(result[0])
    return answers


def audit(composer):
    """(exit status, ids of the advisories reported for mod_example)."""
    result = composer("audit", "--locked", "--format=json")
    # A failed run can exit 1 as well, but prints no report.
    assert result.stdout, result.stderr
    reported = json.loads(result.stdout)["advisories"]
    # PHP writes an empty map as [].
    return result.returncode, [a["advisoryId"] for a in (reported or {}).get(PACKAGE, [])]


def test_audit_reports_an_advisory_that_carries_the_camp_object(feed, locked_site):
    feed.add_advisory(id="CAMP-2026-0001", title="Stored XSS in the example view",
                      severity="high", **{"affected-versions": "<1.1.0", "fixed-in": "1.1.0"})
    feed.publish()
    (served,) = feed.advisories()
    assert served["camp"]["kind"] == "security"      # the key Composer does not know

    assert audit(locked_site) == (1, ["CAMP-2026-0001"])


def test_show_displays_the_summary_and_the_plugin_page(feed, composer):
    # No lock file here, so what is shown can only come from the feed.
    result = composer("show", PACKAGE, "--available")
    assert result.returncode == 0, result.stderr
    assert SUMMARY in result.stdout
    assert f"{feed.url}/plugin/mod_example.html" in result.stdout


def test_audit_reports_a_withdrawn_version_that_is_gone_from_the_feed(feed, locked_site):
    """A site that locked the version before the withdrawal still hears of
    it, because the package's other version keeps its p2/ file published."""
    feed.add_advisory(id="CAMP-2026-0002", kind="withdrawal", revoke=True,
                      title="Release withdrawn", severity="low",
                      **{"affected-versions": "=1.0.0", "fixed-in": "1.1.0"})
    feed.publish()
    assert feed.versions() == {"1.1.0"}

    assert audit(locked_site) == (1, ["CAMP-2026-0002"])


def test_audit_reports_a_package_whose_every_version_is_withdrawn(feed, entry_path, locked_site):
    """With nothing left to install the package leaves packages.json. Its
    name stays in available-packages and its p2/ file keeps the advisory,
    which is where Composer looks (camp-tools#103)."""
    # A second package, as in the registry: the repository still serves one.
    other = yaml.safe_load(entry_path.read_text())
    other["component"] = "mod_other"
    (entry_path.parent / "mod_other.yml").write_text(yaml.safe_dump(other, sort_keys=False))
    feed.add_advisory(id="CAMP-2026-0003", kind="withdrawal", revoke=True,
                      title="All releases withdrawn", severity="low",
                      **{"affected-versions": ">=1.0.0"})
    feed.publish()
    document = json.loads((feed.dist / "packages.json").read_text())
    assert PACKAGE not in document["packages"]
    assert PACKAGE in document["available-packages"]

    assert audit(locked_site) == (1, ["CAMP-2026-0003"])
    # Listed by name only: there is still nothing of it to install.
    result = locked_site("update", "--no-install", "--dry-run")
    assert result.returncode != 0
    assert "could not be found in any version" in result.stdout + result.stderr


# --- an advisory that covers a pre-release (camp-tools#104) -----------------
#
# A pre-release is served under the base version with a stability suffix, and
# an advisory's range is written in release strings. The p2/ file names the
# releases the range covers and shuts the other ledger releases out of the
# range, so in each table below `composer audit` has to give the answer of
# the registry's own matcher for the release the project has locked. With
# the range rewritten as text and nothing else, as it was before, Composer
# got the rows marked "was" the other way round.

def test_audit_agrees_with_the_registry_on_a_pre_release_named_in_the_rN_style(feed, composer):
    feed.set_releases(("v5.2-r1", "alpha"), ("v5.2-r2", "beta"), "v5.2-r3")
    feed.publish()
    assert feed.versions() == {"v5.2-alpha1", "v5.2-beta1", "v5.2-patch3"}
    lock(composer, "v5.2-beta1")                 # the v5.2-r2 release

    expected = {
        "=v5.2-r2": True,                        # was: not reported
        ">=v5.2-r2": True,                       # was: not reported
        "<v5.2-r3": True,
        "<v5.2-r2": False,                       # was: reported
        "<=v5.2-r1": False,                      # was: reported
    }
    assert expected == {r: version_matches("v5.2-r2", r) for r in expected}
    assert reported(feed, composer, expected) == expected


def test_audit_agrees_with_the_registry_on_a_pre_release_with_a_plain_release_string(
        feed, composer):
    feed.set_releases(("1.0.0", "beta"), "1.1.0")
    feed.publish()
    assert feed.versions() == {"1.0.0-beta1", "1.1.0"}
    lock(composer, "1.0.0-beta1")                # the 1.0.0 release

    expected = {
        "=1.0.0": True,                          # was: not reported
        ">=1.0.0,<1.1.0": True,
        "<1.1.0": True,
        "<=1.0.0": True,
    }
    assert expected == {r: version_matches("1.0.0", r) for r in expected}
    assert reported(feed, composer, expected) == expected


def test_audit_agrees_with_the_registry_on_a_release_string_that_names_a_pre_release(
        feed, composer):
    """Here the release string has the suffix itself. Where such a release
    sorts against the same version without one is the matcher's answer to
    give (tests/fixtures/advisory-matcher-vectors.json), so this test takes
    its expectations from the matcher: whatever it says, Composer says."""
    feed.set_releases("1.0.0", ("1.1.0-beta1", "beta"), "1.1.0")
    feed.publish()
    assert feed.versions() == {"1.0.0", "1.1.0-beta1", "1.1.0"}
    lock(composer, "1.1.0-beta1")

    ranges = ["<1.1.0", "<=1.1.0", ">1.1.0", ">=1.1.0", "=1.1.0", "=1.1.0-beta1"]
    expected = {r: version_matches("1.1.0-beta1", r) for r in ranges}
    assert True in expected.values() and False in expected.values()
    assert reported(feed, composer, ranges) == expected


@pytest.mark.parametrize("locked", ["1.0.0", "1.0.0-beta1"])
def test_audit_reports_a_withdrawn_pre_release_under_either_name_it_was_served_as(
        feed, composer, locked):
    """A pre-release whose record had no maturity went out as 1.0.0, and
    goes out as 1.0.0-beta1 once the record has it (camp-publisher#6). A
    project can have locked either. The withdrawal names the release
    exactly, the way every withdrawal so far was written."""
    if locked == "1.0.0":
        lock(composer, "1.0.0")                  # while the record had no maturity
    feed.set_releases(("1.0.0", "beta"), "1.1.0")
    feed.publish()
    assert feed.versions() == {"1.0.0-beta1", "1.1.0"}
    if locked == "1.0.0-beta1":
        lock(composer, "1.0.0-beta1")

    feed.publish_only("=1.0.0", kind="withdrawal", revoke=True,
                      title="Release withdrawn", severity="low")
    assert feed.versions() == {"1.1.0"}
    (served,) = feed.advisories()
    assert served["affectedVersions"] == "1.0.0|1.0.0-beta1"

    assert audit(composer) == (1, ["CAMP-2026-0001"])


def test_a_release_the_advisory_does_not_cover_can_still_be_locked(feed, composer):
    """Composer refuses to lock a version that has an advisory. With the
    range as text it refused v5.2-beta1 here, which is the v5.2-r2 release
    and is not below v5.2-r2."""
    feed.set_releases(("v5.2-r1", "alpha"), ("v5.2-r2", "beta"), "v5.2-r3")
    feed.publish_only("<v5.2-r2")

    covered = require(composer, "v5.2-alpha1")
    assert covered.returncode != 0
    assert "CAMP-2026-0001" in covered.stdout + covered.stderr
    lock(composer, "v5.2-beta1")
    lock(composer, "v5.2-patch3")


def test_audit_keeps_quiet_about_a_pre_release_above_a_range_that_covers_no_ledger_release(
        feed, composer):
    """The advisory is about releases from before the plugin joined, so
    there is no name to give and the range stays. As text it is above
    v5.2-beta1, the name the v5.2-r2 release is served under."""
    feed.set_releases(("v5.2-r2", "beta"), "v5.2-r3")
    feed.publish()
    lock(composer, "v5.2-beta1")

    assert reported(feed, composer, ["<v5.2-r2"]) == {"<v5.2-r2": False}
    (served,) = feed.advisories()
    assert served["affectedVersions"] == "<v5.2-patch2,!=v5.2-patch2,!=v5.2-beta1,!=v5.2-patch3"


def test_audit_reports_a_version_the_registry_never_published(feed, composer):
    """A project can have the package under the same name from another
    repository, in a version that is not in the ledger. The advisory's range
    still reaches it: who is told does not depend on where the plugin came
    from."""
    manifest = json.loads(composer.manifest.read_text())
    manifest["repositories"].insert(0, {"type": "package", "package": {
        "name": PACKAGE, "version": "0.9.0", "type": "metapackage"}})
    composer.manifest.write_text(json.dumps(manifest))
    lock(composer, "0.9.0")

    assert reported(feed, composer, ["<1.1.0", ">=1.0.0", "=1.0.0"]) == {
        "<1.1.0": True, ">=1.0.0": False, "=1.0.0": False}
