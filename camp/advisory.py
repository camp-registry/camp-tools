"""Security advisories (RFC §5.3): validation, version matching, revocation.

Advisories live flat at index/advisories/<CAMP-YYYY-NNNN>.yml and are
authoritative index content. The id is registry-global (it is the public
permalink and the Packagist remoteId), so the filename IS the id: a flat
directory makes two concurrently assigned ids collide as a git add/add
conflict instead of silently coexisting in per-component subdirectories.
Downstream effects, all mechanical:

  - `camp composer` drops revoked versions from packages.json and emits
    every advisory in a Packagist-compatible security-advisories document,
    so `composer audit` warns automatically (RFC §6.1).
  - `camp site` shows advisories on the plugin page instead of the
    "no open advisories" card.
  - the release ledger is never touched: revocation removes a version from
    *installation channels*, the archive and history stay intact.

An advisory has a kind (camp-tools#98): `security` describes a
vulnerability in the plugin's code, `withdrawal` takes a release out of
installation for another stated reason. The kind changes how an advisory
is worded, never who is told about it.

The component need not have an index entry (camp-tools#100): the registry
also issues advisories for plugins it does not list. Such an advisory says
so itself (`unlisted: true`), because a mistyped component looks the same.
It has no ledger behind it, so it cannot revoke anything, and no plugin
page, so it names its sources in `references`.

Version matching implements the subset of Composer constraint syntax the
schema allows: comma-separated AND of >=, <=, >, <, = against dotted
numeric versions. A suffix after the numbers is compared as text, except
that a run of digits in it is compared as a number, so -r10 is above -r9
and -beta10 above -beta2 (camp-tools#102). A suffix that names a
pre-release (alpha, beta, rc) puts the version below the same numbers
without a suffix; any other suffix puts it above (_suffix_key). tool_camp
carries the same matcher in PHP; tests/fixtures/advisory-matcher-vectors.json
holds the cases both are tested against (camp-tools#97).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .validate import ValidationError  # noqa: F401  (re-exported for callers)

ADVISORIES_RELPATH = "advisories"
# Vendor of the package name an advisory is published under when its
# component has no index entry: camp/moodle-<component> (camp-tools#100).
UNLISTED_VENDOR = "camp"
_OP_RE = re.compile(r"^(>=|<=|>|<|=)(.+)$")
# The words that make a suffix a pre-release, lowest first, and how a suffix
# that starts with one is read: punctuation, the word, then its number if
# it has one (_suffix_key).
_PRERELEASES = ("alpha", "beta", "rc")
_PRERELEASE_RE = re.compile(r"[^\dA-Za-z]*([A-Za-z]+)(?:[^\dA-Za-z]*(\d+))?")


def kind_of(advisory: dict) -> str:
    """`security` or `withdrawal`. A record without the field is a security
    advisory: every record written before camp-tools#98 was."""
    return advisory.get("kind", "security")


def release_version(release: dict) -> str:
    """A ledger release's version as advisories match it: the first word of
    the release string, so "1.1.0 (Build: 2025070116)" is "1.1.0"."""
    return str(release["version"]).split(" ")[0]


def _runs(text: str) -> tuple:
    """Alternating runs of text and digits, each run of digits read as a
    number: "-r10" is ("-r", 10) and sorts above "-r9" (camp-tools#102).
    The text given here never starts with a digit, so two results always
    hold the same kind of run at the same place."""
    return tuple(int(run) if run.isdigit() else run
                 for run in re.findall(r"\d+|\D+", text))


def _suffix_key(suffix: str) -> tuple:
    """What follows the numeric prefix, in three classes that sort in this
    order:

    - a pre-release: the first letters of the suffix are alpha, beta or rc,
      in any case. It sorts below the same numbers without a suffix, alpha
      below beta below rc, then by the number after the word (none is below
      any number), then by what follows. Punctuation before the word and
      between the word and its number is not compared, so 1.1.0-RC1,
      1.1.0rc1 and 1.1.0-rc.1 are one version, as they are for Composer;
    - no suffix;
    - any other suffix, compared as runs of text and digits (_runs). This
      is where -r2 is: a later release of the same numbers.

    Only the three whole words name a pre-release. A single letter does
    not: 1.2.0a can be an alpha of 1.2.0 or a later fix of it, the string
    does not say which, and it stays above 1.2.0 as it was."""
    if not suffix:
        return (0,)
    match = _PRERELEASE_RE.match(suffix)
    if match and match.group(1).lower() in _PRERELEASES:
        rank = _PRERELEASES.index(match.group(1).lower()) - len(_PRERELEASES)
        number = int(match.group(2)) if match.group(2) else -1
        return (rank, number, *_runs(suffix[match.end():]))
    return (1, *_runs(suffix))


def _version_key(version: str) -> tuple:
    """Sortable key: numeric dotted prefix, then any remaining suffix."""
    version = version.lstrip("vV")
    match = re.match(r"^(\d+(?:\.\d+)*)(.*)$", version)
    if not match:
        return ((), _suffix_key(version))
    numbers = tuple(int(part) for part in match.group(1).split("."))
    return (numbers, _suffix_key(match.group(2)))


def version_matches(version: str, constraint: str) -> bool:
    """True if `version` satisfies the AND of all comparator clauses."""
    key = _version_key(version)
    for clause in constraint.split(","):
        match = _OP_RE.match(clause.strip())
        if not match:
            raise ValueError(f"unparseable constraint clause: {clause!r}")
        op, bound = match.group(1), _version_key(match.group(2).strip())
        ok = {
            ">=": key >= bound, "<=": key <= bound,
            ">": key > bound, "<": key < bound, "=": key == bound,
        }[op]
        if not ok:
            return False
    return True


def feed_facts(advisory: dict, releases: list[dict]) -> dict:
    """The `camp` object of an advisory in the published feed (camp-tools#97):
    what a Moodle site needs to match and explain an advisory, beside the
    keys Composer reads.

    The range and the fixed version are as the record wrote them. The feed's
    own affectedVersions is rewritten for Composer (=v5.2-r1 goes out as
    =v5.2-patch1), and a site has the release string the plugin declares.
    The $plugin->version numbers come from the ledger, so they cover the
    releases the registry published and no others: a client that does not
    find its number in the list falls back to the range."""
    affected = sorted({release["moodle-version"] for release in releases
                       if version_matches(release_version(release),
                                          advisory["affected-versions"])})
    facts: dict = {
        "kind": kind_of(advisory),
        "affected-versions": advisory["affected-versions"],
        "affected-moodle-versions": affected,
        "revoked": bool(advisory.get("revoke")),
    }
    fixed = advisory.get("fixed-in")
    if fixed:
        facts["fixed-in"] = fixed
        fixed_key = _version_key(str(fixed))
        for release in releases:
            if _version_key(release_version(release)) == fixed_key:
                facts["fixed-moodle-version"] = release["moodle-version"]
                break
    return facts


def entry_path(index_dir: str | Path, component: str) -> Path:
    """Where a component's index entry lives, whether or not it exists."""
    return (Path(index_dir) / "plugins" / component.partition("_")[0]
            / f"{component}.yml")


@dataclass
class AdvisorySet:
    """All advisories in an index tree, keyed by component."""
    by_component: dict[str, list[dict]] = field(default_factory=dict)

    @classmethod
    def load(cls, index_dir: str | Path) -> "AdvisorySet":
        advisories = cls()
        root = Path(index_dir) / ADVISORIES_RELPATH
        for path in sorted(root.glob("*.yml")) if root.exists() else []:
            with open(path) as f:
                advisory = yaml.safe_load(f)
            advisories.by_component.setdefault(advisory["component"], []).append(advisory)
        return advisories

    def for_component(self, component: str) -> list[dict]:
        return self.by_component.get(component, [])

    def is_revoked(self, component: str, version: str) -> bool:
        return any(
            advisory.get("revoke") and version_matches(version, advisory["affected-versions"])
            for advisory in self.for_component(component))

    def affecting(self, component: str, version: str) -> list[dict]:
        return [advisory for advisory in self.for_component(component)
                if version_matches(version, advisory["affected-versions"])]


def validate_advisory(path: str | Path, index_dir: str | Path | None = None) -> list[str]:
    """Schema validation plus registry cross-checks."""
    import json

    import jsonschema

    from .validate import SCHEMA_DIR

    problems: list[str] = []
    try:
        with open(path) as f:
            advisory = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as exc:
        return [str(exc)]

    with open(SCHEMA_DIR / "advisory.schema.json") as f:
        schema = json.load(f)
    validator = jsonschema.Draft202012Validator(schema)
    for error in sorted(validator.iter_errors(advisory), key=str):
        location = "/".join(str(p) for p in error.absolute_path) or "(root)"
        problems.append(f"{location}: {error.message[:160]}")
    if problems:
        return problems

    expected = Path(ADVISORIES_RELPATH) / f"{advisory['id']}.yml"
    if Path(path).parts[-2:] != expected.parts:
        problems.append(f"file belongs at {expected.as_posix()}")

    try:
        version_matches("1.0.0", advisory["affected-versions"])
    except ValueError as exc:
        problems.append(str(exc))

    if kind_of(advisory) == "withdrawal" and not advisory.get("revoke"):
        problems.append("a withdrawal takes its versions out of installation: "
                        "set revoke: true")

    # A plugin the registry does not list (camp-tools#100). Nothing of it
    # is in an installation channel, and it has no plugin page that says
    # where it comes from.
    unlisted = bool(advisory.get("unlisted"))
    if unlisted and advisory.get("revoke"):
        problems.append("an advisory for a plugin CAMP does not list cannot "
                        "revoke: there is nothing to withdraw")
    if unlisted and not advisory.get("references"):
        problems.append("an advisory for a plugin CAMP does not list needs "
                        "references: where the plugin is distributed, and what "
                        "the advisory rests on")

    if index_dir is not None:
        component = advisory["component"]
        listed = entry_path(index_dir, component).exists()
        if unlisted and listed:
            problems.append(f"component {component} is in the index: "
                            f"remove unlisted")
        if not unlisted and not listed:
            near = _nearest_listed(index_dir, component)
            hint = f" (did you mean {near}?)" if near else ""
            problems.append(f"component {component} is not in the index{hint}; "
                            f"if CAMP does not list this plugin, set "
                            f"unlisted: true")
    return problems


def _nearest_listed(index_dir: str | Path, component: str) -> str | None:
    """The listed component a mistyped one most likely meant, if any is
    close. Compared without the plugin type, which every name in the folder
    shares and which would make unrelated names look alike."""
    import difflib

    prefix = component.partition("_")[0] + "_"
    listed = [p.stem.removeprefix(prefix)
              for p in entry_path(index_dir, component).parent.glob("*.yml")]
    near = difflib.get_close_matches(component.removeprefix(prefix), listed,
                                     n=1, cutoff=0.85)
    return f"{prefix}{near[0]}" if near else None


def next_id(index_dir: str | Path, year: int) -> str:
    """Next sequential advisory id for the given year."""
    root = Path(index_dir) / ADVISORIES_RELPATH
    prefix = f"CAMP-{year}-"
    highest = 0
    for path in root.glob(f"{prefix}*.yml") if root.exists() else []:
        try:
            highest = max(highest, int(path.stem.rsplit("-", 1)[1]))
        except ValueError:
            continue
    return f"{prefix}{highest + 1:04d}"
