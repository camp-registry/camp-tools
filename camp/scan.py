"""Ecosystem seeding scanner (RFC §4.4, Tier 0 discovery).

Finds GPL-licensed Moodle plugins on GitHub and writes metadata-only Tier 0
index entries: name, repo, description, discovery date. No artifacts are
referenced or hosted; a discovered listing is a search result plus a "claim
this plugin" path for its author, removable on request, no questions asked.

Discovery angles (each candidate must pass ALL acceptance checks):
  - search queries over topics and naming conventions
    (default: topic:moodle-plugin, then "moodle in:name")
  - acceptance: not a fork, GPL-family license, and a version.php at the
    repo root whose $plugin->component (or legacy $module->component) is a
    valid frankenstyle name

Component names already present in the index are never overwritten —
registered names map to their canonical source (RFC §8).

GitHub rate limits: unauthenticated is 10 searches/min and works fine for
small runs; set GITHUB_TOKEN for large sweeps. Raw file fetches go through
raw.githubusercontent.com, which does not count against the API quota.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import yaml

from . import apptoken, directorymap, plugintypes, standardplugins, versionphp
from . import metricsfile
from .moodleversions import BRANCHES

USER_AGENT = "camp-seeding-scanner/0.1 (community Moodle plugin repository)"
# Frankenstyle plugin-type prefixes, used to build targeted name searches.
# A prefix search (e.g. "moodle-mod_ in:name") returns a corpus small enough
# to paginate near-fully, and sorting it by recent activity surfaces new and
# low-star plugins that a stars-sorted "moodle in:name" (27k+ results, hard-
# capped at 1000 by GitHub) never reaches.
FRANKENSTYLE_PREFIXES = [
    "mod", "local", "block", "theme", "tool", "qtype", "auth", "enrol",
    "format", "filter", "atto", "tiny", "report", "availability",
    "profilefield", "paygw", "assignsubmission", "assignfeedback",
    "gradingform", "customfield", "datafield", "editor", "message",
    "quiz", "quizaccess", "repository", "search", "webservice", "logstore",
    "antivirus", "cachestore", "contenttype", "fileconverter", "media",
    "mlbackend", "plagiarism", "portfolio", "qbehaviour", "coursereport",
]
# (query, sort) pairs. Topic queries by stars (popular first); frankenstyle
# name queries by recent push (new/low-star plugins first).
DEFAULT_QUERY_SPECS = (
    [("topic:moodle-plugin fork:false", "stars"),
     ("moodle in:name fork:false", "stars")]
    + [(f"moodle-{prefix}_ in:name fork:false", "updated")
       for prefix in FRANKENSTYLE_PREFIXES]
)
DEFAULT_QUERIES = [spec[0] for spec in DEFAULT_QUERY_SPECS]  # names only, back-compat
GPL_PREFIXES = ("GPL-", "AGPL-", "LGPL-")
# GPL-compatible permissive licenses (FSF compatibility list). Listed at
# Tier 0 with the license surfaced as a badge — disclosure, not gatekeeping.
# Deliberately absent: CC-BY-SA (one-way compatible with GPLv3 only),
# NOASSERTION (unclassifiable — a candidate for content-based re-checking).
COMPATIBLE_LICENSES = {
    "MIT", "MIT-0", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "0BSD",
    "ISC", "Unlicense", "CC0-1.0", "WTFPL", "Zlib",
}
COMPONENT_RE = re.compile(
    r"\$(?:plugin|module)->component\s*=\s*['\"]([a-z][a-z0-9]*_[a-z][a-z0-9_]*)['\"]"
)


@dataclass
class Candidate:
    full_name: str
    html_url: str
    owner: str
    description: str
    license_spdx: str | None
    stars: int
    default_branch: str
    archived: bool
    platform: str = "github"
    pushed_at: str | None = None
    forks: int = 0
    open_issues: int = 0


@dataclass
class ScanResult:
    candidate: Candidate
    outcome: str  # written | exists | copy | name-collision | no-version-php | bad-license | skipped-known | fetch-error
    component: str | None = None


# --- scan ledger -------------------------------------------------------------
# Every evaluated repository is recorded in a ledger committed alongside the
# index (index/discovery/scan-ledger.yml): outcome, human-readable detail,
# first-seen and last-checked dates. This makes rejections auditable ("why
# isn't X listed?"), lets re-scans skip recently-checked repos instead of
# re-fetching them, and gives outreach a list of nearly-eligible plugins
# (e.g. rejected only for a missing license). Entries are re-evaluated once
# they are older than the recheck window.

LEDGER_RELPATH = Path("discovery") / "scan-ledger.yml"
DEFAULT_RECHECK_DAYS = 30


def load_ledger(index_dir: str | Path) -> dict:
    path = Path(index_dir) / LEDGER_RELPATH
    if not path.exists():
        return {}
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    return data.get("repos", {})


def save_ledger(index_dir: str | Path, repos: dict) -> None:
    path = Path(index_dir) / LEDGER_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        f.write("# Scan ledger: every repository the discovery scan has evaluated,\n"
                "# with the outcome and why. Maintained by `camp scan`; do not edit\n"
                "# release data here — this file never affects installed artifacts.\n")
        yaml.safe_dump({"repos": dict(sorted(repos.items()))}, f,
                       sort_keys=False, allow_unicode=True)


# Outcomes the recheck window never reopens. 'opted-out' is a maintainer's
# standing request (RFC §4.4): re-evaluating it would re-list a repository
# whose owner asked to be removed. Keyed by repository, so a later rename
# of the repo escapes the marker; the rename detector doesn't track
# unlisted repos, and that residual risk is accepted.
PERMANENT_OUTCOMES = frozenset({"opted-out"})


def should_skip(ledger: dict, full_name: str, today: str,
                recheck_days: int = DEFAULT_RECHECK_DAYS,
                established: dict | None = None) -> bool:
    """Skip repos already evaluated within the recheck window. 'written'
    entries are never skipped by the ledger (the index itself is the
    authority for those); PERMANENT_OUTCOMES are always skipped. A repo
    parked only because its plugin-type prefix was unknown is re-evaluated
    as soon as that family is established (camp-tools#16), not when its
    record ages out: the review is the event the record was waiting for."""
    record = ledger.get(full_name)
    if record is None or record.get("outcome") == "written":
        return False
    if record.get("outcome") in PERMANENT_OUTCOMES:
        return True
    if review_declined(record):
        return True
    if established and parked_for_unknown_type(record) in established:
        return False
    last = datetime.date.fromisoformat(record["last-checked"])
    age = (datetime.date.fromisoformat(today) - last).days
    return age < recheck_days


def review_declined(record: dict) -> bool:
    """A needs-review record a human declined (camp-tools#68) stays out of
    the sweep for as long as the reason it was parked on is unchanged: a
    new reason is a new event, a repeat of the same one is not."""
    resolution = record.get("resolution") or {}
    return (record.get("outcome") == "needs-review"
            and resolution.get("verdict") == "declined"
            and resolution.get("detail") == record.get("detail"))


_UNKNOWN_TYPE_DETAIL = re.compile(r"^unknown plugin type '([a-z][a-z0-9]*)'")


def parked_for_unknown_type(record: dict) -> str | None:
    """The prefix a needs-review record is parked on, or None when the
    record is anything else (name mismatch, shadowing, collision...)."""
    if record.get("outcome") != "needs-review":
        return None
    match = _UNKNOWN_TYPE_DETAIL.match(record.get("detail") or "")
    return match.group(1) if match else None


def record_outcome(ledger: dict, candidate: Candidate, outcome: str,
                   detail: str, today: str, component: str | None = None) -> None:
    previous = ledger.get(candidate.full_name, {})
    entry = {
        "outcome": outcome,
        "detail": detail,
        "first-seen": previous.get("first-seen", today),
        "last-checked": today,
    }
    # Collision-class outcomes carry the component explicitly so the
    # claim-time check in index CI can grep the ledger without parsing
    # detail strings; unknown-type needs-review records carry it so the
    # family report can group members by prefix (name-mismatch records
    # pass no component and are unchanged).
    if component and outcome in ("copy", "name-collision", "needs-review",
                                 "core-component", "name-mismatch"):
        entry["component"] = component
    # non-GitHub rows carry their host so review surfaces can link them;
    # GitHub is the default and stays implicit (camp-tools#31)
    if candidate.platform == "gitlab":
        entry["host"] = "gitlab.com"
    # A human collision verdict outlives rechecks (camp-tools#57): the
    # scanner re-derives outcome and detail, never the decision.
    if previous.get("resolution"):
        entry["resolution"] = previous["resolution"]
    ledger[candidate.full_name] = entry


# Verdicts an operator may record on a name-collision record
# (camp-tools#57). copy-of-listed: the colliding repository is a copy or
# re-upload of the listed plugin (no dispute to hold). dispute-lost /
# dispute-won: a NAMESPACE.md name-dispute decided against / for the
# colliding repository (won means the listing was repointed; the record
# is kept for the history).
RESOLUTION_VERDICTS = ("copy-of-listed", "dispute-lost", "dispute-won")


def resolve_collision(index_dir: str | Path, repo: str, verdict: str, ref: str,
                      decided: str | None = None, force: bool = False,
                      log=print) -> dict:
    """Record a human verdict on a name-collision ledger record so the
    claim path stops routing the component to a human (camp-tools#57).
    The verdict must point at where the reasoning was written down
    (NAMESPACE.md: no private adjudication). Raises ValueError/KeyError
    with a plain message on any refusal; writes the ledger on success."""
    if verdict not in RESOLUTION_VERDICTS:
        raise ValueError(f"verdict must be one of {', '.join(RESOLUTION_VERDICTS)}")
    if not ref.startswith("https://"):
        raise ValueError("ref must be the public issue or pull request URL that records the decision")
    index = Path(index_dir)
    ledger = load_ledger(index)
    key = next((k for k in ledger if k.lower() == repo.lower()), None)
    if key is None:
        raise KeyError(f"{repo} is not in the scan ledger")
    entry = ledger[key]
    if entry.get("outcome") != "name-collision":
        raise ValueError(f"{key} is recorded as {entry.get('outcome')!r}, not name-collision")
    if entry.get("resolution") and not force:
        prior = entry["resolution"]
        raise ValueError(f"{key} already resolved: {prior.get('verdict')} ({prior.get('ref')}); "
                         "pass force to replace it")
    entry["resolution"] = {
        "verdict": verdict,
        "ref": ref,
        "decided": decided or datetime.date.today().isoformat(),
    }
    save_ledger(index, ledger)
    log(f"resolved: {key}  [{entry.get('component', '?')}]  {verdict}  {ref}")
    return entry


REVIEW_VERDICTS = ("declined", "listed")


def resolve_review(index_dir: str | Path, repo: str, verdict: str, ref: str,
                   decided: str | None = None, force: bool = False,
                   log=print) -> dict:
    """Record a human verdict on a needs-review ledger record (camp-tools#68):
    `declined` (reviewed, not listed) keeps the repository out of the sweep
    while its parking reason is unchanged; `listed` notes that the seed
    happened after review (the written record is the authority). The ref
    must point at where the reasoning was written down."""
    if verdict not in REVIEW_VERDICTS:
        raise ValueError(f"verdict must be one of {', '.join(REVIEW_VERDICTS)}")
    if not ref.startswith("https://"):
        raise ValueError("ref must be the public issue or pull request URL that records the decision")
    index = Path(index_dir)
    ledger = load_ledger(index)
    key = next((k for k in ledger if k.lower() == repo.lower()), None)
    if key is None:
        raise KeyError(f"{repo} is not in the scan ledger")
    entry = ledger[key]
    if entry.get("outcome") != "needs-review":
        raise ValueError(f"{key} is recorded as {entry.get('outcome')!r}, not needs-review")
    if entry.get("resolution") and not force:
        prior = entry["resolution"]
        raise ValueError(f"{key} already resolved: {prior.get('verdict')} ({prior.get('ref')}); "
                         "pass force to replace it")
    entry["resolution"] = {
        "verdict": verdict,
        "ref": ref,
        "decided": decided or datetime.date.today().isoformat(),
        "detail": entry.get("detail", ""),
    }
    save_ledger(index, ledger)
    log(f"resolved: {key}  [{entry.get('component', '?')}]  {verdict}  {ref}")
    return entry


def unknown_type_detail(index: Path, component: str, version_text: str | None,
                        established: dict) -> str | None:
    """The needs-review reason when the component's type prefix is neither
    a core plugin type nor an established third-party family, else None
    (camp-tools#16). Author intent decides whether a subplugin family
    lists, so first contact with a new prefix stops here for one human
    establishment review; once the family is recorded in the index's
    subplugin-families file, members flow again on the recheck window. The
    reason carries parent evidence when the candidate's version.php
    declares a dependency on a listed component."""
    prefix = component.partition("_")[0]
    if prefix in plugintypes.known_prefixes(established):
        return None
    evidence = ""
    for dep in versionphp.parse_dependencies(version_text or ""):
        dep_type = dep.partition("_")[0]
        if (index / "plugins" / dep_type / f"{dep}.yml").exists():
            evidence = f"; declares dependency on listed {dep}"
            break
    return (f"unknown plugin type '{prefix}'{evidence}; family "
            f"establishment review required before listing (camp-tools#16)")


def listed_unknown_types(index_dir: str | Path) -> dict[str, list[str]]:
    """Already-listed entries whose type prefix is neither core-derived
    nor established, grouped by prefix — the junk-type hygiene queue for
    entries that auto-listed before the type gate existed (camp-index#21).
    Empty type directories (left behind by removals) report as an empty
    member list."""
    index = Path(index_dir)
    known = plugintypes.known_prefixes(plugintypes.load_established(index))
    queue: dict[str, list[str]] = {}
    for type_dir in sorted((index / "plugins").iterdir()):
        if type_dir.is_dir() and type_dir.name not in known:
            queue[type_dir.name] = sorted(p.stem for p in type_dir.glob("*.yml"))
    return queue


# 'prefix' => 'path' pairs in a legacy db/subplugins.php declaration.
_PHP_SUBPLUGINS_RE = re.compile(
    r"['\"]([a-z][a-z0-9]*)['\"]\s*=>\s*['\"]([^'\"]+)['\"]")


def _raw_source_base(source: str) -> str | None:
    """Raw-content base for a repo's default branch, or None for hosts
    the probe does not speak."""
    if source.startswith("https://github.com/"):
        return (source.replace("https://github.com/",
                               "https://raw.githubusercontent.com/")
                .rstrip("/") + "/HEAD")
    if source.startswith("https://gitlab.com/"):
        return source.rstrip("/") + "/-/raw/HEAD"
    return None


def _fetch_raw(url: str) -> tuple[int, str]:
    request = urllib.request.Request(url, headers={"User-Agent": "camp-tools"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read().decode(errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""


def core_component_outcome(component: str) -> tuple[str, str] | None:
    """How a new arrival's component relates to Moodle core, judged
    against the standard-components table (camp-tools#29, #25):

      None                          not core today — standard-until
                                    continuations and ordinary plugins
                                    flow unchanged
      ('core-component', detail)    standard on every tracked branch —
                                    bundled everywhere, nothing to review;
                                    the ledger record re-evaluates on the
                                    recheck window, so when a future core
                                    drops the plugin the reviewed
                                    check-standard-plugins refresh flips
                                    the table and the repo re-enters with
                                    no manual unblocking
      ('needs-review', detail)      standard only from some mid-window
                                    branch — the repo may be the canonical
                                    pre-integration upstream serving older
                                    Moodle versions, which is a human call
    """
    tracked = [name for _, name, _ in BRANCHES]
    standard = set(standardplugins.standard_branches(component))
    if tracked[-1] not in standard:
        return None
    if standard >= set(tracked):
        return ("core-component",
                f"{component} ships with every supported Moodle; bundled "
                f"components are not listed (camp-tools#29)")
    order = standardplugins.load()["branches"]
    since = min((b for b in standard if b in tracked), key=order.index)
    return ("needs-review",
            f"declares {component}, bundled with Moodle since {since}; may "
            f"list only as the canonical pre-integration source serving "
            f"older Moodle versions — human sign-off required (camp-tools#29)")


def _resolve_github_canonical(url: str, token: str | None) -> str | None:
    path = urllib.parse.urlparse(url).path.strip("/").removesuffix(".git")
    status, body, _ = _request(f"https://api.github.com/repos/{path}", token)
    if status != 200:
        return None
    return f"https://github.com/{json.loads(body)['full_name']}"


def directory_anchor_detail(component: str, source_url: str,
                            token: str | None = None,
                            resolve=None) -> str | None:
    """The needs-review reason when the old moodle.org directory mapped
    `component` to a different repository than the candidate's
    (camp-tools#30), else None. GitHub renames are tolerated: on a
    mismatch, one API look resolves the mapped repository's canonical
    current name before parking, so the mapped repository's own new home
    flows. When that look fails the arrival still parks — the gate exists
    because a mismatch here is exactly how copies displaced canonical
    repositories, and needs-review is a pause, not a verdict."""
    mapped = directorymap.directory_source(component)
    if not mapped or directorymap.same_repo(source_url, mapped):
        return None
    if "github.com/" in mapped:
        canonical = (resolve or _resolve_github_canonical)(mapped, token)
        if canonical and directorymap.same_repo(source_url, canonical):
            return None
    return (f"the old moodle.org directory published {mapped} for "
            f"{component}; listing a different repository needs the "
            f"repoint evidence standard first (camp-tools#30)")


def bundled_shadow_detail(index: Path, component: str, established: dict,
                          fetch=None) -> str | None:
    """The needs-review reason when a would-be member of an established
    family carries the same name as a subplugin its parent BUNDLES in the
    parent repository (camp-tools#16), else None. Bundled subplugins are
    invisible to the registry by construction (the scanner sees
    repositories, not subdirectories), so without this probe the arrival
    would list cleanly and then collide with the parent's copy at install
    time. Warn-only in spirit: any probe failure (unsupported host,
    unreachable parent, unparseable declaration) returns None and the
    listing proceeds — the check adds evidence, never a new way to fail."""
    fetch = fetch or _fetch_raw     # late-bound so tests can monkeypatch
    prefix, _, member = component.partition("_")
    record = established.get(prefix)
    if not record or not member:
        return None
    parent_component = record.get("parent") or ""
    parent_path = (index / "plugins" / parent_component.partition("_")[0]
                   / f"{parent_component}.yml")
    if not parent_path.exists():
        return None
    try:
        with open(parent_path) as f:
            parent_source = (yaml.safe_load(f) or {}).get("source") or ""
    except yaml.YAMLError:
        return None
    base = _raw_source_base(parent_source)
    if base is None:
        return None
    subdir = None
    for db_file in ("db/subplugins.json", "db/subplugins.php"):
        status, body = fetch(f"{base}/{db_file}")
        if status != 200:
            continue
        if db_file.endswith(".json"):
            try:
                doc = json.loads(body)
            except json.JSONDecodeError:
                return None
            # subplugintypes values are repo-relative; legacy plugintypes
            # values are moodle-tree paths — strip through the parent's
            # own directory segment
            rel = (doc.get("subplugintypes") or {}).get(prefix)
            tree = (doc.get("plugintypes") or {}).get(prefix)
        else:
            pairs = dict(_PHP_SUBPLUGINS_RE.findall(body))
            rel, tree = None, pairs.get(prefix)
        if rel is None and tree:
            parent_dir = parent_component.partition("_")[2] + "/"
            rel = tree.split(parent_dir, 1)[1] if parent_dir in tree else None
        subdir = rel
        break
    if not subdir:
        return None
    status, _body = fetch(f"{base}/{subdir}/{member}/version.php")
    if status != 200:
        return None
    return (f"declares {component} but {parent_component} bundles a "
            f"subplugin of the same name ({subdir}/{member} in the parent "
            f"repository); shadowing review required before listing "
            f"(camp-tools#16)")


def unknown_type_families(index_dir: str | Path) -> dict[str, list[tuple[str, dict]]]:
    """Ledger's unknown-type needs-review records grouped by type prefix:
    the establishment review queue. Prefixes that became known since their
    records were written (family established, or a new core type arrived
    with a table refresh) drop out here — their members relist via the
    recheck window without ledger surgery."""
    index = Path(index_dir)
    established = plugintypes.load_established(index)
    known = plugintypes.known_prefixes(established)
    families: dict[str, list[tuple[str, dict]]] = {}
    for repo, record in load_ledger(index).items():
        if (record.get("outcome") == "needs-review"
                and record.get("detail", "").startswith("unknown plugin type")
                and record.get("component")):
            prefix = record["component"].partition("_")[0]
            if prefix not in known:
                families.setdefault(prefix, []).append((repo, record))
    return {prefix: sorted(families[prefix]) for prefix in sorted(families)}


def _request(url: str, token, retries: int = 3,
             accept: str = "application/vnd.github+json") -> tuple[int, bytes, dict]:
    """`token` is a fixed string or an apptoken.AppTokenSource; the header
    value is resolved per request so a source can rotate underneath a
    multi-hour sweep, and a 401 against a source mints once and retries."""
    retried_auth = False
    for attempt in range(retries):
        bearer = apptoken.resolve(token)
        req = urllib.request.Request(url, headers={
            "User-Agent": USER_AGENT,
            "Accept": accept,
            **({"Authorization": f"Bearer {bearer}"} if bearer else {}),
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and not retried_auth and apptoken.invalidate(token):
                retried_auth = True
                continue
            return exc.code, exc.read(), dict(exc.headers)
        except (urllib.error.URLError, TimeoutError, OSError):
            # Network blip (DNS, connection reset, SSL/read timeout): retry a
            # few times with linear backoff, then report status 0 rather than
            # crashing the whole sweep.
            if attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
    return 0, b"", {}


def _search(query: str, limit: int, token: str | None, log,
            sort: str = "stars") -> tuple[list[Candidate], int]:
    """Returns (candidates, total_count). total_count is GitHub's reported
    match count for the query — used to decide whether the 1000-result cap
    is being hit and date-window sharding is needed."""
    candidates: list[Candidate] = []
    total = 0
    page = 1
    while len(candidates) < limit:
        per_page = min(100, limit - len(candidates))
        url = ("https://api.github.com/search/repositories?"
               + urllib.parse.urlencode({
                   "q": query, "sort": sort, "order": "desc",
                   "per_page": per_page, "page": page,
               }))
        status, body, headers = _request(url, token)
        if status == 403 and headers.get("X-RateLimit-Remaining") == "0":
            wait = max(0, int(headers.get("X-RateLimit-Reset", "0")) - int(time.time())) + 1
            log(f"  rate-limited; sleeping {wait}s")
            time.sleep(wait)
            continue
        if status != 200:
            log(f"  search failed (HTTP {status}): {body[:200]!r}")
            break
        payload = json.loads(body)
        total = payload.get("total_count", total)
        items = payload.get("items", [])
        if not items:
            break
        for repo in items:
            # Authenticated search returns private repos the token can
            # access; a public index must never list a non-public source.
            if repo.get("private") or repo.get("visibility", "public") != "public":
                continue
            candidates.append(Candidate(
                full_name=repo["full_name"],
                html_url=repo["html_url"],
                owner=repo["owner"]["login"],
                description=(repo.get("description") or "").strip(),
                license_spdx=(repo.get("license") or {}).get("spdx_id"),
                stars=repo.get("stargazers_count", 0),
                default_branch=repo.get("default_branch", "HEAD"),
                archived=repo.get("archived", False),
                pushed_at=repo.get("pushed_at"),
                forks=repo.get("forks_count", 0),
                open_issues=repo.get("open_issues_count", 0),
            ))
        page += 1
    return candidates[:limit], total


# GitHub caps search results at 1000 per query. When a query matches more,
# split its pushed-date range into windows each under the cap (recursive
# bisection), so every match is reachable by paginating the windows. Used
# for the largest frankenstyle prefixes (local_ ~2.2k, mod_/block_ ~1.5k).
SEARCH_RESULT_CAP = 1000
SHARD_TARGET = 900  # leave margin: counts drift between check and fetch
GITHUB_EPOCH = "2010-01-01"  # earliest plausible Moodle plugin on GitHub


def _date_windows(base_query: str, token: str | None, log,
                  target: int = SHARD_TARGET) -> list[str]:
    """Bisect base_query's pushed-date range until each window matches fewer
    than `target` repos; return the windowed query strings."""
    lo = datetime.date.fromisoformat(GITHUB_EPOCH)
    hi = datetime.date.today() + datetime.timedelta(days=1)
    windows: list[str] = []
    stack = [(lo, hi)]
    while stack:
        start, end = stack.pop()
        wq = f"{base_query} pushed:{start.isoformat()}..{end.isoformat()}"
        _, count = _search(wq, 1, token, log, sort="updated")
        if count < target or (end - start).days <= 1:
            if count > 0:
                windows.append(wq)
        else:
            mid = start + (end - start) // 2
            stack.append((start, mid))
            stack.append((mid, end))
    return sorted(windows)


def _fetch_component(candidate: Candidate, token: str | None,
                     log=lambda *_: None) -> tuple[str, str | None, str]:
    """Read version.php at the repo root and extract the component name.

    Returns (status, component, text): status is "ok", "missing" (file
    genuinely absent or unparseable — a recordable rejection), or "transient"
    (server error — must NOT be recorded as a rejection). Core rate-limit
    exhaustion (403/429 with a zero remaining-quota header) is NOT transient:
    the fetcher waits for the reset and retries, so a long sweep completes
    instead of mass-failing once quota runs out. The file text is returned so
    the caller can classify the license from the Moodle GPL header, which
    GitHub's detector misses when a plugin ships no LICENSE file (the common
    case). With a token, uses the authenticated contents API (5000/hr core
    quota); the anonymous raw host throttles hard.
    """
    # Branch names may contain characters urllib refuses to send raw (a
    # non-ASCII default branch crashes putrequest with UnicodeEncodeError),
    # so the ref is always percent-encoded.
    ref = urllib.parse.quote(candidate.default_branch, safe="")
    if token:
        url = (f"https://api.github.com/repos/{candidate.full_name}/contents/"
               f"version.php?ref={ref}")
    else:
        url = (f"https://raw.githubusercontent.com/{candidate.full_name}/"
               f"{ref}/version.php")
    headers_accept = {"Accept": "application/vnd.github.raw+json"} if token else {}

    def build_request():
        bearer = apptoken.resolve(token)
        return urllib.request.Request(url, headers={
            "User-Agent": USER_AGENT, **headers_accept,
            **({"Authorization": f"Bearer {bearer}"} if bearer else {}),
        })

    net_errors = 0
    retried_auth = False
    while True:
        try:
            with urllib.request.urlopen(build_request(), timeout=30) as response:
                body = response.read()
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return ("missing", None, "")
            if exc.code == 401 and not retried_auth and apptoken.invalidate(token):
                # an App source rotates and the fetch goes again; a fixed
                # token that went bad stays transient as before
                retried_auth = True
                continue
            if exc.code in (403, 429) and exc.headers.get("X-RateLimit-Remaining") == "0":
                reset = int(exc.headers.get("X-RateLimit-Reset", "0"))
                wait = min(max(0, reset - int(time.time())) + 1, 3600)
                log(f"  core quota exhausted; waiting {wait}s for reset")
                time.sleep(wait)
                continue
            if exc.code == 429:  # secondary rate limit, no reset header
                wait = int(exc.headers.get("Retry-After", "30")) + 1
                log(f"  secondary rate limit; waiting {wait}s")
                time.sleep(wait)
                continue
            return ("transient", None, "")
        except (urllib.error.URLError, TimeoutError, OSError):
            # Network blip (DNS, reset, SSL/read timeout): retry a few times
            # before giving up as transient — never crash the sweep.
            net_errors += 1
            if net_errors >= 3:
                return ("transient", None, "")
            time.sleep(2 * net_errors)
    text = body.decode(errors="replace")
    match = COMPONENT_RE.search(text)
    return ("ok", match.group(1), text) if match else ("missing", None, text)


def _is_gpl(spdx: str | None) -> bool:
    return bool(spdx) and (spdx.startswith(GPL_PREFIXES))


def _is_acceptable_license(spdx: str | None) -> bool:
    return _is_gpl(spdx) or (spdx in COMPATIBLE_LICENSES)


# Distinctive phrases from canonical license texts, for repos whose license
# file GitHub cannot fingerprint (NOASSERTION) — usually because of an added
# preamble, reflowed text, or a copyright header. Order matters: more
# specific variants (AGPL/LESSER, version numbers, BSD-3's extra clause)
# must precede the generic ones. First match wins.
LICENSE_TEXT_PATTERNS = [
    ("AGPL-3.0", ["gnu affero general public license"]),
    ("LGPL-3.0", ["gnu lesser general public license", "version 3"]),
    ("LGPL-2.1", ["gnu lesser general public license", "version 2.1"]),
    ("GPL-3.0", ["gnu general public license", "version 3"]),
    ("GPL-2.0", ["gnu general public license", "version 2"]),
    ("Apache-2.0", ["apache license", "version 2.0"]),
    ("MIT", ["permission is hereby granted, free of charge"]),
    ("BSD-3-Clause", ["redistribution and use in source and binary forms",
                      "neither the name"]),
    ("BSD-2-Clause", ["redistribution and use in source and binary forms"]),
]


def classify_license_text(text: str) -> str | None:
    """Best-effort SPDX id from a license file's text, None if unrecognized."""
    normalized = " ".join(text.lower().split())
    for spdx, phrases in LICENSE_TEXT_PATTERNS:
        if all(phrase in normalized for phrase in phrases):
            return spdx
    return None


def name_mismatch_detail(component: str) -> str:
    """The ledger detail for a rejected name mismatch: what the author does
    about it (camp-tools#60). A rename is one click on GitHub and keeps the
    old URL redirecting; the next sweep sees the new name as a fresh
    candidate. The seed request is the human sign-off RFC §8 keeps."""
    short = component.partition("_")[2]
    return (f"declares {component} but the repository name does not carry it; "
            f"rename the repository to include '{component}' or '{short}', "
            f"or file a seed request for human sign-off (RFC §8, camp-tools#60)")


def _name_matches_component(full_name: str, component: str) -> bool:
    """Weak-canonicality check (RFC §8): auto-listing requires the repository
    name to plausibly correspond to the component it declares. Repos that
    fail (e.g. a repo named WORDPRESS-02-x declaring mod_y) are rejected as
    name-mismatch, like any other gate, with the fix in the detail; a seed
    request lifts the gate for one targeted run (camp-tools#60)."""
    repo_name = re.sub(r"[-_.]", "", full_name.split("/", 1)[1].lower())
    short_name = re.sub(r"[-_.]", "", component.partition("_")[2])
    full = re.sub(r"[-_.]", "", component)
    return short_name in repo_name or full in repo_name


# --- component-name collisions -----------------------------------------------
# A candidate whose component is already listed is one of three things: the
# listed repository itself seen again ("exists"), a detached copy that shares
# git history with it ("copy"; GitHub-flagged forks never get here because
# the search queries exclude them), or a genuinely independent plugin that
# picked the same name ("name-collision", handled case by case at claim time
# per NAMESPACE.md in camp-docs). A copy whose history was squashed or
# re-initialized classifies as name-collision; that errs toward human
# attention, which is the safe direction.


def _normalize_repo_url(url: str) -> str:
    tail = url.strip().lower().split("://")[-1]
    return tail.rstrip("/").removesuffix(".git")


def _repo_host_path(url: str) -> tuple[str, str] | None:
    host, _, path = _normalize_repo_url(url).partition("/")
    if not path or "." not in host:
        return None
    return host, path


def _listing_source(index_dir: str | Path, component: str) -> str | None:
    path = (Path(index_dir) / "plugins" / component.partition("_")[0]
            / f"{component}.yml")
    if not path.exists():
        return None
    with open(path) as f:
        entry = yaml.safe_load(f) or {}
    return entry.get("source")


def _root_commit(host: str, path: str, token: str | None) -> str | None:
    """The oldest commit SHA reachable from the default branch, via the
    commits API's last page. None when it can't be determined."""
    if host == "github.com":
        url = f"https://api.github.com/repos/{path}/commits?per_page=1"
        status, body, headers = _request(url, token)
        if status != 200:
            return None
        link = headers.get("Link") or headers.get("link") or ""
        last = re.search(r'<([^>]+)>;\s*rel="last"', link)
        if last:
            status, body, _ = _request(last.group(1), token)
            if status != 200:
                return None
        commits = json.loads(body)
        return commits[0].get("sha") if commits else None
    if "gitlab" in host:
        encoded = urllib.parse.quote(path, safe="")
        url = f"https://{host}/api/v4/projects/{encoded}/repository/commits?per_page=1"
        status, body, headers = _gitlab_request(url, None)
        if status != 200:
            return None
        pages = headers.get("x-total-pages") or headers.get("X-Total-Pages")
        if pages and pages != "1":
            status, body, _ = _gitlab_request(f"{url}&page={pages}", None)
            if status != 200:
                return None
        commits = json.loads(body)
        return commits[0].get("id") if commits else None
    return None


def _has_commit(host: str, path: str, sha: str, token: str | None) -> bool | None:
    """Whether the repository contains the commit. None = undetermined."""
    if host == "github.com":
        status, _, _ = _request(
            f"https://api.github.com/repos/{path}/commits/{sha}", token)
    elif "gitlab" in host:
        encoded = urllib.parse.quote(path, safe="")
        status, _, _ = _gitlab_request(
            f"https://{host}/api/v4/projects/{encoded}/repository/commits/{sha}",
            None)
    else:
        return None
    if status == 200:
        return True
    if status in (404, 422):
        return False
    return None


def _shares_history(candidate_url: str, listed_url: str,
                    token: str | None) -> bool | None:
    """Whether the candidate's root commit is reachable in the listed
    repository. The root is the right commit to probe: a copy diverges at
    the tip but keeps its origin, whichever repository came first."""
    cand = _repo_host_path(candidate_url)
    listed = _repo_host_path(listed_url)
    if not cand or not listed:
        return None
    sha = _root_commit(*cand, token)
    if not sha:
        return None
    return _has_commit(listed[0], listed[1], sha, token)


def classify_existing(index_dir: str | Path, candidate_url: str,
                      component: str, gh_token: str | None) -> tuple[str, str]:
    """(outcome, detail) for a candidate whose component is already listed.
    gh_token is a GitHub token; GitLab endpoints are probed unauthenticated."""
    source = _listing_source(index_dir, component)
    if not source or _normalize_repo_url(source) == _normalize_repo_url(candidate_url):
        return ("exists",
                f"component {component} already registered (first-come, RFC §8)")
    shared = _shares_history(candidate_url, source, gh_token)
    if shared:
        return ("copy",
                f"shares git history with {source}, which holds component {component}")
    probe = "" if shared is False else "; history probe inconclusive"
    return ("name-collision",
            f"independent repository declaring {component}, held by "
            f"{source}{probe}; see NAMESPACE.md")


def _metrics_dict(*, updated: str | None, stars: int, forks: int,
                  open_issues: int, archived: bool, checked: str,
                  latest_release: dict | None = None,
                  latest_tag: dict | None = None) -> dict:
    """Ordered upstream-activity metrics block (schema `metrics`). `updated`
    is omitted when the platform gave no timestamp; `checked` is always set so
    consumers can judge freshness."""
    metrics: dict = {}
    if updated:
        metrics["updated"] = updated
    metrics["stars"] = stars
    metrics["forks"] = forks
    metrics["open-issues"] = open_issues
    metrics["archived"] = archived
    if latest_release:
        metrics["latest-release"] = latest_release
    if latest_tag:
        metrics["latest-tag"] = latest_tag
    metrics["checked"] = checked
    return metrics


def _graphql(query: str, variables: dict, token) -> dict | None:
    """One GitHub GraphQL call; the parsed `data` object, or None on any
    failure (auth, network, errors in the response). GraphQL needs a
    token, so callers pass None through and get None back."""
    bearer = apptoken.resolve(token)
    if not bearer:
        return None
    body = json.dumps({"query": query, "variables": variables}).encode()
    req = urllib.request.Request(
        "https://api.github.com/graphql", data=body, method="POST",
        headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                 "Content-Type": "application/json",
                 "Authorization": f"Bearer {bearer}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            doc = json.loads(resp.read())
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    if doc.get("errors") or not isinstance(doc.get("data"), dict):
        return None
    return doc["data"]


_NEWEST_TAG_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    refs(refPrefix: "refs/tags/", first: 5,
         orderBy: {field: TAG_COMMIT_DATE, direction: DESC}) {
      nodes {
        name
        target {
          ... on Commit { committedDate }
          ... on Tag { target { ... on Commit { committedDate } } }
        }
      }
    }
  }
}
"""


def _fetch_latest_tag(path: str, token) -> dict | None:
    """The newest tag on a github.com repository by commit date (tag + date),
    or None (camp-tools#59). Tags are a different thing from GitHub
    Releases: many maintainers only tag, and a Release can be years behind
    the tags. REST /tags carries no dates and no useful order; one GraphQL
    query returns the newest directly, lightweight or annotated."""
    owner, _, name = path.partition("/")
    if not owner or not name or "/" in name:
        return None
    data = _graphql(_NEWEST_TAG_QUERY, {"owner": owner, "name": name}, token)
    try:
        nodes = data["repository"]["refs"]["nodes"]
    except (TypeError, KeyError):
        return None
    # The newest tag that names a version: moving convenience tags such as
    # `phar-latest` or `stable` carry no digit and are not a release
    # (live-caught on moosh). Five newest is enough headroom.
    for node in nodes or []:
        tag = (node or {}).get("name") or ""
        if not any(ch.isdigit() for ch in tag):
            continue
        target = node.get("target") or {}
        date = target.get("committedDate") or (target.get("target") or {}).get("committedDate")
        out = {"tag": tag}
        if date:
            out["date"] = date
        return out
    return None


def _fetch_latest_release(host: str, path: str, token: str | None) -> dict | None:
    """Upstream's newest formal release (tag + date), or None. Tags-only
    repositories show nothing here by design; on GitHub the newest tag is
    recorded separately by _fetch_latest_tag (camp-tools#59)."""
    if host == "github.com":
        status, body, _ = _request(
            f"https://api.github.com/repos/{path}/releases/latest", token)
        if status != 200:
            return None
        rel = json.loads(body)
        tag = rel.get("tag_name")
        if not tag:
            return None
        out = {"tag": tag}
        if rel.get("published_at"):
            out["date"] = rel["published_at"]
        return out
    if "gitlab" in host:
        api = (f"https://{host}/api/v4/projects/"
               f"{urllib.parse.quote(path, safe='')}/releases?per_page=1")
        status, body, _ = _request(api, None)
        if status != 200:
            return None
        rels = json.loads(body)
        if not rels:
            return None
        out = {"tag": rels[0].get("tag_name", "")}
        if not out["tag"]:
            return None
        if rels[0].get("released_at"):
            out["date"] = rels[0]["released_at"]
        return out
    return None


def _fetch_openvsx_release(ref: str, token: str | None = None) -> dict | None:
    """Latest published version of a VS Code extension from the Open VSX
    registry (public API; mirrors the VS Code Marketplace versions), or
    None. `ref` is "namespace/name". The returned url points at the
    extension's public listing — off-repo channels have no
    /releases/latest to derive."""
    namespace, _, name = ref.partition("/")
    if not namespace or not name or "/" in name:
        return None
    # Plain JSON accept: Open VSX 406es the GitHub media type _request
    # sends by default (live-caught).
    status, body, _ = _request(
        f"https://open-vsx.org/api/{namespace}/{name}", None,
        accept="application/json")
    if status != 200:
        return None
    doc = json.loads(body)
    version = doc.get("version")
    if not version:
        return None
    out = {"tag": str(version),
           "url": f"https://open-vsx.org/extension/{namespace}/{name}"}
    if doc.get("timestamp"):
        out["date"] = doc["timestamp"]
    return out


# Release-channel adapters for utilities (camp-docs#4). The scheme set
# IS the admission fence: a utility qualifies only when its canonical
# distribution channel is a source host enrich already monitors or a
# scheme listed here — extending this table is the deliberate registry
# act that widens the fence.
RELEASE_CHANNELS = {
    "openvsx": _fetch_openvsx_release,
}


def fetch_channel_release(channel: str, token: str | None = None) -> dict | None:
    """Latest release from a declared release channel ("scheme:ref"),
    or None. Unknown schemes and malformed refs return None — a stale
    row over invented data; admission should have refused the entry."""
    scheme, sep, ref = channel.partition(":")
    if not sep or not ref:
        return None
    fetcher = RELEASE_CHANNELS.get(scheme)
    return fetcher(ref, token) if fetcher else None


def _entry_for(candidate: Candidate, component: str, today: str,
               version_text: str = "") -> dict:
    maintainer = {("gitlab" if candidate.platform == "gitlab" else "github"): candidate.owner}
    entry: dict = {
        "component": component,
        "source": candidate.html_url,
        "maintainers": [maintainer],
        "tier": 0,
        "status": "active",
        "discovered": today,
        "releases": [],
    }
    if candidate.license_spdx:
        entry["license"] = candidate.license_spdx
    if candidate.description:
        entry["summary"] = candidate.description[:300]
    # Observed from the same version.php fetch that yielded the component
    # name; Tier 0 has no release ledger, so the declaration is recorded at
    # the entry level from the default branch (camp-tools#20).
    dependencies = versionphp.parse_dependencies(version_text)
    if dependencies:
        entry["dependencies"] = dependencies
    entry["metrics"] = _metrics_dict(
        updated=candidate.pushed_at, stars=candidate.stars, forks=candidate.forks,
        open_issues=candidate.open_issues, archived=candidate.archived, checked=today,
    )
    return entry


# --- metric enrichment (backfill/refresh) -----------------------------------
# Discovered entries carry no activity signals until this pass fetches them
# from the source platform. Metrics are advisory (they rank verification work),
# so a repo that has gone 404 or a transient error simply leaves the entry
# unenriched rather than failing the run.

def _detect_ci(source: str, token: str | None) -> str | None:
    """'moodle-plugin-ci' when the repository's own CI references it
    (camp-tools#4): workflow files on GitHub, .gitlab-ci.yml on GitLab.
    An observed fact about the repository, not an author claim and not a
    registry assertion about results. None on any error or absence —
    never guessed. Fetched only for tier 1+ entries (the enrich sweep
    over the full tier-0 catalog would double its API budget for a
    signal nobody reads there)."""
    parsed = urllib.parse.urlparse(source)
    host = parsed.netloc
    path = parsed.path.strip("/").removesuffix(".git")
    try:
        if host == "github.com":
            status, body, _ = _request(
                f"https://api.github.com/repos/{path}/contents/.github/workflows",
                token)
            if status != 200:
                return None
            listing = json.loads(body)
            for item in listing if isinstance(listing, list) else []:
                if not item.get("name", "").endswith((".yml", ".yaml")):
                    continue
                url = item.get("download_url")
                if not url:
                    continue
                fstatus, fbody, _ = _request(url, token)
                text = fbody.decode(errors="replace") \
                    if isinstance(fbody, bytes) else str(fbody)
                if fstatus == 200 and "moodle-plugin-ci" in text:
                    return "moodle-plugin-ci"
        elif "gitlab" in host:
            project = urllib.parse.quote(path, safe="")
            fstatus, fbody, _ = _request(
                f"https://gitlab.com/api/v4/projects/{project}"
                f"/repository/files/.gitlab-ci.yml/raw", None)
            text = fbody.decode(errors="replace") \
                if isinstance(fbody, bytes) else str(fbody)
            if fstatus == 200 and "moodle-plugin-ci" in text:
                return "moodle-plugin-ci"
    except Exception:
        return None
    return None


def _fetch_metrics(source: str, token: str | None, checked: str,
                   log) -> tuple[str, dict | None, str | None]:
    """Fetch upstream metrics for one source repo. Returns
    (status, metrics, canonical) where status is 'ok' (metrics populated),
    'gone' (404 — repo removed), 'unsupported' (a host the registry has no
    API client for; permanent until the source changes), or 'error'
    (transient — retry later). `canonical` is the repo's canonical URL when it differs
    from `source` — GitHub 301s renamed repos forever, so without this
    check a migration is invisible (it hid logstore_xapi's move for
    months)."""
    parsed = urllib.parse.urlparse(source)
    host = parsed.netloc
    path = parsed.path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]

    if host == "github.com":
        url = f"https://api.github.com/repos/{path}"
        status, body, headers = _request(url, token)
        if status == 403 and headers.get("X-RateLimit-Remaining") == "0":
            wait = max(0, int(headers.get("X-RateLimit-Reset", "0")) - int(time.time())) + 1
            log(f"  rate-limited; sleeping {wait}s")
            time.sleep(wait)
            status, body, headers = _request(url, token)
        if status == 404:
            return "gone", None, None
        if status != 200:
            log(f"  {path}: GitHub HTTP {status}")
            return "error", None, None
        repo = json.loads(body)
        canonical = None
        full_name = repo.get("full_name") or ""
        if full_name and full_name.lower() != path.lower():
            canonical = f"https://github.com/{full_name}"
        return "ok", _metrics_dict(
            updated=repo.get("pushed_at"), stars=repo.get("stargazers_count", 0),
            forks=repo.get("forks_count", 0), open_issues=repo.get("open_issues_count", 0),
            archived=repo.get("archived", False), checked=checked,
            latest_release=_fetch_latest_release("github.com", path, token),
            latest_tag=_fetch_latest_tag(path, token),
        ), canonical

    if "gitlab" in host:
        api = (f"{parsed.scheme}://{host}/api/v4/projects/"
               f"{urllib.parse.quote(path, safe='')}")
        status, body, _ = _request(api, None)
        if status == 404:
            return "gone", None, None
        if status != 200:
            log(f"  {path}: GitLab HTTP {status}")
            return "error", None, None
        proj = json.loads(body)
        return "ok", _metrics_dict(
            updated=proj.get("last_activity_at"), stars=proj.get("star_count", 0),
            forks=proj.get("forks_count", 0), open_issues=proj.get("open_issues_count", 0),
            archived=proj.get("archived", False), checked=checked,
            latest_release=_fetch_latest_release(host, path, None),
        ), None

    log(f"  {source}: unsupported host, skipped")
    return "unsupported", None, None


def _maintainer_for_source(source: str) -> dict | None:
    """The maintainer discovery records for a source (`_entry_for`): the
    GitHub owner, or the gitlab.com namespace path. None for hosts the
    schema has no handle for (Bitbucket, self-hosted GitLab)."""
    parsed = urllib.parse.urlparse(source)
    path = parsed.path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if "/" not in path:
        return None
    if parsed.netloc == "github.com":
        return {"github": path.split("/", 1)[0]}
    if parsed.netloc == "gitlab.com":
        return {"gitlab": path.rsplit("/", 1)[0]}
    return None


def _sync_tier0_maintainer(entry: dict, log=print) -> bool:
    """After a tier 0 entry's `source` moved, point `maintainers` at the
    new owner, as discovery would have (camp-tools#85). A list that
    already names the owner is left alone, as are claimed entries (their
    maintainers are the maintainer's own) and hosts without a schema
    handle. Returns True when it changed the entry."""
    if entry.get("tier", 0) != 0:
        return False
    new = _maintainer_for_source(entry.get("source", ""))
    if not new:
        return False
    (key, owner), = new.items()
    have = {str(m.get(key, "")).lower() for m in entry.get("maintainers") or []}
    if owner.lower() in have:
        return False
    old = ", ".join(str(m.get("github") or m.get("gitlab") or m.get("name") or "?")
                    for m in entry.get("maintainers") or [])
    entry["maintainers"] = [new]
    log(f"  {entry.get('component', '?')}: maintainers {old or '-'} -> {owner}")
    return True


def _fetch_description(source: str, token: str | None) -> str | None:
    """The source repository's own description (GitHub or gitlab.com),
    '' when it has none, None when the fetch failed or the host is not
    supported."""
    parsed = urllib.parse.urlparse(source)
    path = parsed.path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if parsed.netloc == "github.com":
        status, body, _ = _request(f"https://api.github.com/repos/{path}", token)
    elif parsed.netloc == "gitlab.com":
        status, body, _ = _request("https://gitlab.com/api/v4/projects/"
                                   + urllib.parse.quote(path, safe=""), None)
    else:
        return None
    if status != 200:
        return None
    try:
        return (json.loads(body).get("description") or "").strip()
    except ValueError:
        return None


def _fetch_repo_id(source: str, token: str | None, log=print) -> tuple[str, int | None]:
    """Fetch the source platform's permanent numeric repository id
    (GitHub repository id / GitLab project id). Returns ('ok', id),
    ('gone', None) on 404, or ('error', None). The id is the identity
    anchor for OIDC trusted publishing (camp-index#66): unlike the
    path, it survives renames and ownership transfers."""
    parsed = urllib.parse.urlparse(source)
    host = parsed.netloc
    path = parsed.path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if host == "github.com":
        status, body, _ = _request(f"https://api.github.com/repos/{path}", token)
    elif "gitlab" in host:
        api = (f"{parsed.scheme}://{host}/api/v4/projects/"
               f"{urllib.parse.quote(path, safe='')}")
        status, body, _ = _request(api, None)
    else:
        log(f"  {source}: unsupported host for repo id")
        return "error", None
    if status == 404:
        return "gone", None
    if status != 200:
        log(f"  {path}: HTTP {status} fetching repo id")
        return "error", None
    repo_id = json.loads(body).get("id")
    if not isinstance(repo_id, int):
        return "error", None
    return "ok", repo_id


def _with_repo_id(entry: dict, repo_id: int) -> dict:
    """Entry with source-repo-id set, placed directly after source so the
    anchor reads next to the path it anchors."""
    entry = dict(entry)
    entry.pop("source-repo-id", None)
    rebuilt: dict = {}
    for key, value in entry.items():
        rebuilt[key] = value
        if key == "source":
            rebuilt["source-repo-id"] = repo_id
    if "source-repo-id" not in rebuilt:
        rebuilt["source-repo-id"] = repo_id
    return rebuilt


def fill_repo_ids(index_dir: str | Path, components: list[str] | None = None,
                  token: str | None = None, log=print) -> list[str]:
    """Record claimed entries' permanent numeric source repository id as
    `source-repo-id`, the OIDC trusted-publishing identity anchor
    (camp-index#66). With no components: sweep every Tier 1+ entry still
    missing the field (the one-time backfill). With components:
    re-resolve and overwrite (the source-repoint case — run alongside
    refresh-metrics, which also keeps the id current). Tier 0 entries
    are refused: discovery carries no ownership assertion to anchor.
    Returns the components that failed."""
    token = token or os.environ.get("GITHUB_TOKEN")
    index = Path(index_dir)
    failed: list[str] = []
    if components:
        targets = list(components)
        overwrite = True
    else:
        targets = []
        overwrite = False
        for path in sorted(index.glob("plugins/*/*.yml")):
            with open(path) as f:
                entry = yaml.safe_load(f) or {}
            if entry.get("tier", 0) >= 1 and "source-repo-id" not in entry:
                targets.append(entry["component"])
    for component in targets:
        # A name with no underscore can only be a utility slug
        # (camp-docs#4): utilities are admitted deliberately, so the
        # anchor is always recordable — no tier gate applies.
        is_utility = "_" not in component
        if is_utility:
            path = index / "utilities" / f"{component}.yml"
        else:
            path = (index / "plugins" / component.partition("_")[0]
                    / f"{component}.yml")
        if not path.exists():
            log(f"  ! {component}: no listing file")
            failed.append(component)
            continue
        with open(path) as f:
            entry = yaml.safe_load(f) or {}
        if not is_utility and entry.get("tier", 0) < 1:
            log(f"  ! {component}: tier 0 (unclaimed); nothing to anchor")
            failed.append(component)
            continue
        if not overwrite and "source-repo-id" in entry:
            continue
        status, repo_id = _fetch_repo_id(entry.get("source", ""), token, log)
        if status != "ok":
            log(f"  ! {component}: repo id fetch failed ({status})")
            failed.append(component)
            continue
        metricsfile.save_entry(index, path, _with_repo_id(entry, repo_id))
        log(f"  {component}: source-repo-id {repo_id} ({entry['source']})")
    return failed


_BADGE_LINE = re.compile(r"^\[?!\[")          # image or linked-image (badge) line
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")  # [text](url) -> text


_META_LINE = re.compile(r"^[A-Za-z][\w.-]*(?: [\w.-]+){0,2}:\s")  # "Name: ...", "Plugin version: ..."
_COPYRIGHT_LINE = re.compile(r"^(copyright\b|\(c\)|©)", re.I)


def _summary_from_readme(text: str, names: tuple[str, ...] = ()) -> str | None:
    """Best-effort one-line summary from a README: the first prose line,
    skipping the title (ATX or setext), badges, images, raw HTML, rules,
    quotes, tables, `Key: value` metadata, copyright lines and lines that
    are only the repository or component name (`names`; compared with
    '-', '_' and spaces ignored). Heuristic and plain-text only (markdown
    emphasis/links stripped). camp-tools#86."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    squash = lambda s: re.sub(r"[-_\s]+", "", s).lower()  # noqa: E731
    skip_names = {squash(n) for n in names if n}
    lines = text.splitlines()
    in_fence = False
    for i, raw in enumerate(lines):
        line = raw.strip()
        if line.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence or not line:
            continue
        nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
        if nxt and set(nxt) <= set("=-") and len(nxt) >= 2:  # setext heading
            continue
        if line[0] in "#>|":                       # heading, quote, table row
            continue
        if line.startswith("<") or _BADGE_LINE.match(line):  # HTML / badge / image
            continue
        if set(line) <= set("-=*_ "):              # horizontal rule / setext underline
            continue
        line = _MD_LINK.sub(r"\1", line)           # unwrap links to their text
        line = re.sub(r"^[-*+]\s+", "", line)       # drop a leading list marker
        if _META_LINE.match(line) or _COPYRIGHT_LINE.match(line):
            continue
        if squash(re.sub(r"[*`]+", "", line)) in skip_names:  # bare repo/component name
            continue
        if len(re.sub(r"[*_`]+", "", line).strip()) < 12:
            continue
        # A hard-wrapped paragraph continues on the following plain lines;
        # join them so the summary does not stop mid-sentence.
        for cont in lines[i + 1:]:
            cont = cont.strip()
            if not cont or cont[0] in "#>|<-*+=`" or re.match(r"\d+\.\s", cont):
                break
            line = line + " " + _MD_LINK.sub(r"\1", cont)
        line = re.sub(r"[*_`]+", "", line).strip()  # strip emphasis / code ticks
        if len(line) > 300:                         # end on a sentence when it can
            cut = line[:300].rfind(". ")
            line = line[:cut + 1] if cut >= 40 else line[:300]
        return line
    return None


def _fetch_readme_summary(source: str, token: str | None, log,
                          component: str = "") -> str | None:
    """Fetch a repo's README and derive a one-line summary. GitHub-only for now
    (GitLab has no comparable single-call raw-README endpoint by path)."""
    parsed = urllib.parse.urlparse(source)
    if parsed.netloc != "github.com":
        return None
    path = parsed.path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    url = f"https://api.github.com/repos/{path}/readme"
    status, body, headers = _request(url, token)
    if status == 403 and headers.get("X-RateLimit-Remaining") == "0":
        wait = max(0, int(headers.get("X-RateLimit-Reset", "0")) - int(time.time())) + 1
        log(f"  rate-limited; sleeping {wait}s")
        time.sleep(wait)
        status, body, headers = _request(url, token)
    if status != 200:
        return None
    import base64
    try:
        content = json.loads(body).get("content", "")
        text = base64.b64decode(content).decode(errors="replace")
    except (ValueError, TypeError):
        return None
    return _summary_from_readme(text, (path.rsplit("/", 1)[-1], component))


def _fetch_version_php_text(source: str, token: str | None) -> str | None:
    """version.php text from the default branch of a source repo, or None
    when it cannot be observed (missing file, unsupported host, transient
    error). GitHub's contents API defaults to the default branch when no ref
    is given; GitLab's raw-file endpoint accepts ref=HEAD."""
    parsed = urllib.parse.urlparse(source)
    host = parsed.netloc
    path = parsed.path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if host == "github.com":
        status, body, _ = _request(
            f"https://api.github.com/repos/{path}/contents/version.php",
            token, accept="application/vnd.github.raw+json")
    elif "gitlab" in host:
        encoded = urllib.parse.quote(path, safe="")
        status, body, _ = _request(
            f"https://{host}/api/v4/projects/{encoded}/repository/files/"
            f"version.php/raw?ref=HEAD", None)
    else:
        return None
    return body.decode(errors="replace") if status == 200 else None


def enrich(index_dir: str | Path, token: str | None = None, limit: int | None = None,
           force: bool = False, readme: bool = True,
           stale_days: int | None = None, log=print) -> dict:
    """Backfill/refresh entries with upstream `metrics` and, for discovered
    (Tier 0) entries whose source repo set no description, a one-line
    `summary` derived from its README.

    On the same refresh cycle, entries whose newest release does not carry a
    `dependencies` record get an entry-level observation of
    $plugin->dependencies from the default branch (camp-tools#20): the
    backfill path for listings that predate the field, kept current — and
    removed again — as the declaration changes upstream. Entries whose
    ledger already records dependencies at the pinned commit skip the extra
    fetch; the release record is the authoritative form.

    Metrics are advisory activity signals and refresh at every tier —
    claiming a plugin shouldn't freeze its liveness data. Summary scraping
    stays Tier 0 only: from Tier 1 up the summary is on its way to being
    replaced by the author's own .camp/listing.yml, so enrich never
    overwrites what an author (or the registry) set.

    Selection is stalest-first (camp-index#317): every entry needing a
    refresh is ordered by `metrics.checked` (never checked sorts first),
    then by path, and `limit` caps how many repos are contacted. Taking the
    first N stale entries in path order instead let the cursor snap back to
    the top of the alphabet every `stale_days`, so the second half of the
    catalog was never refreshed. Two things keep the queue moving: the
    README summary attempt rides an entry's metrics cycle rather than
    running on its own every day, and entries whose repo is gone or on an
    unsupported host get `checked` stamped so they rotate like the rest
    instead of holding the head of the queue.

    An interrupted run resumes cleanly: what it refreshed is now the
    freshest, so the next run continues where it stopped."""
    token = token or os.environ.get("GITHUB_TOKEN")
    today = datetime.date.today().isoformat()
    stats = {"metrics": 0, "summary": 0, "dependencies": 0, "skipped": 0,
             "gone": 0, "unsupported": 0, "error": 0, "renamed": 0,
             "flagged-renames": 0}
    stale_before = ((datetime.date.today() - datetime.timedelta(days=stale_days))
                    .isoformat() if stale_days is not None else None)

    candidates: list[tuple[str, Path]] = []
    for path in sorted((Path(index_dir) / "plugins").glob("*/*.yml")):
        with open(path) as f:
            entry = metricsfile.attach(index_dir, yaml.safe_load(f))
        if entry.get("status", "active") == "delisted":
            continue
        metrics_checked = (entry.get("metrics") or {}).get("checked", "")
        is_stale = stale_before is not None and (
            not metrics_checked or metrics_checked < stale_before)
        if force or is_stale or not entry.get("metrics"):
            candidates.append((metrics_checked or "", path))
        else:
            stats["skipped"] += 1
    candidates.sort()
    if limit is not None:
        candidates = candidates[:limit]

    for _, path in candidates:
        with open(path) as f:
            entry = metricsfile.attach(index_dir, yaml.safe_load(f))
        changed = False

        status, metrics, canonical = _fetch_metrics(
            entry["source"], token, today, log)
        if status == "ok":
            entry["metrics"] = metrics
            if entry.get("tier", 0) >= 1:
                ci = _detect_ci(entry["source"], token)
                if ci:
                    entry["metrics"]["ci"] = ci
            stats["metrics"] += 1
            changed = True
            if canonical:
                # The repo moved; GitHub redirects the old name forever,
                # so only this check ever notices. Scanner-owned entries
                # are auto-canonicalized; claimed entries belong to their
                # maintainer — record and flag, never rewrite.
                if entry.get("tier", 0) == 0:
                    log(f"  renamed: {entry['source']} -> {canonical} "
                        "(tier 0, source updated)")
                    entry["source"] = canonical
                    _sync_tier0_maintainer(entry, log)
                    stats["renamed"] += 1
                else:
                    log(f"  RENAMED (tier {entry.get('tier')}): "
                        f"{entry['source']} -> {canonical} — flagged in "
                        "metrics; maintainer/registry should update source")
                    entry["metrics"]["renamed-to"] = canonical
                    stats["flagged-renames"] += 1
        elif status in ("gone", "unsupported"):
            # Terminal for this cycle: nothing to fetch, but record that we
            # looked, or the entry stays the stalest forever and takes a
            # slot from every run. Existing metrics are kept as-is.
            stats[status] += 1
            log(f"  {status}: {entry['source']}")
            entry.setdefault("metrics", {})["checked"] = today
            metricsfile.save_entry(index_dir, path, entry)
            continue
        else:
            stats["error"] += 1
            continue

        # README summary is a fallback only when the repo gave no description,
        # only for GitHub sources (see _fetch_readme_summary), and only at
        # Tier 0 — never overwrite a claimed entry's summary. Attempted once
        # per metrics cycle: a README that yields nothing today will not
        # yield anything tomorrow either, and a daily retry starved the
        # refresh budget.
        if (readme and entry.get("tier", 0) == 0
                and "github.com" in entry.get("source", "")
                and (force or not (entry.get("summary") or "").strip())):
            summary = _fetch_readme_summary(entry["source"], token, log,
                                            entry.get("component", ""))
            if summary:
                entry["summary"] = summary
                stats["summary"] += 1
                changed = True

        # Dependency observation rides the metrics cycle so it stays as
        # current as the liveness data. The ledger's pinned record is
        # authoritative when the newest release carries one; otherwise
        # observe the default branch, setting or clearing the entry-level
        # field to match what version.php declares today.
        releases = entry.get("releases") or []
        newest = (max(releases, key=lambda r: r.get("moodle-version", 0))
                  if releases else None)
        if newest is None or "dependencies" not in newest:
            text = _fetch_version_php_text(entry["source"], token)
            if text is not None:
                observed = versionphp.parse_dependencies(text)
                if observed and entry.get("dependencies") != observed:
                    entry["dependencies"] = observed
                    stats["dependencies"] += 1
                    changed = True
                elif not observed and "dependencies" in entry:
                    del entry["dependencies"]
                    stats["dependencies"] += 1
                    changed = True

        if changed:
            metricsfile.save_entry(index_dir, path, entry)
            if (stats["metrics"] + stats["summary"]) % 250 == 0:
                log(f"  … {stats['metrics']} metrics, {stats['summary']} summaries")

    log(f"enriched: {stats['metrics']} metrics, {stats['summary']} summaries, "
        f"{stats['dependencies']} dependency observations; "
        f"skipped {stats['skipped']}, gone {stats['gone']}, "
        f"unsupported {stats['unsupported']}, errors {stats['error']}; "
        f"{stats['renamed']} renames fixed, {stats['flagged-renames']} flagged")
    # Utilities ride the same daily cycle (camp-docs#4); absent tree = no-op.
    if (Path(index_dir) / "utilities").is_dir():
        stats["utilities"] = enrich_utilities(index_dir, token, log=log)["metrics"]
    return stats


def enrich_utilities(index_dir: str | Path, token: str | None = None,
                     log=print) -> dict:
    """Refresh utilities/ listings' metrics (camp-docs#4). The tree is
    small, so every entry refreshes on every run.

    Open tools get the full repo metrics via _fetch_metrics, with the
    same rename semantics as plugin entries: curated (unclaimed)
    listings auto-canonicalize, claimed ones get flagged. Closed-source
    tools get NO repo metrics — the anchored repo is docs/issues, so
    its stars would describe the wrong thing — only a checked stamp
    and the channel release. A declared release-channel overrides the
    source host's release lookup in both cases."""
    token = token or os.environ.get("GITHUB_TOKEN")
    today = datetime.date.today().isoformat()
    stats = {"metrics": 0, "gone": 0, "error": 0,
             "renamed": 0, "flagged-renames": 0}
    for path in sorted((Path(index_dir) / "utilities").glob("*.yml")):
        with open(path) as f:
            entry = yaml.safe_load(f)
        closed = bool(entry.get("closed-source"))
        channel = entry.get("release-channel")

        if closed:
            metrics = {"checked": today}
        else:
            status, metrics, canonical = _fetch_metrics(
                entry["source"], token, today, log)
            if status == "gone":
                stats["gone"] += 1
                log(f"  gone: {entry['source']}")
                continue
            if status != "ok":
                stats["error"] += 1
                continue
            if canonical:
                if entry.get("claimed"):
                    log(f"  RENAMED (claimed): {entry['source']} -> "
                        f"{canonical} — flagged in metrics")
                    metrics["renamed-to"] = canonical
                    stats["flagged-renames"] += 1
                else:
                    log(f"  renamed: {entry['source']} -> {canonical} "
                        "(curated, source updated)")
                    entry["source"] = canonical
                    stats["renamed"] += 1

        if channel:
            release = fetch_channel_release(channel, token)
            if not release:
                # Keep the last known release rather than dropping the
                # row on a transient channel error.
                release = (entry.get("metrics") or {}).get("latest-release")
            if release:
                metrics["latest-release"] = release
                # For closed-source entries the channel is the only
                # observable activity, so the release date doubles as
                # `updated` — health and recency then render honestly
                # (the site says "released", not "updated", there).
                if closed and release.get("date"):
                    metrics["updated"] = release["date"]

        entry["metrics"] = metrics
        stats["metrics"] += 1
        with open(path, "w") as f:
            yaml.safe_dump(entry, f, sort_keys=False, allow_unicode=True)

    if stats["metrics"] or stats["gone"] or stats["error"]:
        log(f"utilities enriched: {stats['metrics']} refreshed, "
            f"gone {stats['gone']}, errors {stats['error']}; "
            f"{stats['renamed']} renames fixed, "
            f"{stats['flagged-renames']} flagged")
    return stats


def recheck_noassertion(index_dir: str | Path, token: str | None = None,
                        dry_run: bool = False, log=print,
                        allow_mismatch: bool = False,
                        allow_core_since: bool = False) -> list[ScanResult]:
    """Re-examine ledger rejections whose license GitHub couldn't classify
    (NOASSERTION): fetch the actual license file, pattern-match its text,
    and admit repos that turn out to be GPL-family or GPL-compatible."""
    token = token or os.environ.get("GITHUB_TOKEN")
    index = Path(index_dir)
    today = datetime.date.today().isoformat()
    ledger = load_ledger(index)
    established = plugintypes.load_established(index)
    results: list[ScanResult] = []

    targets = [name for name, record in ledger.items()
               if record["outcome"] == "bad-license" and "NOASSERTION" in record["detail"]]
    log(f"re-checking {len(targets)} NOASSERTION repositories by license text")

    for full_name in targets:
        status, body, _ = _request(f"https://api.github.com/repos/{full_name}/license", token)
        if status == 404:
            spdx = None
        elif status != 200:
            log(f"  ? {full_name}: license fetch HTTP {status}, skipped")
            continue
        else:
            import base64
            text = base64.b64decode(json.loads(body).get("content", "")).decode(errors="replace")
            spdx = classify_license_text(text)

        status, body, _ = _request(f"https://api.github.com/repos/{full_name}", token)
        if status != 200:
            log(f"  ? {full_name}: repo fetch HTTP {status}, skipped")
            continue
        repo = json.loads(body)
        candidate = Candidate(
            full_name=full_name, html_url=repo["html_url"], owner=repo["owner"]["login"],
            description=(repo.get("description") or "").strip(), license_spdx=spdx,
            stars=repo.get("stargazers_count", 0),
            default_branch=repo.get("default_branch", "HEAD"),
            archived=repo.get("archived", False),
            pushed_at=repo.get("pushed_at"),
            forks=repo.get("forks_count", 0),
            open_issues=repo.get("open_issues_count", 0),
        )

        if not _is_acceptable_license(spdx):
            record_outcome(ledger, candidate, "bad-license",
                           "license: NOASSERTION (text unclassified)" if spdx is None
                           else f"license: {spdx} (from text; not GPL-compatible)", today)
            results.append(ScanResult(candidate, "bad-license"))
            continue

        fetch_status, component, _version_text = _fetch_component(candidate, token, log)
        if fetch_status == "transient":
            results.append(ScanResult(candidate, "fetch-error"))
            continue
        if fetch_status == "missing":
            record_outcome(ledger, candidate, "no-version-php",
                           f"license {spdx} recovered from text, but no parseable "
                           f"version.php at root of branch {candidate.default_branch}", today)
            results.append(ScanResult(candidate, "no-version-php"))
            continue

        if not allow_mismatch and not _name_matches_component(candidate.full_name, component):
            record_outcome(ledger, candidate, "name-mismatch",
                           name_mismatch_detail(component), today, component=component)
            results.append(ScanResult(candidate, "name-mismatch", component))
            continue

        plugintype = component.partition("_")[0]
        out_path = index / "plugins" / plugintype / f"{component}.yml"
        if out_path.exists():
            outcome, detail = classify_existing(index, candidate.html_url,
                                                component, token)
            record_outcome(ledger, candidate, outcome, detail, today,
                           component=component)
            results.append(ScanResult(candidate, outcome, component))
            continue

        core = core_component_outcome(component)
        if core and core[0] == "needs-review" and allow_core_since:
            core = None   # signed off: pre-integration upstream (camp-tools#68)
        if core:
            record_outcome(ledger, candidate, core[0], core[1], today,
                           component=component)
            results.append(ScanResult(candidate, core[0], component))
            continue

        unknown = (directory_anchor_detail(component, candidate.html_url, token)
                   or unknown_type_detail(index, component, _version_text, established)
                   or bundled_shadow_detail(index, component, established))
        if unknown:
            record_outcome(ledger, candidate, "needs-review", unknown, today,
                           component=component)
            results.append(ScanResult(candidate, "needs-review", component))
            continue

        if not dry_run:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            metricsfile.save_entry(index, out_path,
                                   _entry_for(candidate, component, today,
                                              version_text=_version_text))
        record_outcome(ledger, candidate, "written",
                       f"listed as {component}; license {spdx} classified from text", today)
        results.append(ScanResult(candidate, "written", component))
        log(f"  + {component}  ({full_name}, {spdx} from text)")

    if not dry_run:
        save_ledger(index, ledger)
    return results


def check_collisions(index_dir: str | Path, token: str | None = None,
                     component: str | None = None, reclassify: bool = False,
                     include_copies: bool = False, dry_run: bool = False,
                     include_resolved: bool = False, log=print) -> dict:
    """Report same-component ledger entries; with reclassify=True, also
    backfill legacy 'exists' entries that point at a repository other than
    the listing's source, splitting them into copy / name-collision via the
    shared-history probe. Entries whose probe is inconclusive on both hosts
    are left as 'exists' for a later run rather than guessed at.

    Collision records carrying a human verdict (`resolution`, written by
    resolve_collision) are not reported unless include_resolved is set:
    index CI greps this output at claim time, and a decided collision
    must not route the same claim to a human again (camp-tools#57)."""
    token = token or os.environ.get("GITHUB_TOKEN")
    index = Path(index_dir)
    ledger = load_ledger(index)
    today = datetime.date.today().isoformat()
    stats = {"collisions": [], "copies": [], "resolved": [],
             "reclassified": 0, "inconclusive": 0}
    # Both legacy 'exists' wordings qualify: "already registered" (listing
    # file existed at scan time) and "already indexed this run" (another
    # repo claimed the component earlier in the same sweep). The first
    # backfill matched only the former and left 727 of the latter
    # unclassified (camp-tools#11).
    legacy = re.compile(r"component (\S+) already (?:registered|indexed this run)")

    for full_name, entry in sorted(ledger.items()):
        outcome = entry.get("outcome")
        if reclassify and outcome == "exists":
            match = legacy.search(entry.get("detail", ""))
            if not match:
                continue
            comp = match.group(1)
            source = _listing_source(index, comp)
            if not source:
                continue
            listed = _repo_host_path(source)
            if listed and listed[1] == full_name.lower():
                continue  # the listed repository itself, re-seen
            # Ledger keys carry no host; nearly all are GitHub, so probe
            # there first and fall back to GitLab.com.
            shared = None
            for url in (f"https://github.com/{full_name}",
                        f"https://gitlab.com/{full_name}"):
                shared = _shares_history(url, source, token)
                if shared is not None:
                    break
            if shared is None:
                stats["inconclusive"] += 1
                log(f"  ? {full_name}: probe inconclusive, left as exists")
                continue
            if shared:
                outcome, detail = ("copy", f"shares git history with {source}, "
                                           f"which holds component {comp}")
            else:
                outcome, detail = ("name-collision",
                                   f"independent repository declaring {comp}, "
                                   f"held by {source}; see NAMESPACE.md")
            entry.update({"outcome": outcome, "detail": detail,
                          "component": comp, "last-checked": today})
            stats["reclassified"] += 1
        if component and entry.get("component") != component:
            continue
        if outcome == "name-collision":
            if entry.get("resolution"):
                stats["resolved"].append((full_name, entry))
            else:
                stats["collisions"].append((full_name, entry))
        elif outcome == "copy":
            stats["copies"].append((full_name, entry))

    for full_name, entry in stats["collisions"]:
        log(f"name-collision: {full_name}  [{entry.get('component', '?')}]  "
            f"{entry.get('detail', '')}")
    if include_resolved:
        for full_name, entry in stats["resolved"]:
            res = entry["resolution"]
            log(f"resolved: {full_name}  [{entry.get('component', '?')}]  "
                f"{res.get('verdict', '?')} {res.get('decided', '')}  {res.get('ref', '')}")
    if include_copies:
        for full_name, entry in stats["copies"]:
            log(f"copy: {full_name}  [{entry.get('component', '?')}]  "
                f"{entry.get('detail', '')}")
    log(f"{len(stats['collisions'])} name-collision(s), "
        f"{len(stats['copies'])} cop(ies)"
        + (f", {len(stats['resolved'])} resolved"
           + ("" if include_resolved else " (hidden; --all shows them)")
           if stats["resolved"] else "")
        + (f"; {stats['reclassified']} reclassified, "
           f"{stats['inconclusive']} inconclusive" if reclassify else ""))
    if reclassify and stats["reclassified"] and not dry_run:
        save_ledger(index, ledger)
    return stats


def refresh_metrics(index_dir: str | Path, components: list[str],
                    token: str | None = None, log=print) -> list[str]:
    """Immediately re-fetch upstream metrics for the named entries, outside
    enrich's staleness window. The use case is a source repoint (a claim PR
    that changes `source`): until the rolling refresh reaches the entry, it
    wears the previous repository's activity data and health phrase, up to
    two weeks for the seeding cohort (camp-tools#9). Rename handling
    matches enrich: tier 0 sources auto-canonicalize, claimed entries get
    metrics.renamed-to flagged. A tier 0 entry whose source is now owned
    by someone else also gets the new owner as maintainer and the new
    repository's summary (camp-tools#85). Returns the components that
    failed."""
    token = token or os.environ.get("GITHUB_TOKEN")
    today = datetime.date.today().isoformat()
    failed: list[str] = []
    for component in components:
        path = (Path(index_dir) / "plugins" / component.partition("_")[0]
                / f"{component}.yml")
        if not path.exists():
            log(f"  ! {component}: no listing file")
            failed.append(component)
            continue
        with open(path) as f:
            entry = metricsfile.attach(index_dir, yaml.safe_load(f) or {})
        status, metrics, canonical = _fetch_metrics(
            entry["source"], token, today, log)
        if status != "ok":
            log(f"  ! {component}: metrics fetch failed ({status})")
            failed.append(component)
            continue
        entry["metrics"] = metrics
        if entry.get("tier", 0) >= 1:
            ci = _detect_ci(entry["source"], token)
            if ci:
                entry["metrics"]["ci"] = ci
        if canonical:
            if entry.get("tier", 0) == 0:
                entry["source"] = canonical
            else:
                entry["metrics"]["renamed-to"] = canonical
        # A tier 0 source now owned by someone else (a hand repoint, or a
        # transfer followed just above) gets the owner as maintainer and
        # the new repository's own description as summary, as discovery
        # would have recorded them (camp-tools#85). With no description,
        # the README fallback; failing that the old summary stays.
        if _sync_tier0_maintainer(entry, log):
            desc = _fetch_description(entry["source"], token)
            summary = desc[:300] if desc else (
                _fetch_readme_summary(entry["source"], token, log, component)
                if desc == "" else None)
            if summary and summary != entry.get("summary"):
                entry["summary"] = summary
                log(f"  {component}: summary from {entry['source']}")
            elif not summary:
                log(f"  {component}: summary kept (new source gave none)")
        # Keep the OIDC identity anchor current in the same pass: a
        # repoint that changes `source` must change `source-repo-id`
        # with it, or the publish service refuses the new repo's tokens
        # (camp-index#66). Failure here is a note, not a refresh failure
        # — the metrics part already succeeded.
        if entry.get("tier", 0) >= 1:
            id_status, repo_id = _fetch_repo_id(entry["source"], token, log)
            if id_status == "ok" and repo_id != entry.get("source-repo-id"):
                entry = _with_repo_id(entry, repo_id)
                log(f"  {component}: source-repo-id -> {repo_id}")
            elif id_status != "ok":
                log(f"  {component}: source-repo-id not refreshed ({id_status})")
        metricsfile.save_entry(index_dir, path, entry)
        log(f"  refreshed {component} from {entry['source']}")
    return failed


def _source_tail(source: str) -> str:
    """Repository path of a source URL for comparing two entries' sources:
    host kept, scheme, '.git' and trailing '/' dropped, lowercased."""
    tail = source.strip().split("://")[-1].rstrip("/").lower()
    return tail[:-4] if tail.endswith(".git") else tail


def opt_out(index_dir: str | Path, components: list[str], reason: str = "",
            log=print, marker_key: str | None = None) -> list[str]:
    """Remove discovered listings at maintainer request (RFC §4.4) and
    record a permanent 'opted-out' ledger entry per source repository so
    discovery never re-lists it. Only unclaimed Tier 0 listings without
    releases qualify: claimed listings are the maintainer's own file (they
    edit or delist it by PR), and released listings are never deleted at
    all (the archive keeps published history; delisting is a status
    change). Returns the components that could NOT be removed.

    A listing whose source another listed entry shares is refused unless
    `marker_key` (a ledger key, OWNER/NAME) is given (camp-tools#87): the
    marker would otherwise replace the shared repository's ledger record
    and stop discovery re-evaluating the repository the other listing
    comes from. The usual case is a repository rename the old entry
    followed; pass the old repository path. `marker_key` takes exactly one
    component."""
    index = Path(index_dir)
    today = datetime.date.today().isoformat()
    ledger = load_ledger(index)
    failed: list[str] = []
    if marker_key is not None:
        marker_key = marker_key.strip().strip("/")
        if len(components) != 1 or "/" not in marker_key:
            log("  ! --marker-key takes exactly one component and an "
                "OWNER/NAME repository path")
            return list(components)

    for component in components:
        path = (index / "plugins" / component.partition("_")[0]
                / f"{component}.yml")
        if not path.exists():
            log(f"  ! {component}: no listing file")
            failed.append(component)
            continue
        with open(path) as f:
            entry = yaml.safe_load(f) or {}
        if entry.get("tier", 0) >= 1:
            log(f"  ! {component}: claimed (tier {entry['tier']}); the "
                f"maintainer edits or delists their own entry by PR")
            failed.append(component)
            continue
        if entry.get("releases"):
            log(f"  ! {component}: has released versions; published history "
                f"is never deleted (use status: delisted)")
            failed.append(component)
            continue
        source = entry.get("source", "")
        listed = _repo_host_path(source)
        if not listed:
            log(f"  ! {component}: unparseable source {source!r}")
            failed.append(component)
            continue
        sharers = []
        for other in sorted((index / "plugins").glob("*/*.yml")):
            if other == path:
                continue
            with open(other) as f:
                other_entry = yaml.safe_load(f) or {}
            if (other_entry.get("source")
                    and _source_tail(other_entry["source"]) == _source_tail(source)):
                sharers.append(other_entry.get("component", other.stem))
        if sharers and marker_key is None:
            log(f"  ! {component}: source {source} is also the source of "
                f"{', '.join(sharers)}; an opted-out marker there would stop "
                f"discovery re-evaluating that listing's repository. If the "
                f"repository was renamed, re-run with --marker-key "
                f"OWNER/OLDNAME (camp-tools#87)")
            failed.append(component)
            continue
        # Ledger keys carry the platform's original casing and lookups are
        # exact, so a lowercased key would never match the scanner's and
        # the opt-out would silently fail to stick. Parse the path
        # case-preserved and reuse an existing entry's key if one matches
        # case-insensitively.
        tail = source.strip().split("://")[-1].rstrip("/")
        if tail.lower().endswith(".git"):
            tail = tail[:-4]
        repo_key = marker_key or tail.partition("/")[2]
        repo_key = next((k for k in ledger if k.lower() == repo_key.lower()),
                        repo_key)
        previous = ledger.get(repo_key, {})
        detail = "listing removed at maintainer request"
        if reason:
            detail += f" ({reason})"
        if marker_key:
            detail += f"; the listing's source was {source}"
        ledger[repo_key] = {
            "outcome": "opted-out",
            "detail": detail,
            "component": component,
            "first-seen": previous.get("first-seen")
                          or (str(entry["discovered"]) if marker_key
                              and entry.get("discovered") else today),
            "last-checked": today,
        }
        path.unlink()
        metricsfile.remove(index, component)   # the sidecar goes with the listing (camp-tools#70)
        log(f"  - {component}  ({repo_key}, opted out)")

        # Copy-record sweep (theme_dennis lesson, camp-index#171): other
        # ledger records for this component were rejections relative to a
        # listing that no longer exists — after their recheck window a
        # scan would re-evaluate them against nothing and re-list the
        # plugin the author just asked removed. The author's OWN repos
        # (same owner) inherit the opt-out; anyone else's are only
        # reported, because the request covers the author's plugin, not
        # other people's right to the now-free name.
        owner = repo_key.split("/")[-2].lower()
        for key, record in ledger.items():
            if (key == repo_key or record.get("component") != component
                    or record.get("outcome") not in ("copy", "exists",
                                                     "needs-review")):
                continue
            if key.split("/")[-2].lower() == owner:
                ledger[key] = {
                    "outcome": "opted-out",
                    "detail": (f"variant repo of {repo_key}, whose listing "
                               f"was removed at maintainer request"
                               + (f" ({reason})" if reason else "")),
                    "component": component,
                    "first-seen": record.get("first-seen", today),
                    "last-checked": today,
                }
                log(f"    - {key}: same-owner {record['outcome']} record, "
                    f"opted out with the listing")
            else:
                log(f"    ! {key}: {record['outcome']} record for "
                    f"{component} under a DIFFERENT owner — left alone; a "
                    f"future scan may list it as the name is now free "
                    f"(review if that would be unwelcome)")

    save_ledger(index, ledger)
    return failed


# --- GitLab discovery --------------------------------------------------------
# GitLab.com is the second-largest home for Moodle plugins after GitHub.
# The project search API is usable unauthenticated (rate-limited); set
# GITLAB_TOKEN for headroom. License comes from the projects API with
# license=true; its lowercase key maps to our SPDX forms, and unrecognized
# licenses fall back to the same license-text classifier used for GitHub.

GITLAB_API = "https://gitlab.com/api/v4"
GITLAB_DEFAULT_TERMS = ["moodle-mod_", "moodle-local_", "moodle-block_",
                        "moodle-theme_", "moodle-tool_", "moodle-qtype_",
                        "moodle-auth_", "moodle-enrol_", "moodle-format_",
                        "moodle-filter_", "moodle-atto_", "moodle-report_"]
# GitLab license "key" (lowercase) -> our SPDX form.
GITLAB_LICENSE_MAP = {
    "mit": "MIT", "apache-2.0": "Apache-2.0", "gpl-3.0": "GPL-3.0",
    "gpl-2.0": "GPL-2.0", "agpl-3.0": "AGPL-3.0", "lgpl-3.0": "LGPL-3.0",
    "lgpl-2.1": "LGPL-2.1", "bsd-3-clause": "BSD-3-Clause",
    "bsd-2-clause": "BSD-2-Clause", "unlicense": "Unlicense", "0bsd": "0BSD",
    "isc": "ISC", "cc0-1.0": "CC0-1.0", "zlib": "Zlib",
}


def _gitlab_request(url: str, token: str | None) -> tuple[int, bytes, dict]:
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        **({"PRIVATE-TOKEN": token} if token else {}),
    })
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers)
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
    return 0, b"", {}


def _gitlab_candidate(project: dict) -> Candidate | None:
    """Build a Candidate from a GitLab projects-API record. None for a
    non-public project: same rule as the GitHub scanner, tokens see private
    projects and a public index must never list one."""
    if project.get("visibility", "public") != "public":
        return None
    license_key = (project.get("license") or {}).get("key")
    return Candidate(
        full_name=project["path_with_namespace"],
        html_url=project["web_url"],
        owner=project["namespace"].get("full_path") or project["namespace"]["path"],
        description=(project.get("description") or "").strip(),
        license_spdx=GITLAB_LICENSE_MAP.get(license_key),
        stars=project.get("star_count", 0),
        default_branch=project.get("default_branch") or "HEAD",
        archived=project.get("archived", False),
        platform="gitlab",
    )


def _gitlab_project(path: str, token: str | None, log) -> Candidate | None:
    """Fetch one project by its GROUP/NAME path for a targeted seed. The
    search endpoint matches project names, never namespace paths, so a seed
    request's URL fed to --term finds nothing while a bare name drags in
    every same-named copy; this is the exact lookup the runbook needs. A
    renamed project redirects and comes back under its current path."""
    path = path.strip("/")
    url = f"{GITLAB_API}/projects/{urllib.parse.quote(path, safe='')}?license=true"
    status, body, headers = _gitlab_request(url, token)
    if status == 429:
        wait = int(headers.get("Retry-After", "30")) + 1
        log(f"  rate-limited; sleeping {wait}s")
        time.sleep(wait)
        status, body, headers = _gitlab_request(url, token)
    if status == 404:
        log(f"  gitlab project not found: {path}")
        return None
    if status != 200:
        log(f"  gitlab project lookup failed (HTTP {status}): {path}")
        return None
    candidate = _gitlab_candidate(json.loads(body))
    if candidate is None:
        log(f"  gitlab project is not public: {path}")
    return candidate


def _gitlab_search(term: str, limit: int, token: str | None, log) -> list[Candidate]:
    candidates: list[Candidate] = []
    page = 1
    while len(candidates) < limit:
        per_page = min(100, limit - len(candidates))
        url = (f"{GITLAB_API}/projects?" + urllib.parse.urlencode({
            "search": term, "order_by": "star_count", "sort": "desc",
            "per_page": per_page, "page": page, "archived": "false",
            "license": "true",
        }))
        status, body, headers = _gitlab_request(url, token)
        if status == 429:
            wait = int(headers.get("Retry-After", "30")) + 1
            log(f"  rate-limited; sleeping {wait}s")
            time.sleep(wait)
            continue
        if status != 200:
            log(f"  gitlab search failed (HTTP {status})")
            break
        projects = json.loads(body)
        if not projects:
            break
        for project in projects:
            candidate = _gitlab_candidate(project)
            if candidate is not None:
                candidates.append(candidate)
        if len(projects) < per_page:
            break
        page += 1
        time.sleep(0.3)  # politeness between pages
    return candidates[:limit]


def _gitlab_fetch_file(project_path: str, path: str, ref: str,
                       token: str | None) -> tuple[str, bytes | None]:
    encoded_project = urllib.parse.quote(project_path, safe="")
    encoded_path = urllib.parse.quote(path, safe="")
    encoded_ref = urllib.parse.quote(ref, safe="")
    url = (f"{GITLAB_API}/projects/{encoded_project}/repository/files/"
           f"{encoded_path}/raw?ref={encoded_ref}")
    status, body, _ = _gitlab_request(url, token)
    if status == 200:
        return "ok", body
    if status == 404:
        return "missing", None
    return "transient", None


def _gitlab_component(candidate: Candidate, token: str | None) -> tuple[str, str | None, str]:
    """(status, component, version_php_text). The version.php text is returned
    so the caller can classify the license from its header — Moodle plugins
    conventionally carry the GPL grant as a per-file header comment rather
    than a LICENSE file, so GitLab's file-based detector usually finds none."""
    status, body = _gitlab_fetch_file(candidate.full_name, "version.php",
                                      candidate.default_branch, token)
    if status != "ok":
        return status, None, ""
    text = body.decode(errors="replace")
    match = COMPONENT_RE.search(text)
    return ("ok", match.group(1), text) if match else ("missing", None, text)


def scan_gitlab(index_dir: str | Path, terms: list[str] | None = None, limit: int = 50,
                token: str | None = None, dry_run: bool = False, log=print,
                recheck_days: int = DEFAULT_RECHECK_DAYS,
                allow_mismatch: bool = False,
                projects: list[str] | None = None,
                allow_core_since: bool = False) -> list[ScanResult]:
    """Discover Moodle plugins on GitLab.com and write Tier 0 entries.
    `terms` drive the project search (the sweep); `projects` are GROUP/NAME
    paths looked up directly (targeted seeds). Naming only projects runs no
    sweep at all."""
    token = token or os.environ.get("GITLAB_TOKEN")
    # GitHub-side probes (collision classifier) take the same self-refreshing
    # source as the GitHub sweep; GITLAB_TOKEN above is GitLab-only
    github_token = apptoken.token_from_env(log=log)
    if terms is None and not projects:
        terms = GITLAB_DEFAULT_TERMS
    sources: list[tuple[str, Callable[[], list[Candidate]]]] = [
        (f"gitlab search: {term}",
         lambda term=term: _gitlab_search(term, limit, token, log))
        for term in terms or []
    ] + [
        (f"gitlab project: {path}",
         lambda path=path: [c for c in (_gitlab_project(path, token, log),) if c])
        for path in projects or []
    ]
    index = Path(index_dir)
    today = datetime.date.today().isoformat()
    ledger = load_ledger(index)
    established = plugintypes.load_established(index)

    seen_repos: set[str] = set()
    seen_components: set[str] = set()
    results: list[ScanResult] = []

    for label, fetch in sources:
        log(label)
        for candidate in fetch():
            ledger_key = f"gitlab.com/{candidate.full_name}"
            if ledger_key in seen_repos:
                continue
            seen_repos.add(ledger_key)

            if should_skip(ledger, ledger_key, today, recheck_days, established):
                results.append(ScanResult(candidate, "skipped-known"))
                continue

            # Fetch version.php first: it yields the component name and, via
            # its Moodle GPL header, the license — which GitLab's file-based
            # detector usually misses (plugins rarely ship a LICENSE file).
            fetch_status, component, version_text = _gitlab_component(candidate, token)
            if fetch_status == "transient":
                results.append(ScanResult(candidate, "fetch-error"))
                continue
            if fetch_status == "missing":
                record_outcome(ledger, candidate, "no-version-php",
                               f"no parseable version.php at root of branch "
                               f"{candidate.default_branch}", today)
                results.append(ScanResult(candidate, "no-version-php"))
                continue

            # License precedence: GitLab API value, else the version.php header.
            spdx = candidate.license_spdx
            if not _is_acceptable_license(spdx):
                spdx = classify_license_text(version_text) or spdx
                candidate.license_spdx = spdx
            if not _is_acceptable_license(spdx):
                record_outcome(ledger, candidate, "bad-license",
                               f"license: {spdx or 'none detected'}", today)
                results.append(ScanResult(candidate, "bad-license"))
                continue
            if component in seen_components:
                record_outcome(ledger, candidate, "exists",
                               f"component {component} already indexed this run", today)
                results.append(ScanResult(candidate, "exists", component))
                continue

            plugintype = component.partition("_")[0]
            out_path = index / "plugins" / plugintype / f"{component}.yml"
            if out_path.exists():
                # The history probe talks to the GitHub API when the listed
                # holder lives there; the GitLab token would be rejected.
                outcome, detail = classify_existing(
                    index, candidate.html_url, component,
                    github_token)
                record_outcome(ledger, candidate, outcome, detail, today,
                               component=component)
                results.append(ScanResult(candidate, outcome, component))
                seen_components.add(component)
                continue
            if not allow_mismatch and not _name_matches_component(candidate.full_name, component):
                record_outcome(ledger, candidate, "name-mismatch",
                               name_mismatch_detail(component), today, component=component)
                results.append(ScanResult(candidate, "name-mismatch", component))
                continue

            core = core_component_outcome(component)
            if core and core[0] == "needs-review" and allow_core_since:
                core = None   # signed off: pre-integration upstream (camp-tools#68)
            if core:
                record_outcome(ledger, candidate, core[0], core[1], today,
                               component=component)
                results.append(ScanResult(candidate, core[0], component))
                continue

            unknown = (directory_anchor_detail(component, candidate.html_url,
                                               github_token)
                       or unknown_type_detail(index, component, version_text,
                                              established)
                       or bundled_shadow_detail(index, component, established))
            if unknown:
                record_outcome(ledger, candidate, "needs-review", unknown,
                               today, component=component)
                results.append(ScanResult(candidate, "needs-review", component))
                continue

            if not dry_run:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                metricsfile.save_entry(index, out_path,
                                       _entry_for(candidate, component, today,
                                                  version_text=version_text))
            record_outcome(ledger, candidate, "written", f"listed as {component}", today)
            seen_components.add(component)
            results.append(ScanResult(candidate, "written", component))
            log(f"  + {component}  ({candidate.full_name}, ★{candidate.stars}, {spdx})")

    if not dry_run:
        save_ledger(index, ledger)
    return results


def scan(index_dir: str | Path, queries: list[str] | None = None, limit: int = 30,
         token: str | None = None, dry_run: bool = False, log=print,
         recheck_days: int = DEFAULT_RECHECK_DAYS,
         allow_mismatch: bool = False,
         allow_core_since: bool = False) -> list[ScanResult]:
    """Run discovery and write Tier 0 entries into the index tree.
    `allow_core_since` is the human sign-off for a targeted seed of a
    pre-integration upstream (camp-tools#68): the mid-window core-since
    park is lifted for this run; pure-core components stay refused."""
    # App credentials in the environment give a self-refreshing token source;
    # a sweep runs for hours and a fixed installation token dies after one.
    token = token or apptoken.token_from_env(log=log)
    # Explicit --query overrides use stars sort; the default set pairs each
    # query with the sort that best surfaces its long tail.
    specs = [(q, "stars") for q in queries] if queries else DEFAULT_QUERY_SPECS
    index = Path(index_dir)
    today = datetime.date.today().isoformat()
    ledger = load_ledger(index)
    established = plugintypes.load_established(index)

    seen_repos: set[str] = set()
    seen_components: set[str] = set()
    results: list[ScanResult] = []

    for query, sort in specs:
        log(f"searching: {query}  (by {sort})")
        candidates, total = _search(query, limit, token, log, sort=sort)
        # Beyond the 1000-result cap the plain search can't reach the older
        # tail; date-shard the query so every match is paginable. Only name
        # searches are sharded (topic queries are small and the --limit is a
        # deliberate cap on those).
        if total > SEARCH_RESULT_CAP and "in:name" in query:
            windows = _date_windows(query, token, log)
            log(f"  {total} matches > cap; sharding into {len(windows)} date windows")
            for window in windows:
                extra, _ = _search(window, SEARCH_RESULT_CAP, token, log, sort=sort)
                candidates.extend(extra)

        for candidate in candidates:
            if candidate.full_name in seen_repos:
                continue
            seen_repos.add(candidate.full_name)

            if should_skip(ledger, candidate.full_name, today, recheck_days, established):
                results.append(ScanResult(candidate, "skipped-known"))
                continue

            # Fetch version.php first: it yields both the component name and,
            # via its Moodle GPL header, the license. GitHub's detector
            # reports no license for the many plugins that ship the GPL grant
            # as a file header rather than a root LICENSE file, so a
            # license-first gate would wrongly reject them.
            fetch_status, component, version_text = _fetch_component(candidate, token, log)
            if fetch_status == "transient":
                # Rate limit or server error: leave the ledger untouched so
                # the repo is re-evaluated on the next scan.
                results.append(ScanResult(candidate, "fetch-error"))
                continue
            if fetch_status == "missing":
                record_outcome(ledger, candidate, "no-version-php",
                               f"no parseable version.php at root of branch "
                               f"{candidate.default_branch}", today)
                results.append(ScanResult(candidate, "no-version-php"))
                continue

            # License precedence: the GitHub API value, else the GPL header.
            spdx = candidate.license_spdx
            if not _is_acceptable_license(spdx):
                spdx = classify_license_text(version_text) or spdx
                candidate.license_spdx = spdx
            if not _is_acceptable_license(spdx):
                record_outcome(ledger, candidate, "bad-license",
                               f"license: {spdx or 'none detected'}", today)
                results.append(ScanResult(candidate, "bad-license"))
                continue

            if component in seen_components:
                record_outcome(ledger, candidate, "exists",
                               f"component {component} already indexed this run", today)
                results.append(ScanResult(candidate, "exists", component))
                continue

            if not allow_mismatch and not _name_matches_component(candidate.full_name, component):
                record_outcome(ledger, candidate, "name-mismatch",
                               name_mismatch_detail(component), today, component=component)
                results.append(ScanResult(candidate, "name-mismatch", component))
                continue

            plugintype = component.partition("_")[0]
            out_path = index / "plugins" / plugintype / f"{component}.yml"
            if out_path.exists():
                outcome, detail = classify_existing(index, candidate.html_url,
                                                    component, token)
                record_outcome(ledger, candidate, outcome, detail, today,
                               component=component)
                results.append(ScanResult(candidate, outcome, component))
                seen_components.add(component)
                continue

            core = core_component_outcome(component)
            if core and core[0] == "needs-review" and allow_core_since:
                core = None   # signed off: pre-integration upstream (camp-tools#68)
            if core:
                record_outcome(ledger, candidate, core[0], core[1], today,
                               component=component)
                results.append(ScanResult(candidate, core[0], component))
                continue

            unknown = (directory_anchor_detail(component, candidate.html_url,
                                               token)
                       or unknown_type_detail(index, component, version_text,
                                              established)
                       or bundled_shadow_detail(index, component, established))
            if unknown:
                record_outcome(ledger, candidate, "needs-review", unknown,
                               today, component=component)
                results.append(ScanResult(candidate, "needs-review", component))
                continue

            if not dry_run:
                out_path.parent.mkdir(parents=True, exist_ok=True)
                metricsfile.save_entry(index, out_path,
                                       _entry_for(candidate, component, today,
                                                  version_text=version_text))
            record_outcome(ledger, candidate, "written", f"listed as {component}", today)
            seen_components.add(component)
            results.append(ScanResult(candidate, "written", component))
            log(f"  + {component}  ({candidate.full_name}, ★{candidate.stars}, {candidate.license_spdx})")

    if not dry_run:
        save_ledger(index, ledger)
    return results


_LEGACY_MISMATCH = re.compile(r"^declares ([a-z][a-z0-9]*_[a-z0-9_]+) but repo name does not correspond")


def reclassify_mismatches(index_dir: str | Path, token: str | None = None,
                          dry_run: bool = False, prune_gone: bool = True,
                          log=print) -> dict:
    """One-off: move the legacy needs-review name-mismatch records to the
    rejection outcome (camp-tools#60), applying the mechanical rules first:
    a repository that is gone is pruned; a component camp already lists at
    this repository makes the record stale (dropped); a component listed
    elsewhere goes through classify_existing like any second declarer; a
    repository the old directory mapped to that exact component is left
    for a targeted `scan --allow-mismatch` (the directory already signed
    off) and reported; everything else becomes name-mismatch."""
    from . import directorymap
    token = token or os.environ.get("GITHUB_TOKEN")
    index = Path(index_dir)
    ledger = load_ledger(index)
    today = datetime.date.today().isoformat()
    stats = {"pruned": [], "stale": [], "reclassified": [], "anchored": [],
             "rejected": 0, "seen": 0}
    for full_name, record in sorted(ledger.items()):
        if record.get("outcome") != "needs-review":
            continue
        match = _LEGACY_MISMATCH.match(record.get("detail") or "")
        if not match:
            continue
        stats["seen"] += 1
        component = match.group(1)
        html_url = f"https://github.com/{full_name}"
        if prune_gone:
            status, _, _ = _request(f"https://api.github.com/repos/{full_name}", token)
            if status == 404:
                stats["pruned"].append(full_name)
                log(f"  gone: {full_name}")
                del ledger[full_name]
                continue
        source = _listing_source(index, component)
        if source:
            listed = _repo_host_path(source)
            if listed and listed[1] == full_name.lower():
                stats["stale"].append(full_name)
                log(f"  stale park, already listed here: {full_name}")
                del ledger[full_name]
                continue
            outcome, detail = classify_existing(index, html_url, component, token)
            record.update({"outcome": outcome, "detail": detail,
                           "component": component, "last-checked": today})
            stats["reclassified"].append((full_name, outcome))
            log(f"  {outcome}: {full_name}  [{component}]")
            continue
        anchor = directorymap.directory_source(component)
        if anchor and directorymap.same_repo(anchor, html_url):
            stats["anchored"].append((full_name, component))
            log(f"  directory-anchored, seed with --allow-mismatch: {full_name}  [{component}]")
            continue
        record.update({"outcome": "name-mismatch",
                       "detail": name_mismatch_detail(component),
                       "component": component, "last-checked": today})
        stats["rejected"] += 1
    log(f"{stats['seen']} legacy mismatch record(s): {len(stats['pruned'])} pruned, "
        f"{len(stats['stale'])} stale, {len(stats['reclassified'])} reclassified as "
        f"copy/collision, {len(stats['anchored'])} directory-anchored (left for a "
        f"targeted scan), {stats['rejected']} rejected as name-mismatch"
        + (" (dry run, nothing written)" if dry_run else ""))
    if not dry_run and stats["seen"]:
        save_ledger(index, ledger)
    return stats


# Outcomes the prune never touches: the index is the authority for written
# records (enrich tracks those sources), and an opted-out marker is a
# standing request that must survive the repository being recreated.
PRUNE_SKIP_OUTCOMES = frozenset({"written", "opted-out"})


def ledger_prune(index_dir: str | Path, token: str | None = None,
                 limit: int | None = 1500, dry_run: bool = False,
                 log=print) -> dict:
    """Rolling pass over the scan ledger (camp-tools#61, camp-index#21):
    probe the records with the oldest `probed` stamp (never probed first)
    and drop the ones whose repository is gone (404) or renamed (the API
    answers under another full name; the sweep evaluates the new name on
    its own). Everything else gets `probed` stamped and stays. Stops early
    on a rate limit and says so; the next night carries on."""
    token = token or os.environ.get("GITHUB_TOKEN")
    index = Path(index_dir)
    ledger = load_ledger(index)
    today = datetime.date.today().isoformat()
    stats = {"probed": 0, "gone": [], "renamed": [], "kept": 0, "rate-limited": False}
    candidates = sorted(
        (k for k, r in ledger.items() if r.get("outcome") not in PRUNE_SKIP_OUTCOMES),
        key=lambda k: (str(ledger[k].get("probed") or ""), k))
    if limit is not None:
        candidates = candidates[:limit]
    for key in candidates:
        record = ledger[key]
        host = record.get("host", "github.com")
        if host == "github.com":
            status, body, headers = _request(f"https://api.github.com/repos/{key}", token)
            if status == 403 and headers.get("X-RateLimit-Remaining") == "0":
                stats["rate-limited"] = True
                log("  rate limit reached; stopping for tonight")
                break
            current = None
            if status == 200:
                try:
                    current = (json.loads(body).get("full_name") or "")
                except ValueError:
                    current = ""
        elif "gitlab" in host:
            status, body, _ = _request(
                f"https://{host}/api/v4/projects/{urllib.parse.quote(key, safe='')}", None)
            current = None
            if status == 200:
                try:
                    current = (json.loads(body).get("path_with_namespace") or "")
                except ValueError:
                    current = ""
        else:
            record["probed"] = today
            stats["kept"] += 1
            continue
        stats["probed"] += 1
        if status == 404:
            stats["gone"].append(key)
            log(f"  gone: {key}")
            del ledger[key]
        elif status == 200 and current and current.lower() != key.lower():
            stats["renamed"].append((key, current))
            log(f"  renamed: {key} -> {current} (the sweep evaluates the new name)")
            del ledger[key]
        else:
            # 200 same name, or a transient error: keep, stamp, move on
            record["probed"] = today
            stats["kept"] += 1
    log(f"ledger prune: {stats['probed']} probed, {len(stats['gone'])} gone, "
        f"{len(stats['renamed'])} renamed, {stats['kept']} kept"
        + ("; rate-limited, stopped early" if stats["rate-limited"] else "")
        + (" (dry run, nothing written)" if dry_run else ""))
    if not dry_run and (stats["gone"] or stats["renamed"] or stats["kept"]):
        save_ledger(index, ledger)
    return stats

