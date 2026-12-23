"""Registry-side Composer build (opt-in): bundle the libraries a release's
composer.lock pins into the canonical ZIP.

A plugin that needs Composer libraries at runtime cannot publish one tag to
both Packagist (which wants no vendor/ in the tag) and camp (which builds
from the tag alone). When `.camp/listing.yml` at the tagged commit says
`build: composer`, the registry runs the locked install itself and adds
vendor/ to the artifact. Nothing is uploaded: every bundled file is either
a library file equal to the library's public repository at the commit the
lock pins, or a file Composer generated from the lock.

The inputs are author-controlled, so the rules are strict:

  - the tag must not also commit vendor/;
  - every locked runtime package is a `library` sourced from a public
    github.com repository at a full commit SHA, with the matching GitHub
    dist URL, so Composer can be sent nowhere else;
  - Moodle itself and its Composer installer are never bundled: they are
    dropped from the manifest's requirements, and a lock that lists them
    is refused;
  - Composer runs from the lock only (no dependency resolution), with
    scripts and plugins disabled, at one pinned Composer version: the
    files it generates differ between Composer versions;
  - only expected paths may appear under vendor/, and each package
    directory is compared file by file with `git archive` of its source
    repository at the locked commit.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

import yaml

from .build import BuildError, file_bytes_at_commit

# The one Composer version the registry builds with. A release record
# stores the version it was built with (`build: {composer: ...}`).
COMPOSER_VERSION = "2.11.4"
# The release phar of that version, as published at getcomposer.org with
# this checksum. Pinned here so every place that builds (an author's release
# run, the index PR check, the archive deposit) runs the same Composer with
# no workflow file to keep in step.
COMPOSER_PHAR_URL = f"https://getcomposer.org/download/{COMPOSER_VERSION}/composer.phar"
COMPOSER_PHAR_SHA256 = "564e8ef1c09f08d3e3244b652e61379ee5153a8ea014debce0490ac9f81ec8de"

LISTING_PATH = ".camp/listing.yml"

# The version Composer records for the plugin itself in
# vendor/composer/installed.php. Left to itself Composer asks git (or hg,
# svn, fossil) about the folder it runs in, so a build under somebody's
# checkout would record that checkout's branch and commit. This is the
# value Composer falls back to when it finds no repository at all.
ROOT_VERSION = "1.0.0+no-version-set"

NEVER_BUNDLED = frozenset({"moodle/moodle", "moodle/lms", "moodle/composer-installer"})

# composer.json `config` keys that only shape the generated autoloader.
# Anything else (vendor-dir, bin-dir, cache-dir, ...) could move where
# Composer writes, so it is refused rather than interpreted.
SAFE_CONFIG = frozenset({
    "platform", "platform-check", "prepend-autoloader", "optimize-autoloader",
    "classmap-authoritative", "apcu-autoloader", "autoloader-suffix",
    "sort-packages", "allow-plugins", "lock", "preferred-install",
})

_NAME = re.compile(r"^[a-z0-9]([_.-]?[a-z0-9]+)*/[a-z0-9](([_.]|-{1,2})?[a-z0-9]+)*$")
_SOURCE = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
# What Composer itself writes outside the package directories.
_GENERATED = re.compile(
    r"^vendor/(autoload\.php|bin/[^/]+|composer/(ClassLoader\.php|InstalledVersions\.php"
    r"|LICENSE|installed\.(json|php)|platform_check\.php|autoload_[a-z0-9_]+\.php))$")

Entries = dict[str, tuple[bytes, bool]]


def declared_build(repo: str, commit: str) -> dict | None:
    """The build a release asks for in `.camp/listing.yml` at its commit:
    `{"composer": <pinned version>}` when the listing says `build: composer`,
    else None (the plain build from the tag)."""
    raw = file_bytes_at_commit(repo, commit, LISTING_PATH)
    if raw is None:
        return None
    try:
        listing = yaml.safe_load(raw)
    except yaml.YAMLError:
        return None
    if isinstance(listing, dict) and listing.get("build") == "composer":
        return {"composer": COMPOSER_VERSION}
    return None


def _autoload_paths(autoload) -> list[str]:
    paths: list[str] = []
    if not isinstance(autoload, dict):
        return paths
    for value in autoload.values():
        groups = value.values() if isinstance(value, dict) else [value]
        for group in groups:
            for path in group if isinstance(group, list) else [group]:
                if isinstance(path, str):
                    paths.append(path)
    return paths


def lock_problems(manifest: dict, lock: dict) -> list[str]:
    """Why this composer.json + composer.lock cannot be built by the
    registry; empty when they can. Pure: no network, no filesystem."""
    problems: list[str] = []
    config = manifest.get("config") or {}
    if not isinstance(config, dict):
        problems.append("composer.json config is not an object")
    else:
        for key in sorted(set(config) - SAFE_CONFIG):
            problems.append(f"composer.json sets config.{key}, which the registry build does not allow")
    for path in _autoload_paths(manifest.get("autoload")):
        if path.startswith("/") or "\\" in path or ".." in path.split("/"):
            problems.append(f"composer.json autoload path {path!r} points outside the plugin")

    packages = lock.get("packages")
    if not isinstance(packages, list):
        return problems + ["composer.lock has no packages list"]
    seen: set[str] = set()
    for package in packages:
        name = package.get("name") if isinstance(package, dict) else None
        if not isinstance(name, str) or not _NAME.match(name) or name in seen:
            problems.append(f"composer.lock lists a package with an unusable or repeated name: {name!r}")
            continue
        seen.add(name)
        if name in NEVER_BUNDLED:
            problems.append(
                f"composer.lock installs {name}; Moodle and its installer are never "
                f"bundled into a plugin, so the lock must not list them as runtime packages")
            continue
        if package.get("type", "library") != "library":
            problems.append(f"{name}: only packages of type library can be bundled, "
                            f"this one is {package.get('type')!r}")
            continue
        source = package.get("source") or {}
        dist = package.get("dist") or {}
        reference = str(source.get("reference", ""))
        match = _SOURCE.match(str(source.get("url", "")))
        if source.get("type") != "git" or not match or not _SHA.match(reference):
            problems.append(f"{name}: the lock must give a github.com git source at a full commit SHA")
            continue
        expected = f"https://api.github.com/repos/{match[1]}/{match[2]}/zipball/{reference}"
        if dist.get("type") != "zip" or dist.get("url") != expected or dist.get("reference") != reference:
            problems.append(f"{name}: the lock's dist must be {expected}")
    return problems


def install_manifest(manifest: dict) -> dict:
    """The composer.json Composer is run with: the tagged one, minus Moodle
    and its installer in `require`, minus scripts and repositories. The
    artifact still ships the tagged composer.json untouched."""
    out = {k: v for k, v in manifest.items() if k not in ("scripts", "repositories")}
    if isinstance(manifest.get("require"), dict):
        out["require"] = {k: v for k, v in manifest["require"].items()
                          if k.lower() not in NEVER_BUNDLED}
    return out


def _download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "camp-tools"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def _composer_phar() -> Path:
    """The pinned composer.phar, downloaded once per machine and checked
    against the pinned checksum on every use."""
    cache = (Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
             / "camp" / f"composer-{COMPOSER_VERSION}.phar")
    if cache.exists() and hashlib.sha256(cache.read_bytes()).hexdigest() == COMPOSER_PHAR_SHA256:
        return cache
    try:
        data = _download(COMPOSER_PHAR_URL)
    except OSError as exc:
        raise BuildError(f"could not download Composer {COMPOSER_VERSION} "
                         f"from {COMPOSER_PHAR_URL}: {exc}")
    if hashlib.sha256(data).hexdigest() != COMPOSER_PHAR_SHA256:
        raise BuildError(f"{COMPOSER_PHAR_URL} does not have the checksum camp-tools "
                         f"pins for Composer {COMPOSER_VERSION}; not running it")
    cache.parent.mkdir(parents=True, exist_ok=True)
    partial = cache.with_name(f"{cache.name}.{os.getpid()}")
    partial.write_bytes(data)
    os.replace(partial, cache)
    return cache


def _composer_command() -> list[str]:
    """How to run the pinned Composer: `php` with the pinned phar, or the
    command CAMP_COMPOSER names (a container, for a machine without PHP)."""
    override = os.environ.get("CAMP_COMPOSER")
    if override:
        return shlex.split(override)
    php = shutil.which("php")
    if not php:
        raise BuildError(f"the Composer build needs PHP on the PATH to run Composer "
                         f"{COMPOSER_VERSION}, or CAMP_COMPOSER set to a command that runs it")
    return [php, str(_composer_phar())]


def _run_composer(root: Path) -> None:
    """Run the locked install in `root` with the pinned Composer."""
    command = _composer_command()
    home = root.parent / "home"
    home.mkdir(exist_ok=True)
    # A fresh environment: no COMPOSER_AUTH or other inherited setting can
    # reach the build, and the root version is fixed (see ROOT_VERSION).
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(home),
           "COMPOSER_HOME": str(home / "composer"), "COMPOSER_NO_INTERACTION": "1",
           "COMPOSER_ROOT_VERSION": ROOT_VERSION}

    def run(*args: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run([*command, *args], cwd=root, env=env,
                                  capture_output=True, text=True, timeout=600)
        except FileNotFoundError:
            raise BuildError(f"Composer not found ({command[0]}); the Composer build needs "
                             f"Composer {COMPOSER_VERSION}, set CAMP_COMPOSER to a command that runs it")
        except subprocess.TimeoutExpired:
            raise BuildError("composer install did not finish in 10 minutes")

    found = re.search(r"Composer version (\S+)", run("--version", "--no-ansi").stdout)
    if not found or found[1] != COMPOSER_VERSION:
        raise BuildError(f"the Composer build needs Composer {COMPOSER_VERSION}, "
                         f"found {found[1] if found else 'none'}; the files Composer "
                         f"generates differ between versions")
    result = run("install", "--no-dev", "--no-scripts", "--no-plugins",
                 "--no-interaction", "--no-progress", "--no-ansi", "--prefer-dist")
    if result.returncode != 0:
        tail = " ".join((result.stderr or result.stdout).strip().splitlines()[-3:])
        raise BuildError(f"composer install from composer.lock failed: {tail}")


def _fetch_archive(url: str, reference: str) -> dict[str, bytes]:
    """The files `git archive` gives for a library repository at a commit,
    fetched by SHA: git names objects by their content, so what arrives is
    that commit or the fetch fails."""
    env = {"PATH": os.environ.get("PATH", ""), "GIT_TERMINAL_PROMPT": "0",
           "HOME": os.environ.get("HOME", "/")}

    def git(repo: str, *args: str) -> bytes:
        result = subprocess.run(["git", "-C", repo, *args], capture_output=True, env=env)
        if result.returncode != 0:
            raise BuildError(f"{url} at {reference[:12]}: git {args[0]} failed: "
                             f"{result.stderr.decode(errors='replace').strip()}")
        return result.stdout

    with tempfile.TemporaryDirectory(prefix="camp-library-") as tmp:
        git(tmp, "init", "--quiet", "--bare")
        git(tmp, "fetch", "--quiet", "--depth", "1", url, reference)
        data = git(tmp, "archive", "--format=tar", reference)
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for member in tar:
            if member.isdir():
                continue
            if not member.isfile():
                raise BuildError(f"{url} at {reference[:12]} contains {member.name}, "
                                 f"which is not a regular file")
            fileobj = tar.extractfile(member)
            assert fileobj is not None
            files[member.name] = fileobj.read()
    return files


def _read_vendor(root: Path) -> Entries:
    vendor = root / "vendor"
    produced: Entries = {}
    for dirpath, dirnames, filenames in os.walk(vendor):
        for name in [*dirnames, *filenames]:
            path = Path(dirpath) / name
            if path.is_symlink():
                raise BuildError(f"Composer wrote a symlink: {path.relative_to(root)}")
        for name in filenames:
            path = Path(dirpath) / name
            produced[path.relative_to(root).as_posix()] = (
                path.read_bytes(), bool(path.stat().st_mode & 0o100))
    return produced


def vendor_entries(tree: Entries, build: dict) -> Entries:
    """The vendor/ files to add to a release whose tagged tree is `tree`
    (path -> (bytes, executable), as build_zip holds it)."""
    if set(build) != {"composer"} or build["composer"] != COMPOSER_VERSION:
        raise BuildError(f"this release records the build {build!r}; this camp-tools "
                         f"builds with Composer {COMPOSER_VERSION} only")
    if any(name.startswith("vendor/") for name in tree):
        raise BuildError("the tag commits vendor/ and its listing asks for a Composer "
                         "build; a release is one or the other")
    try:
        manifest = json.loads(tree["composer.json"][0])
        lock = json.loads(tree["composer.lock"][0])
    except KeyError as exc:
        raise BuildError(f"a Composer build needs {exc.args[0]} in the release: "
                         f"committed at the tag and not export-ignored")
    except ValueError as exc:
        raise BuildError(f"composer.json or composer.lock is not valid JSON: {exc}")
    if not isinstance(manifest, dict) or not isinstance(lock, dict):
        raise BuildError("composer.json and composer.lock must each hold a JSON object")
    problems = lock_problems(manifest, lock)
    if problems:
        raise BuildError("Composer build refused: " + "; ".join(problems))

    with tempfile.TemporaryDirectory(prefix="camp-composer-") as tmp:
        root = Path(tmp) / "plugin"
        for name, (content, executable) in tree.items():
            if name.startswith("/") or posixpath.normpath(name) != name or name.startswith(".."):
                raise BuildError(f"unusable path in the source tree: {name}")
            dest = root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
            if executable:
                dest.chmod(0o755)
        (root / "composer.json").write_text(json.dumps(install_manifest(manifest), indent=4))
        _run_composer(root)
        produced = _read_vendor(root)

    packages = {package["name"]: package["source"] for package in lock["packages"]}
    installed: dict[str, dict[str, bytes]] = {name: {} for name in packages}
    for path, (content, _) in produced.items():
        owner = next((n for n in packages if path.startswith(f"vendor/{n}/")), None)
        if owner:
            installed[owner][path[len(f"vendor/{owner}/"):]] = content
        elif not _GENERATED.match(path):
            raise BuildError(f"Composer wrote a file the registry does not expect: {path}")
    for name, source in packages.items():
        expected = _fetch_archive(source["url"], source["reference"])
        got = installed[name]
        if got != expected:
            differing = sorted((set(expected) ^ set(got))
                               | {p for p in set(expected) & set(got) if expected[p] != got[p]})
            raise BuildError(
                f"{name}: the installed files are not {source['url']} at "
                f"{source['reference'][:12]} ({len(differing)} path(s) differ, "
                f"first: {differing[0]})")
    return produced
