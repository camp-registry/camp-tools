"""The published feed read by the real Composer: `camp.composer.write` output
served over HTTP on this machine, and the pinned composer.phar run against
it from the PHP on the PATH.

The feed carries things Composer did not ask for (the `camp` object on each
advisory, camp-tools#97) and things it should show (description and homepage,
camp-tools#99), and it lists a package that has no version left so that its
advisories are still read (camp-tools#103). The other tests check the files
we write; these check what Composer does with them.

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
    return run


@pytest.fixture
def locked_site(composer):
    """The same project with 1.0.0 in its lock, from before any advisory:
    Composer refuses to lock a version that already has one."""
    result = composer("update", "--no-install")
    assert result.returncode == 0, result.stderr
    assert audit(composer) == (0, [])
    return composer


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
