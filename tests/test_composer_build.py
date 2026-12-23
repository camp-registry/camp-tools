"""The opt-in Composer build: vendor/ built by the registry from the
release's composer.lock. Composer and the library fetch are faked here, so
the tests run offline; the rules around them are the real code."""

import io
import json
import zipfile

import pytest
import yaml

from camp import composerbuild
from camp.build import BuildError, build_zip, resolve_tag
from camp.composerbuild import COMPOSER_VERSION, declared_build, lock_problems
from camp.verify import verify_entry
from conftest import LISTING_YML, git

REF = "a" * 40
BUILD = {"composer": COMPOSER_VERSION}
LIBRARY = {"src/Lib.php": b"<?php // lib\n", "LICENSE": b"MIT\n"}


def package(name="acme/lib", **changes):
    owner, repo = name.split("/")
    base = {
        "name": name, "version": "1.0.0", "type": "library",
        "source": {"type": "git", "url": f"https://github.com/{owner}/{repo}.git",
                   "reference": REF},
        "dist": {"type": "zip", "reference": REF, "shasum": "",
                 "url": f"https://api.github.com/repos/{owner}/{repo}/zipball/{REF}"},
    }
    return base | changes


MANIFEST = {"name": "acme/moodle-mod_example", "type": "moodle-mod",
            "require": {"php": ">=8.1", "acme/lib": "^1.0", "moodle/lms": ">=5.0"}}


def fake_composer(extra=None):
    """A stand-in for `composer install`: writes what Composer would."""
    def run(root):
        manifest = json.loads((root / "composer.json").read_text())
        assert "moodle/lms" not in manifest["require"]
        files = {"vendor/autoload.php": b"<?php // autoload\n",
                 "vendor/composer/installed.json": b"{}\n",
                 "vendor/composer/autoload_real.php": b"<?php\n",
                 **{f"vendor/acme/lib/{k}": v for k, v in LIBRARY.items()},
                 **(extra or {})}
        for name, content in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(content)
    return run


@pytest.fixture
def composer_repo(plugin_repo, monkeypatch):
    """The fixture plugin, tagged v2.0.0 with a lock file and the opt-in."""
    (plugin_repo / "composer.json").write_text(json.dumps(MANIFEST))
    (plugin_repo / "composer.lock").write_text(
        json.dumps({"packages": [package()], "packages-dev": [package("dev/tool")]}))
    (plugin_repo / ".camp" / "listing.yml").write_text(LISTING_YML + "build: composer\n")
    git(plugin_repo, "add", "-A")
    git(plugin_repo, "commit", "-q", "-m", "composer build")
    git(plugin_repo, "tag", "v2.0.0")
    monkeypatch.setattr(composerbuild, "_run_composer", fake_composer())
    monkeypatch.setattr(composerbuild, "_fetch_archive", lambda url, ref: dict(LIBRARY))
    return plugin_repo


def names(artifact):
    return zipfile.ZipFile(io.BytesIO(artifact.data)).namelist()


def test_opt_in_is_read_from_the_listing_at_the_commit(composer_repo):
    repo = str(composer_repo)
    assert declared_build(repo, resolve_tag(repo, "v1.0.0")) is None
    assert declared_build(repo, resolve_tag(repo, "v2.0.0")) == BUILD


def test_vendor_is_added_and_the_build_is_deterministic(composer_repo):
    plain = build_zip(str(composer_repo), "v2.0.0", "mod_example")
    first = build_zip(str(composer_repo), "v2.0.0", "mod_example", build=BUILD)
    second = build_zip(str(composer_repo), "v2.0.0", "mod_example", build=BUILD)
    assert first.sha256 == second.sha256 != plain.sha256
    assert not any("/vendor/" in n for n in names(plain))
    assert "example/vendor/acme/lib/src/Lib.php" in names(first)
    assert first.vendor_files == 5 and first.file_count == plain.file_count + 5
    # The artifact ships the tagged composer.json, not the one Composer ran with.
    shipped = zipfile.ZipFile(io.BytesIO(first.data)).read("example/composer.json")
    assert "moodle/lms" in json.loads(shipped)["require"]


def test_a_tag_that_commits_vendor_is_refused(composer_repo):
    (composer_repo / "vendor").mkdir()
    (composer_repo / "vendor" / "autoload.php").write_text("<?php\n")
    git(composer_repo, "add", "-A")
    git(composer_repo, "commit", "-q", "-m", "vendor too")
    git(composer_repo, "tag", "v2.1.0")
    with pytest.raises(BuildError, match="one or the other"):
        build_zip(str(composer_repo), "v2.1.0", "mod_example", build=BUILD)


def test_a_library_that_differs_from_its_repository_is_refused(composer_repo, monkeypatch):
    monkeypatch.setattr(composerbuild, "_fetch_archive",
                        lambda url, ref: LIBRARY | {"src/Lib.php": b"<?php // other\n"})
    with pytest.raises(BuildError, match="acme/lib: the installed files are not"):
        build_zip(str(composer_repo), "v2.0.0", "mod_example", build=BUILD)


def test_an_unexpected_file_under_vendor_is_refused(composer_repo, monkeypatch):
    monkeypatch.setattr(composerbuild, "_run_composer",
                        fake_composer({"vendor/evil/x.php": b"<?php\n"}))
    with pytest.raises(BuildError, match="does not expect: vendor/evil/x.php"):
        build_zip(str(composer_repo), "v2.0.0", "mod_example", build=BUILD)


def test_another_composer_version_is_refused(composer_repo):
    with pytest.raises(BuildError, match="builds with Composer"):
        build_zip(str(composer_repo), "v2.0.0", "mod_example", build={"composer": "1.0.0"})


@pytest.mark.parametrize("lock_package, message", [
    (package("moodle/moodle", type="moodle-core"), "never bundled"),
    (package(type="composer-plugin"), "only packages of type library"),
    (package(source={"type": "git", "url": "https://example.org/acme/lib.git",
                     "reference": REF}), "github.com git source"),
    (package(source={"type": "git", "url": "https://github.com/acme/lib.git",
                     "reference": "main"}), "full commit SHA"),
    (package(dist={"type": "zip", "reference": REF,
                   "url": "https://example.org/lib.zip"}), "dist must be"),
    (package("../escape"), "unusable or repeated name"),
])
def test_lock_rules(lock_package, message):
    problems = lock_problems(MANIFEST, {"packages": [lock_package]})
    assert len(problems) == 1 and message in problems[0]


def test_manifest_rules():
    assert lock_problems(MANIFEST, {"packages": [package()]}) == []
    moved = MANIFEST | {"config": {"vendor-dir": "../out", "platform": {"php": "8.3"}}}
    assert lock_problems(moved, {"packages": []}) == [
        "composer.json sets config.vendor-dir, which the registry build does not allow"]
    outside = MANIFEST | {"autoload": {"classmap": ["classes/", "../../etc"]}}
    assert "points outside the plugin" in lock_problems(outside, {"packages": []})[0]


def _entry_with_release(entry_path, composer_repo, build):
    entry = yaml.safe_load(entry_path.read_text())
    record = dict(entry["releases"][0], version="2.0.0", tag="v2.0.0",
                  commit=resolve_tag(str(composer_repo), "v2.0.0"),
                  **({"build": build} if build else {}))
    record["zip-sha256"] = build_zip(str(composer_repo), "v2.0.0", "mod_example",
                                     build=build).sha256
    del record["listing-sha256"]
    entry["releases"].append(record)
    entry_path.write_text(yaml.safe_dump(entry))


def test_verify_rebuilds_with_the_recorded_build(composer_repo, entry_path):
    from camp.validate import validate_entry

    _entry_with_release(entry_path, composer_repo, BUILD)
    assert validate_entry(entry_path) == []
    results = verify_entry(entry_path, source_override=str(composer_repo))
    assert [r.ok for r in results] == [True, True]


def test_verify_fails_a_record_that_disagrees_with_the_listing(composer_repo, entry_path):
    _entry_with_release(entry_path, composer_repo, None)
    results = verify_entry(entry_path, source_override=str(composer_repo))
    assert not results[1].ok
    assert "asks for a Composer build" in results[1].problems[0]


def test_the_pinned_composer_is_checked_before_it_is_run(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(composerbuild, "_download", lambda url: b"not composer")
    with pytest.raises(BuildError, match="does not have the checksum"):
        composerbuild._composer_phar()
    assert not list(tmp_path.rglob("*.phar"))

    phar = b"the pinned phar"
    import hashlib
    monkeypatch.setattr(composerbuild, "COMPOSER_PHAR_SHA256", hashlib.sha256(phar).hexdigest())
    monkeypatch.setattr(composerbuild, "_download", lambda url: phar)
    path = composerbuild._composer_phar()
    assert path.read_bytes() == phar
    # A cached copy that no longer matches is replaced, not run.
    path.write_bytes(b"tampered")
    assert composerbuild._composer_phar().read_bytes() == phar


def test_the_plugin_page_says_which_release_has_registry_built_vendor(
        composer_repo, index_dir, entry_path, tmp_path):
    from camp.site import generate as site_generate

    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out)
    assert "vd-build" not in (out / "plugin" / "mod_example.html").read_text().split("<script")[0]

    _entry_with_release(entry_path, composer_repo, BUILD)
    site_generate(index_dir, "https://repo.test", out)
    page = (out / "plugin" / "mod_example.html").read_text()
    assert f'Composer <span id="vd-composer">{COMPOSER_VERSION}</span>' in page
    listed = json.loads((out / "plugins.json").read_text())["plugins"]
    record = next(p for p in listed if p["component"] == "mod_example")
    assert record["releases"][-1]["build"] == BUILD
