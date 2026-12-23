"""The Composer build end to end with nothing faked: PHP from the PATH, the
pinned composer.phar downloaded from getcomposer.org, one small library
downloaded from GitHub.

It needs PHP and the network, so it runs only when CAMP_TEST_COMPOSER=1.
The Tests workflow sets that: a GitHub runner is where the registry does
this build, and this is the test that it can."""

import hashlib
import io
import os
import shutil
import tempfile
import zipfile
from pathlib import Path

import pytest

from camp.build import build_zip
from camp.composerbuild import COMPOSER_VERSION
from conftest import LISTING_YML, git

pytestmark = pytest.mark.skipif(
    os.environ.get("CAMP_TEST_COMPOSER") != "1",
    reason="needs PHP and the network; set CAMP_TEST_COMPOSER=1 to run it")

# A plugin that requires symfony/polyfill-ctype 1.37.0, with the lock file
# Composer wrote for it.
FIXTURE = Path(__file__).parent / "fixtures" / "composer-build"

# What every machine must build from the fixture: a hash over each file's
# path, content and executable bit. Recorded from a build with PHP 8.5 in a
# container; a machine with another PHP has to arrive at the same files.
# (Not the zip's own hash: that also carries the fixture commit's time.)
EXPECTED_FILES_SHA256 = "2e4d565ffd1879b10afc246f15196f032ca889a9b4d5b993828440c49ceaefec"


def files_sha256(data: bytes) -> str:
    digest = hashlib.sha256()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for info in sorted(archive.infolist(), key=lambda i: i.filename):
            executable = bool((info.external_attr >> 16) & 0o100)
            content = hashlib.sha256(archive.read(info)).hexdigest()
            digest.update(f"{info.filename}\0{content}\0{int(executable)}\n".encode())
    return digest.hexdigest()


@pytest.fixture(scope="module")
def phar_cache(tmp_path_factory):
    """An empty cache, so the pinned composer.phar is downloaded and checked
    once for this file's tests."""
    return tmp_path_factory.mktemp("cache")


@pytest.fixture
def composer_tag(plugin_repo, phar_cache, monkeypatch):
    for name in ("composer.json", "composer.lock"):
        shutil.copy(FIXTURE / name, plugin_repo / name)
    (plugin_repo / ".camp" / "listing.yml").write_text(LISTING_YML + "build: composer\n")
    git(plugin_repo, "add", "-A")
    git(plugin_repo, "commit", "-q", "-m", "composer build")
    git(plugin_repo, "tag", "v2.0.0")
    monkeypatch.setenv("XDG_CACHE_HOME", str(phar_cache))
    monkeypatch.delenv("CAMP_COMPOSER", raising=False)
    return plugin_repo


def build(repo):
    return build_zip(str(repo), "v2.0.0", "mod_example", build={"composer": COMPOSER_VERSION})


def test_real_composer_builds_the_same_files_everywhere(composer_tag):
    first = build(composer_tag)
    second = build(composer_tag)

    assert first.sha256 == second.sha256
    with zipfile.ZipFile(io.BytesIO(first.data)) as archive:
        names = set(archive.namelist())
    assert "example/vendor/autoload.php" in names
    assert "example/vendor/symfony/polyfill-ctype/Ctype.php" in names
    assert first.vendor_files == sum(n.startswith("example/vendor/") for n in names)
    assert files_sha256(first.data) == EXPECTED_FILES_SHA256


def test_real_composer_build_ignores_a_checkout_around_it(composer_tag, tmp_path, monkeypatch):
    """Composer records the plugin's own version in vendor/composer/installed.php
    and would take it from git in the folder it runs in. Building under
    somebody's checkout must not put that checkout's branch and commit in."""
    outer = tmp_path / "outer"
    outer.mkdir()
    git(outer, "init", "-q", "-b", "main")
    git(outer, "commit", "-q", "--allow-empty", "-m", "somebody's checkout")
    (outer / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(outer / "tmp"))

    assert files_sha256(build(composer_tag).data) == EXPECTED_FILES_SHA256
