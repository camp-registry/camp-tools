"""Source verification: prove each recorded release matches its public source.

For every release in an index entry (RFC §4.2):

  1. clone the declared source repository (or use a local checkout),
  2. resolve the declared tag and confirm it still points at the recorded
     commit — a moved or force-pushed tag is a hard failure,
  3. rebuild the canonical ZIP deterministically from that commit,
  4. confirm the rebuilt artifact's SHA-256 matches the ledger,
  5. if a listing hash is pinned, confirm .camp/listing.yml at that commit
     still matches it,
  6. confirm every location declared in the release's thirdpartylibs.xml
     exists in the artifact — the tag must contain everything it declares
     (AUTHORS.md release rule three; Moodle's own grunt tooling stats each
     declared location in every installed component and aborts the whole
     site build on a missing one).

A release already published (present, unchanged, in the base version of the
entry) stops after step 2. It passed the rest before it merged and its ZIP is
in the archive (D22); the commit SHA pins the source, so a rebuild could only
fail over a change in camp's own tools.
"""

from __future__ import annotations

import hashlib
import io
import posixpath
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from xml.etree import ElementTree

from .build import (BuildError, build_zip, file_bytes_at_commit, plugin_folder,
                    resolve_tag)
from .composerbuild import declared_build
from .validate import load_entry, validate_listing_bytes

LISTING_PATH = ".camp/listing.yml"


@dataclass
class ReleaseResult:
    version: str
    ok: bool
    checks: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    # Warn-only findings (D23): true statements about the release that do not
    # gate verification, e.g. a pinned listing manifest that will not render.
    warnings: list[str] = field(default_factory=list)


def _clone(source: str, dest: str) -> None:
    result = subprocess.run(
        ["git", "clone", "--quiet", source, dest],
        capture_output=True,
    )
    if result.returncode != 0:
        raise BuildError(f"clone of {source} failed: {result.stderr.decode(errors='replace').strip()}")


def thirdparty_problems(zip_data: bytes, component: str) -> list[str] | None:
    """Declared-contents check for one built artifact.

    Returns None when the release ships no thirdpartylibs.xml, else the
    list of problems: declared locations absent from the artifact, or a
    manifest that isn't valid XML. Both fail verification — a release
    whose own manifest misdescribes it can't be vouched for, and Moodle's
    grunt ignorefiles hard-fails any site that installs it."""
    folder = plugin_folder(component)
    with zipfile.ZipFile(io.BytesIO(zip_data)) as archive:
        names = set(archive.namelist())
        manifest = f"{folder}/thirdpartylibs.xml"
        if manifest not in names:
            return None
        raw = archive.read(manifest)
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError as exc:
        return [f"thirdpartylibs.xml is not well-formed XML: {exc}"]
    problems = []
    for library in root.iter("library"):
        raw = (library.findtext("location") or "").strip()
        if not raw:
            continue
        # Moodle's own tooling joins the location onto the plugin folder with
        # path.posix.join, so `./amd/src/x.js` and `amd/src/x.js/` name the
        # same file; normalise the same way before looking it up.
        location = posixpath.normpath(raw.strip("/"))
        if location in (".", ""):
            continue
        if location.startswith("../"):
            # Resolves outside the plugin folder (theme_adaptable declared
            # ../boost/...): whatever it points at lives in another
            # component, so it cannot be in this artifact and is that
            # component's to declare.
            problems.append(
                f"thirdpartylibs.xml declares {raw}, which points outside the "
                f"plugin — a library another component ships (a parent theme, "
                f"Moodle core) is that component's to declare, not this one's"
            )
            continue
        prefixed = f"{folder}/{location}"
        if prefixed in names or any(n.startswith(prefixed + "/") for n in names):
            continue
        problems.append(
            f"thirdpartylibs.xml declares {raw}, which is not in the "
            f"release — the tag must contain everything it declares"
        )
    return problems


def verify_entry(entry_path: str | Path, source_override: str | None = None,
                 published: list[dict] | None = None) -> list[ReleaseResult]:
    """Verify the releases of one index entry. source_override uses a local
    checkout instead of cloning (for development and for CI cache hits).

    `published` is the release list of the entry on the base branch. A record
    identical to one of those only has its tag checked against the recorded
    commit; it is not rebuilt. Without it every release is rebuilt.

    Advisory-revoked releases are recorded history, not live claims: they
    are withdrawn from every installation channel and their artifacts are
    archived for forensics, so re-verifying them against upstream forever
    is meaningless (and impossible when the defect IS the recorded ref,
    camp-tools#15). They are reported as skipped, never failed."""
    entry_path = Path(entry_path)
    entry = load_entry(entry_path)
    component = entry["component"]
    results: list[ReleaseResult] = []

    root = entry_path.resolve().parent.parent.parent
    advisories = None
    if (root / "advisories").is_dir():
        from .advisory import AdvisorySet
        advisories = AdvisorySet.load(root)

    with tempfile.TemporaryDirectory(prefix="camp-verify-") as tmp:
        if source_override:
            repo = source_override
        else:
            repo = str(Path(tmp) / "source")
            _clone(entry["source"], repo)

        for release in entry["releases"]:
            result = ReleaseResult(version=release["version"], ok=True)
            results.append(result)

            if advisories and advisories.is_revoked(component, str(release["version"])):
                result.checks.append(
                    "revoked by advisory — withdrawn from installation; "
                    "verification skipped")
                continue

            try:
                commit = resolve_tag(repo, release["tag"])
            except BuildError as exc:
                result.ok = False
                result.problems.append(f"tag {release['tag']}: {exc}")
                continue

            if commit != release["commit"]:
                result.ok = False
                result.problems.append(
                    f"tag {release['tag']} now points at {commit[:12]}, ledger records "
                    f"{release['commit'][:12]} — tag was moved after publication"
                )
                continue
            result.checks.append(f"tag {release['tag']} -> {commit[:12]} matches ledger")

            if published and release in published:
                result.checks.append(
                    "already published — archived artifact stands, not rebuilt")
                continue

            recorded = release.get("build")
            if bool(declared_build(repo, commit)) != bool(recorded):
                result.ok = False
                result.problems.append(
                    f"{LISTING_PATH} at {commit[:12]} "
                    + ("asks for a Composer build (build: composer) but the record has no build field"
                       if not recorded else
                       "does not ask for a Composer build but the record has a build field"))
                continue

            try:
                artifact = build_zip(repo, release["tag"], component, build=recorded)
            except BuildError as exc:
                result.ok = False
                result.problems.append(f"build failed: {exc}")
                continue

            if artifact.sha256 != release["zip-sha256"]:
                result.ok = False
                result.problems.append(
                    f"rebuilt ZIP sha256 {artifact.sha256} != ledger {release['zip-sha256']}"
                )
            else:
                result.checks.append(
                    f"rebuilt ZIP ({artifact.file_count} files) sha256 matches ledger"
                )

            declared = thirdparty_problems(artifact.data, component)
            if declared:
                result.ok = False
                result.problems.extend(declared)
            elif declared is not None:
                result.checks.append("thirdpartylibs.xml declared locations all present")

            pinned = release.get("listing-sha256")
            if pinned:
                raw = file_bytes_at_commit(repo, commit, LISTING_PATH)
                if raw is None:
                    result.ok = False
                    result.problems.append(f"{LISTING_PATH} missing at {commit[:12]} but hash is pinned")
                elif hashlib.sha256(raw).hexdigest() != pinned:
                    result.ok = False
                    result.problems.append(f"{LISTING_PATH} hash mismatch at {commit[:12]}")
                else:
                    result.checks.append("pinned listing manifest matches")
                    # The pin proves the bytes; it does not prove they parse.
                    # An invalid manifest is skipped at publish and the plugin
                    # page silently falls back to the index entry's discovery
                    # summary (camp-tools#23) — tell the author here instead.
                    listing_problems = validate_listing_bytes(raw)
                    if listing_problems:
                        more = (f" (+{len(listing_problems) - 1} more)"
                                if len(listing_problems) > 1 else "")
                        # PyYAML errors span lines; keep the warning one line
                        # so it also works as a GitHub Actions annotation.
                        first = " ".join(listing_problems[0].split())
                        result.warnings.append(
                            f"{LISTING_PATH} at {commit[:12]} is invalid and the site "
                            f"will not show its content (the page falls back to the "
                            f"index entry summary); fix it for the next release: "
                            f"{first}{more}")

    return results
