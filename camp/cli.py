"""camp command-line interface.

    camp validate <entry.yml>...          validate index entries
    camp verify <entry.yml> [--source P] [--base B]  rebuild + verify releases (with B, only new ones)
    camp build <repo> <tag> <component>   build a canonical ZIP (writes file, prints sha256)
    camp release <entry.yml> <tag> [--source P]
                                          compute and append a release to an entry (author/PR tooling)
    camp composer <index-dir> <base-url> <out.json>
                                          generate Composer packages.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import datetime
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

from . import build as build_mod
from . import composer as composer_mod
from . import versionphp
from .validate import (load_entry, validate_entry, validate_listing,
                       validate_listing_bytes, validate_metrics, validate_utility)
from .verify import verify_entry

SEED_REQUEST_URL = ("https://github.com/camp-registry/camp-index/issues/new"
                    "?template=seed-request.yml")


def _cmd_validate(args: argparse.Namespace) -> int:
    failed = False
    for path in args.entries:
        # utilities/ listings validate against their own schema and
        # invariants (camp-docs#4); everything else is a plugin entry.
        if Path(path).resolve().parent.name == "utilities":
            problems = validate_utility(path)
        elif Path(path).resolve().parent.parent.name == "metrics":
            problems = validate_metrics(path)
        else:
            problems = validate_entry(path)
        if problems:
            failed = True
            print(f"FAIL {path}")
            for problem in problems:
                print(f"  - {problem}")
        else:
            print(f"ok   {path}")
    return 1 if failed else 0


def _cmd_validate_listing(args: argparse.Namespace) -> int:
    failed = False
    for path in args.listings:
        problems = validate_listing(path)
        if problems:
            failed = True
            print(f"FAIL {path}")
            for problem in problems:
                print(f"  - {problem}")
        else:
            print(f"ok   {path}")
    return 1 if failed else 0


def _update_notice() -> None:
    """One informational line on author-facing commands when this
    camp-tools is behind the registry's published version (camp-tools#35).
    Never fails, never blocks: short timeout, silent on any error,
    skipped entirely by CAMP_NO_UPDATE_CHECK."""
    import os
    if os.environ.get("CAMP_NO_UPDATE_CHECK"):
        return
    try:
        import urllib.request
        from . import __version__
        request = urllib.request.Request(
            "https://camp-registry.org/version.json",
            headers={"User-Agent": "camp-tools"})
        with urllib.request.urlopen(request, timeout=3) as response:
            current = json.load(response).get("camp-tools", "")

        def parts(version: str) -> tuple:
            return tuple(int(x) for x in version.split("."))

        if current and parts(current) > parts(__version__):
            print(f"note: camp-tools {__version__} is behind the current "
                  f"release {current} — refresh with pip install "
                  f"'git+https://github.com/camp-registry/camp-tools@v{current}'"
                  f" (set CAMP_NO_UPDATE_CHECK=1 to silence this check)",
                  file=sys.stderr)
    except Exception:
        pass


def _cmd_verify(args: argparse.Namespace) -> int:
    _update_notice()
    published = None
    if args.base and Path(args.base).exists():
        published = load_entry(args.base).get("releases")
    results = verify_entry(args.entry, source_override=args.source,
                           published=published)
    failed = False
    for result in results:
        marker = "ok  " if result.ok else "FAIL"
        print(f"{marker} {result.version}")
        for check in result.checks:
            print(f"  + {check}")
        for warning in result.warnings:
            print(f"  ! {warning}")
            # Surfaces as an annotation on the release PR when run in
            # Actions; prints as a harmless plain line elsewhere.
            print(f"::warning title=camp verify::{result.version}: {warning}")
        for problem in result.problems:
            print(f"  - {problem}")
        failed = failed or not result.ok
    if not results:
        print("no releases to verify (tier 0/1 entry?)")
    return 1 if failed else 0


def _cmd_build(args: argparse.Namespace) -> int:
    from .composerbuild import declared_build
    build = declared_build(args.repo, build_mod.resolve_tag(args.repo, args.tag))
    artifact = build_mod.build_zip(args.repo, args.tag, args.component, build=build)
    out = args.out or f"{args.component}-{args.tag}.zip"
    Path(out).write_bytes(artifact.data)
    print(f"{out}  {artifact.file_count} files  commit {artifact.commit[:12]}")
    if build:
        print(f"vendor/  {artifact.vendor_files} files installed from composer.lock "
              f"(Composer {build['composer']})")
    print(f"sha256 {artifact.sha256}")
    return 0


def _version_php_text(repo: str, commit: str) -> str | None:
    result = subprocess.run(
        ["git", "-C", repo, "show", f"{commit}:version.php"],
        capture_output=True, text=True,
    )
    return result.stdout if result.returncode == 0 else None


def _version_php_field(repo: str, commit: str, field: str) -> str | None:
    text = _version_php_text(repo, commit)
    if text is None:
        return None
    match = re.search(rf"\$plugin->{field}\s*=\s*['\"]?([^'\";]+)['\"]?\s*;", text)
    return match.group(1).strip() if match else None


def declared_supported_range(repo: str, commit: str) -> list[int] | None:
    """The [min, max] branch codes $plugin->supported declares at the
    commit, or None when version.php carries no such range."""
    from .moodleversions import parse_supported_range
    return parse_supported_range(_version_php_field(repo, commit, "supported"))


def derive_supported_moodle(repo: str, commit: str) -> list[str]:
    """Supported branches from version.php: the explicit $plugin->supported
    range when declared, else just the branch $plugin->requires maps to
    (conservative — the registry doesn't invent claims the author didn't
    make). Empty list if version.php declares neither."""
    from .moodleversions import branch_from_requires, branches_from_supported

    codes = declared_supported_range(repo, commit)
    if codes:
        branches = branches_from_supported(codes)
        if branches:
            return branches
    requires_raw = _version_php_field(repo, commit, "requires")
    if requires_raw and requires_raw.isdigit():
        branch = branch_from_requires(int(requires_raw))
        if branch:
            return [branch]
    return []


def _cmd_release(args: argparse.Namespace) -> int:
    """Compute a new release record and append it to the entry file."""
    _update_notice()
    entry_path = Path(args.entry)
    # A tag pushed before the listing exists lands here from the release
    # workflow. Name the fix instead of ending in a traceback.
    if not entry_path.exists():
        print(f"error: {entry_path.stem} is not listed on camp yet, so there "
              f"is no entry to add this release to. Request a seed "
              f"({SEED_REQUEST_URL}), claim the listing once it exists, then "
              f"re-run this workflow at the tag. No new tag is needed.",
              file=sys.stderr)
        return 1
    entry = load_entry(entry_path)
    component = entry["component"]

    with tempfile.TemporaryDirectory(prefix="camp-release-") as tmp:
        if args.source:
            repo = args.source
        else:
            repo = str(Path(tmp) / "source")
            subprocess.run(
                ["git", "clone", "--quiet", entry["source"], repo],
                check=True,
            )

        # The ref must be a real tag. rev-parse accepts branches and bare
        # SHAs too, and a release recorded against a moveable ref verifies
        # once and then fails forever when the ref moves (camp-tools#15:
        # a workflow_dispatch left on the default branch published
        # tag: main). Fail here, at record creation, with the fix.
        is_tag = subprocess.run(
            ["git", "-C", repo, "rev-parse", "--verify", "--quiet",
             f"refs/tags/{args.tag}"],
            capture_output=True)
        if is_tag.returncode != 0:
            print(f"error: '{args.tag}' is not a tag in the source repository. "
                  f"Releases must be built at immutable tags; a branch or "
                  f"commit ref would verify once and then fail forever. If "
                  f"this ran from workflow_dispatch, pick the tag in the ref "
                  f"dropdown (or: gh workflow run camp-release.yml --ref "
                  f"{args.tag if args.tag.startswith('v') else 'v1.2.3'})",
                  file=sys.stderr)
            return 1

        # The listing at the tag says how the release is built; the record
        # keeps that, so every later rebuild is the same build.
        from .composerbuild import declared_build
        release_build = declared_build(repo, build_mod.resolve_tag(repo, args.tag))
        artifact = build_mod.build_zip(repo, args.tag, component, build=release_build)
        release_field = _version_php_field(repo, artifact.commit, "release") or args.tag.lstrip("v")
        version = release_field.split(" ")[0]
        moodle_version = _version_php_field(repo, artifact.commit, "version")
        php_min = _version_php_field(repo, artifact.commit, "php")
        # Observed from version.php at the pinned commit, same footing as
        # supported-moodle below: registry-observed data, not listing content.
        dependencies = versionphp.parse_dependencies(
            _version_php_text(repo, artifact.commit) or "")
        listing_raw = build_mod.file_bytes_at_commit(repo, artifact.commit, ".camp/listing.yml")
        listing_hash = (hashlib.sha256(listing_raw).hexdigest()
                        if listing_raw is not None else None)
        if listing_raw is not None:
            # Warn-only (D23): the pin records the bytes either way, but an
            # invalid manifest never renders — the plugin page silently falls
            # back to the index entry's discovery summary (camp-tools#23).
            # This is the author's one publish-time chance to hear about it.
            listing_problems = validate_listing_bytes(listing_raw)
            if listing_problems:
                first = " ".join(listing_problems[0].split())
                print(f"warning: .camp/listing.yml at {args.tag} is invalid and "
                      f"the site will not show its content (the page falls back "
                      f"to the index entry summary): {first}. Fix the manifest "
                      f"and it takes effect with the next release; check "
                      f"locally with 'camp validate-listing .camp/listing.yml'",
                      file=sys.stderr)
        released_ts = build_mod.commit_timestamp(repo, artifact.commit)
        # $plugin->maturity is the authority on pre-release status; the
        # release string only warns when it disagrees (camp-tools#67).
        from . import maturity as maturity_mod
        declared_maturity = maturity_mod.parse_declared(
            _version_php_field(repo, artifact.commit, "maturity"))
        notice = maturity_mod.mismatch_notice(declared_maturity, version)
        if notice:
            print(f"warning: {notice}", file=sys.stderr)

        derived = derive_supported_moodle(repo, artifact.commit)
        declared_range = declared_supported_range(repo, artifact.commit)
        if args.supported_moodle:
            supported = [b.strip() for b in args.supported_moodle.split(",")]
            if derived and supported != derived:
                # Warn-only (D23): the author's explicit override wins, but
                # disagreement usually means one of the two is stale.
                print(f"warning: --supported-moodle ({','.join(supported)}) "
                      f"disagrees with version.php at {args.tag}, which "
                      f"declares {','.join(derived)}; the override wins — "
                      f"update version.php if it is the stale one",
                      file=sys.stderr)
        else:
            supported = derived

    if any(r["tag"] == args.tag for r in entry["releases"]):
        print(f"error: tag {args.tag} is already in the ledger; releases are immutable", file=sys.stderr)
        return 1
    if not supported:
        print("error: version.php declares neither $plugin->supported nor a mappable "
              "$plugin->requires; pass --supported-moodle explicitly", file=sys.stderr)
        return 1

    record: dict = {
        "version": version,
        "tag": args.tag,
        "commit": artifact.commit,
        "moodle-version": versionphp.plugin_version(moodle_version) or 0,
        "supported-moodle": supported,
    }
    # The declared range rides along so publish can re-expand the list
    # against a later branch table (camp-tools#64). Only when the list IS
    # that range's expansion: an author override that disagrees wins and
    # must not be undone at the next publish.
    if declared_range and supported == derived:
        record["supported-range"] = declared_range
    if declared_maturity:
        record["maturity"] = declared_maturity
    if release_build:
        record["build"] = release_build
    record |= {
        "zip-sha256": artifact.sha256,
        "published": datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "released": datetime.datetime.fromtimestamp(released_ts, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if php_min:
        record["php-min"] = php_min
    if dependencies:
        record["dependencies"] = dependencies
    if listing_hash:
        record["listing-sha256"] = listing_hash

    entry["releases"].append(record)
    # The first verified release is what makes a plugin source-verified
    # (RFC §4.4); the schema forbids releases below tier 2, and registry CI
    # independently re-verifies before the PR can merge.
    if entry.get("tier", 0) < 2:
        entry["tier"] = 2
    with open(entry_path, "w") as f:
        yaml.safe_dump(entry, f, sort_keys=False, allow_unicode=True)
    print(f"appended {version} ({args.tag} @ {artifact.commit[:12]}) to {entry_path}")
    print(f"zip sha256 {artifact.sha256}")

    problems = validate_entry(entry_path)
    if problems:
        print("entry now INVALID:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    return 0


def _print_report(report, limit: int = 40) -> None:
    for finding in report.findings[:limit]:
        location = f"{finding.path}:{finding.line}"
        print(f"  {location:<48} {finding.signal}")
        if finding.excerpt:
            print(f"    | {finding.excerpt}")
    if len(report.findings) > limit:
        print(f"  … and {len(report.findings) - limit} more findings")


def _signing_extra_missing(command: str, exc: ImportError) -> int:
    """`camp tuf` and `camp rekor` import python-tuf, securesystemslib and
    cryptography, which only the `signing` extra installs; every other
    command works without them."""
    print(f"camp {command}: {exc.name or exc} is not installed; this command "
          "needs the signing extra:\n  pip install 'camp-tools[signing]'",
          file=sys.stderr)
    return 2


def _cmd_rekor(args: argparse.Namespace) -> int:
    try:
        from . import rekor
    except ImportError as exc:
        return _signing_extra_missing("rekor", exc)
    key_path = Path(args.key)
    if not key_path.exists():
        rekor.generate_key(key_path)
        print(f"generated signing key {key_path} (dev key — see module docstring)")
    entry = rekor.build_entry(args.artifact, key_path)
    assert rekor.verify_entry_locally(entry, args.artifact), "entry self-check failed"
    print(json.dumps(entry, indent=2))
    if not args.submit:
        print("\nDRY RUN — entry verified locally but NOT submitted. "
              "Submission to the public log is permanent; use --submit to publish.")
        return 0
    receipt = rekor.submit(entry)
    print(f"submitted: {json.dumps(receipt)[:400]}")
    return 0


def _cmd_tuf(args: argparse.Namespace) -> int:
    try:
        from . import tuf_repo
    except ImportError as exc:
        return _signing_extra_missing("tuf", exc)
    if args.tuf_command == "init":
        written = tuf_repo.init_keys(args.keys_dir, root_keys=args.root_keys,
                                     threshold=args.threshold)
        for path in written:
            print(f"wrote {path}")
        print(f"root threshold: {args.threshold} of {args.root_keys}")
        print("WARNING: plaintext dev/staging keys — see WARNING.txt")
        return 0
    if args.tuf_command == "sign":
        extra = None
        if args.index:
            from . import tuf_targets
            lengths = json.loads(Path(args.artifact_lengths).read_text()) \
                if args.artifact_lengths else {}
            extra, problems = tuf_targets.ledger_targets(args.index, lengths)
            for problem in problems:
                print(f"  ! {problem}", file=sys.stderr)
            if problems:
                return 1
        try:
            expiry = tuf_repo.parse_expiry(args.expiry)
        except ValueError as exc:
            print(f"camp tuf sign: {exc}", file=sys.stderr)
            return 2
        versions = tuf_repo.sign_repository(args.targets_dir, args.keys_dir,
                                            args.metadata_dir, only=args.only,
                                            extra=extra, expiry=expiry)
        for role, version in versions.items():
            print(f"{role}: v{version}" if role != "target-files"
                  else f"{version} target files signed")
        return 0
    if args.tuf_command == "verify":
        problems = tuf_repo.verify_repository(
            args.metadata_dir, args.targets_dir,
            missing_ok_suffixes=tuple(args.missing_ok_suffix or ()))
        if problems:
            for problem in problems:
                print(f"  - {problem}")
            return 1
        print("ok: signature chain valid, all targets match signed hashes")
        return 0
    if args.tuf_command == "root":
        from . import tuf_root

        def pairs(items):
            out = {}
            for item in items:
                name, sep, path = item.partition("=")
                if not sep or not name or not path:
                    raise SystemExit(f"expected NAME=PATH, got {item!r}")
                out[name] = path
            return out

        try:
            if args.root_command == "build":
                summary = tuf_root.build_root(args.out_dir, pairs(args.steward),
                                              args.online_keys, args.threshold,
                                              expires_days=args.expires_days,
                                              previous=args.previous)
                print(tuf_root.format_summary(summary))
                print(f"wrote {args.out_dir}/root.json, root-payload.bin, stewards.json")
                return 0
            if args.root_command == "check":
                print(tuf_root.format_summary(
                    tuf_root.describe(args.root_json, args.stewards, args.previous)))
                return 0
            if args.root_command == "assemble":
                report = tuf_root.assemble_root(args.out_dir, pairs(args.sig),
                                                previous=args.previous)
                print(tuf_root.format_report(report))
                return 0 if report["complete"] else 1
        except tuf_root.CeremonyError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    raise AssertionError(args.tuf_command)


def _cmd_scan_malware(args: argparse.Namespace) -> int:
    from .malware import scan
    if args.entry:
        entry = load_entry(args.entry)
        if not entry["releases"]:
            print("no releases to scan (tier 0/1)")
            return 0
        release = entry["releases"][-1]
        with tempfile.TemporaryDirectory(prefix="camp-malware-") as tmp:
            repo = args.source or str(Path(tmp) / "source")
            if not args.source:
                subprocess.run(["git", "clone", "--quiet", entry["source"], repo], check=True)
            artifact = build_mod.build_zip(repo, release["tag"], entry["component"],
                                           build=release.get("build"))
            zip_path = Path(tmp) / "artifact.zip"
            zip_path.write_bytes(artifact.data)
            result = scan(zip_path, entry["component"], release["zip-sha256"])
    else:
        result = scan(args.path)

    for warning in result.warnings:
        print(f"  ! {warning}")
    for detection in result.detections:
        print(f"  - DETECTED: {detection}")
    print(f"engines run: {', '.join(result.engines_run) or 'none'}")
    if not result.clean:
        print("MALWARE DETECTED — this is a hard failure")
        return 1
    if args.require_engine and not result.engines_run:
        print("no scan engine completed a scan and --require-engine set")
        return 1
    print("clean" + (" (no engine ran — advisory only)" if not result.engines_run else ""))
    return 0


def _cmd_checks(args: argparse.Namespace) -> int:
    from .checks import run_checks
    run_checks(args.index_dir, args.out_dir, reuse=args.reuse,
               moodle_rig=args.moodle_rig, store=args.store)
    return 0


def _cmd_checks_refresh(args: argparse.Namespace) -> int:
    from .checks import refresh
    refresh(args.index_dir, budget=args.budget, moodle_rig=args.moodle_rig,
            reuse=args.reuse)
    return 0


def _cmd_ingest_all(args: argparse.Namespace) -> int:
    from .ingest import ingest_all
    ingested, reused = ingest_all(args.index_dir, args.out, reuse=args.reuse)
    print(f"ingest-all: {ingested} ingested, {reused} reused from prior publish")
    return 0


def _cmd_artifacts(args: argparse.Namespace) -> int:
    from .artifacts import materialize
    result = materialize(args.index_dir, args.out_dir)
    print(f"artifacts: {result.built} built, {result.kept} kept, "
          f"{result.withdrawn} withdrawn (revoked)")
    for problem in result.problems:
        print(f"  ! {problem}", file=sys.stderr)
    return 1 if result.problems else 0


def _cmd_scaffold(args: argparse.Namespace) -> int:
    from .scaffold import scaffold
    actions, fine = scaffold(args.source_dir, component=args.component,
                             check_only=args.check)
    for item in fine:
        print(f"ok   {item}")
    if not args.check:
        for item in actions:
            print(f"wrote  {item}")
        return 0
    # Only the listing manifest is required. .gitattributes export-ignore
    # rules are the author's choice, so a missing one is advice, not a
    # failure (camp-tools#88).
    required = [a for a in actions if "listing.yml" in a]
    for item in required:
        print(f"MISSING  {item}")
    for item in actions:
        if item not in required:
            print(f"advice   {item} (optional: keeps dev files out of the release ZIP)")
    if required:
        print("run `camp scaffold` (without --check) to create these, then review and commit")
        return 1
    return 0


def _cmd_lint_labels(args: argparse.Namespace) -> int:
    from .lint import lint_labels
    report = lint_labels(args.source_dir)
    declared = set(args.declared.split(",")) if args.declared else None

    print(f"{len(report.findings)} signal(s) in {args.source_dir}")
    _print_report(report)
    if report.suggested_labels:
        print(f"suggested labels: {', '.join(sorted(report.suggested_labels))}")
    else:
        print("no label signals found (consistent with: fully-free)")

    if declared is not None:
        missing = report.suggested_labels - declared
        if missing:
            print(f"POSSIBLE MISDECLARATION: heuristics suggest {sorted(missing)} "
                  f"but declared labels are {sorted(declared)} — needs human review")
            return 1 if args.strict else 0
        print("declared labels are consistent with heuristics")
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    from .lint import audit
    report = audit(args.source_dir)
    if not report.findings:
        print(f"no security-lint findings in {args.source_dir}")
        return 0
    print(f"{len(report.findings)} finding(s) in {args.source_dir} (warn-only; "
          "legitimate uses exist — this is evidence for a human, not a verdict)")
    _print_report(report)
    return 1 if args.strict else 0


def _cmd_ledger_check(args: argparse.Namespace) -> int:
    """Enforce the append-only release ledger (RFC §4.2): every release
    present in the base version of an entry must appear byte-identical in the
    head version. New releases may only be appended."""
    base = load_entry(args.base) if Path(args.base).exists() else {"releases": []}
    head = load_entry(args.head)
    base_releases = base.get("releases", [])
    head_releases = head.get("releases", [])

    if head_releases[: len(base_releases)] != base_releases:
        print("FAIL: existing release records were modified or removed; the ledger is append-only")
        return 1
    added = len(head_releases) - len(base_releases)
    print(f"ok: ledger intact ({len(base_releases)} existing, {added} appended)")
    return 0


def _cmd_composer(args: argparse.Namespace) -> int:
    count = composer_mod.write(args.index_dir, args.base_url.rstrip("/"), args.out,
                               artifacts_base=(args.artifacts_base or "").rstrip("/") or None,
                               requirements=not args.no_requirements,
                               listings_dir=args.listings)
    print(f"wrote {args.out} ({count} packages)")
    return 0


def _archive_store(args):
    import os
    from .archive import s3_store
    key_id = os.environ.get("B2_KEY_ID", "")
    app_key = os.environ.get("B2_APPLICATION_KEY", "")
    if not (key_id and app_key):
        print("error: B2_KEY_ID and B2_APPLICATION_KEY must be set", file=sys.stderr)
        return None
    return s3_store(args.bucket, args.endpoint, key_id, app_key)


def _cmd_deposit(args: argparse.Namespace) -> int:
    from .archive import deposit
    store = _archive_store(args)
    if store is None:
        return 1
    result = deposit(args.index_dir, store)
    print(f"deposit: {result.deposited} deposited, {result.present} already archived")
    for problem in result.problems:
        print(f"  ! {problem}", file=sys.stderr)
    return 0 if result.ok else 1


def _cmd_archive_audit(args: argparse.Namespace) -> int:
    from .archive import audit
    store = _archive_store(args)
    if store is None:
        return 1
    result = audit(args.index_dir, store)
    print(f"archive-audit: {result.present} verified")
    for problem in result.problems:
        print(f"  ! {problem}", file=sys.stderr)
    if args.lengths_out:
        Path(args.lengths_out).write_text(json.dumps(result.lengths, indent=1, sort_keys=True))
        print(f"archive-audit: {len(result.lengths)} artifact lengths -> {args.lengths_out}")
    return 0 if result.ok else 1


def _cmd_ingest(args: argparse.Namespace) -> int:
    from .ingest import ingest_entry
    failed = False
    for entry_path in args.entries:
        with tempfile.TemporaryDirectory(prefix="camp-ingest-") as tmp:
            if args.source:
                repo = args.source
            else:
                entry = load_entry(entry_path)
                repo = str(Path(tmp) / "source")
                subprocess.run(["git", "clone", "--quiet", entry["source"], repo], check=True)
            result = ingest_entry(entry_path, repo, args.out)
        marker = "ok  " if result.ok else "FAIL"
        print(f"{marker} {result.component}")
        for path in result.wrote:
            print(f"  + {path}")
        for warning in result.warnings:
            print(f"  ! {warning}")
        for problem in result.problems:
            print(f"  - {problem}")
        failed = failed or not result.ok
    return 1 if failed else 0


def _cmd_scan(args: argparse.Namespace) -> int:
    from . import scan as scan_mod
    results = scan_mod.scan(args.index_dir, queries=args.query or None,
                            limit=args.limit, dry_run=args.dry_run,
                            recheck_days=args.recheck_days,
                            allow_mismatch=args.allow_mismatch,
                            allow_core_since=args.allow_core_since)
    by_outcome: dict[str, int] = {}
    for result in results:
        by_outcome[result.outcome] = by_outcome.get(result.outcome, 0) + 1
    print(f"\n{len(results)} candidates: " +
          ", ".join(f"{count} {outcome}" for outcome, count in sorted(by_outcome.items())))
    if args.dry_run:
        print("(dry run: nothing written)")
    return 0


def _cmd_advisory_new(args: argparse.Namespace) -> int:
    from .advisory import ADVISORIES_RELPATH, next_id
    year = int(args.year) if args.year else datetime.datetime.now(datetime.UTC).year
    advisory_id = next_id(args.index_dir, year)
    out_path = Path(args.index_dir) / ADVISORIES_RELPATH / f"{advisory_id}.yml"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    kind = getattr(args, "kind", None) or "security"
    scaffold = {
        "id": advisory_id,
        "component": args.component,
        # Stated on purpose: a mistyped component looks the same as a
        # plugin the registry does not list (camp-tools#100).
        **({"unlisted": True} if getattr(args, "unlisted", False) else {}),
        "kind": kind,
        "title": args.title or "TODO: one-line summary",
        "severity": args.severity,
        "affected-versions": args.affected or "<0.0.1",
    }
    # Withdrawals (RFC §5.3, AUTHORS.md "Withdrawing a version") set both
    # from the command line so the operator edits only the description
    # (camp-tools#58). Key order follows the advisory schema. A withdrawal
    # always revokes (camp-tools#98).
    if getattr(args, "fixed_in", None):
        scaffold["fixed-in"] = args.fixed_in
    scaffold["revoke"] = bool(getattr(args, "revoke", False)) or kind == "withdrawal"
    scaffold["published"] = now
    scaffold["description"] = "TODO: impact and what administrators should do.\n"
    if getattr(args, "unlisted", False):
        # No plugin page says where this plugin comes from, so the advisory
        # does; validate-advisory refuses the empty list.
        scaffold["references"] = []
    with open(out_path, "w") as f:
        yaml.safe_dump(scaffold, f, sort_keys=False, allow_unicode=True)
    print(f"scaffolded {out_path}")
    print("edit it, then run: camp validate-advisory " + str(out_path))
    return 0


def _cmd_validate_advisory(args: argparse.Namespace) -> int:
    from .advisory import validate_advisory
    failed = False
    for path in args.advisories:
        problems = validate_advisory(path, index_dir=args.index_dir)
        if problems:
            failed = True
            print(f"FAIL {path}")
            for problem in problems:
                print(f"  - {problem}")
        else:
            print(f"ok   {path}")
    return 1 if failed else 0


def _cmd_scan_gitlab(args: argparse.Namespace) -> int:
    from . import scan as scan_mod
    results = scan_mod.scan_gitlab(args.index_dir, terms=args.term or None,
                                   limit=args.limit, dry_run=args.dry_run,
                                   recheck_days=args.recheck_days,
                                   allow_mismatch=args.allow_mismatch,
                                   projects=args.project or None,
                                   allow_core_since=args.allow_core_since)
    by_outcome: dict[str, int] = {}
    for result in results:
        by_outcome[result.outcome] = by_outcome.get(result.outcome, 0) + 1
    print(f"\n{len(results)} candidates: " +
          ", ".join(f"{count} {outcome}" for outcome, count in sorted(by_outcome.items())))
    if args.dry_run:
        print("(dry run: nothing written)")
    return 0


def _cmd_backfill_supported_range(args: argparse.Namespace) -> int:
    from . import supportedrange
    stats = supportedrange.backfill(args.index_dir, dry_run=args.dry_run)
    print(f"{stats['written']} records given a range, {stats['requires-only']} declare "
          f"no range, {stats['already']} already had one, {stats['unreachable']} "
          f"unreachable" + (" (dry run, nothing written)" if args.dry_run else ""))
    return 0


def _cmd_backfill_maturity(args: argparse.Namespace) -> int:
    from . import supportedrange
    stats = supportedrange.backfill(args.index_dir, dry_run=args.dry_run,
                                    field="maturity")
    print(f"{stats['written']} records given a maturity, {stats['requires-only']} declare "
          f"none (stable), {stats['already']} already had one, {stats['unreachable']} "
          f"unreachable" + (" (dry run, nothing written)" if args.dry_run else ""))
    return 0


def _cmd_check_moodle_branches(args: argparse.Namespace) -> int:
    from .moodleversions import check_upstream
    findings = check_upstream()
    if not findings:
        print("moodle branches: table is current with upstream")
        return 0
    print("Moodle branch table needs a human edit (camp/moodleversions.py):",
          file=sys.stderr)
    for f in findings:
        kind = {"stable": "new stable branch upstream",
                "prerelease": "main is at beta or later: admit as pre-release",
                "promote": "stable branch now exists: promote the pre-release row",
                }.get(f.get("kind", "stable"), "")
        print(f"  {f['name']} (code {f['code']}) — {kind}; suggested row:\n{f['row']}",
              file=sys.stderr)
    return 1


def _cmd_check_standard_plugins(args: argparse.Namespace) -> int:
    from . import standardplugins
    fresh = standardplugins.build_table(log=lambda m: print(m, file=sys.stderr))
    if args.write:
        standardplugins.write_table(fresh)
        print(f"wrote {standardplugins.DATA_PATH} "
              f"({len(fresh['components'])} components, "
              f"{len(fresh['branches'])} branches)")
        return 0
    committed = standardplugins.load()
    if committed == fresh:
        print("standard-plugins table: current with upstream")
        return 0
    old, new = committed["components"], fresh["components"]
    print("standard-plugins table DRIFTED from upstream — review and refresh "
          "with 'camp check-standard-plugins --write':", file=sys.stderr)
    for name in sorted(set(old) ^ set(new)):
        print(f"  {'+' if name in new else '-'} {name}", file=sys.stderr)
    for name in sorted(set(old) & set(new)):
        if old[name] != new[name]:
            print(f"  ~ {name}: {old[name]} -> {new[name]}", file=sys.stderr)
    return 1


def _cmd_check_name(args: argparse.Namespace) -> int:
    from .names import name_report
    for component in args.components:
        facts = name_report(args.index_dir, component)
        print(f"{component}:")
        if not facts:
            print("  free — no listing, no removal record, no directory "
                  "history, not a core component")
        for kind, text in facts:
            print(f"  {kind:12s} {text}")
    return 0


def _cmd_build_directory_map(args: argparse.Namespace) -> int:
    from . import directorymap
    table = directorymap.build_map(args.pluglist)
    if args.merge:
        table, stats = directorymap.merge_map(directorymap.load(), table,
                                              accept=set(args.accept or []))
        print(f"merge: {len(stats['added'])} added, {len(stats['kept'])} kept "
              f"(no longer in the directory), {len(stats['applied'])} changed "
              f"anchors applied, {len(stats['held'])} held for review")
        for comp, old, new in stats["applied"]:
            print(f"  applied {comp}: {old} -> {new}")
        for comp, old, new in stats["held"]:
            print(f"  HELD {comp}: {old} -> {new}  (pass --accept {comp} to apply)",
                  file=sys.stderr)
    if args.dry_run:
        print(f"(dry run) {len(table['components'])} components; nothing written")
        return 0
    directorymap.write_map(table)
    print(f"wrote {directorymap.DATA_PATH} "
          f"({len(table['components'])} components)")
    return 0


def _cmd_check_plugin_types(args: argparse.Namespace) -> int:
    from . import plugintypes
    fresh = plugintypes.build_table(log=lambda m: print(m, file=sys.stderr))
    if args.write:
        plugintypes.write_table(fresh)
        print(f"wrote {plugintypes.DATA_PATH} "
              f"({len(fresh['types'])} types, "
              f"{len(fresh['branches'])} branches)")
        return 0
    committed = plugintypes.load()
    if committed == fresh:
        print("plugin-types table: current with upstream")
        return 0
    old, new = committed["types"], fresh["types"]
    print("plugin-types table DRIFTED from upstream — review and refresh "
          "with 'camp check-plugin-types --write':", file=sys.stderr)
    for name in sorted(set(old) ^ set(new)):
        print(f"  {'+' if name in new else '-'} {name}", file=sys.stderr)
    for name in sorted(set(old) & set(new)):
        if old[name] != new[name]:
            print(f"  ~ {name}: {old[name]} -> {new[name]}", file=sys.stderr)
    return 1


def _cmd_enrich(args: argparse.Namespace) -> int:
    from .scan import enrich
    enrich(args.index_dir, limit=args.limit, force=args.force,
           readme=not args.no_readme, stale_days=args.stale_days)
    return 0


def _cmd_recheck_licenses(args: argparse.Namespace) -> int:
    from .scan import recheck_noassertion
    results = recheck_noassertion(args.index_dir, dry_run=args.dry_run,
                                  allow_core_since=args.allow_core_since)
    by_outcome: dict[str, int] = {}
    for result in results:
        by_outcome[result.outcome] = by_outcome.get(result.outcome, 0) + 1
    print(f"\n{len(results)} re-checked: " +
          ", ".join(f"{count} {outcome}" for outcome, count in sorted(by_outcome.items())))
    if args.dry_run:
        print("(dry run: nothing written)")
    return 0


def _cmd_crosscheck_directory(args: argparse.Namespace) -> int:
    from .crosscheck import crosscheck, load_pluglist, write_reports
    pluglist = load_pluglist(args.pluglist)
    print(f"{len(pluglist)} directory components with usable VCS URLs",
          file=sys.stderr)
    classes = crosscheck(args.index_dir, pluglist, probe=not args.no_probe,
                         log=lambda m: print(m, file=sys.stderr))
    write_reports(classes, args.out)
    for name in ("match", "reviewed", "same-owner", "owner-alias",
                 "directory-dead", "shared-history", "independent",
                 "probe-failed", "claimed-differs", "missing",
                 "removed-by-request"):
        print(f"{len(classes[name]):5d} {name}")
    print(f"reports written to {args.out} (match omitted; exceptions only)")
    return 0


def _cmd_dependency_report(args: argparse.Namespace) -> int:
    from .crosscheck import dependency_xref
    xref = dependency_xref(args.index_dir)
    print(f"{len(xref['edges'])} declared dependency edge(s) across the index")
    if xref["unlisted"]:
        print(f"\n{len(xref['unlisted'])} dependency component(s) not in the "
              f"index — seeding candidates with built-in evidence of relevance:")
        for dep, dependents in sorted(xref["unlisted"].items()):
            print(f"  {dep:<40} required by {', '.join(dependents)}")
    if xref["standard"]:
        print(f"\n{len(xref['standard'])} dependency component(s) bundled "
              f"with Moodle core (satisfied by the install itself; not "
              f"seeding candidates):")
        for dep, dependents in sorted(xref["standard"].items()):
            print(f"  {dep:<40} required by {', '.join(dependents)}")
    if xref["unbundled-unlisted"]:
        print(f"\n{len(xref['unbundled-unlisted'])} once-standard "
              f"component(s) core has deleted and the index does not list — "
              f"the unbundling watchlist (triage: seed the ones that "
              f"continue as separately distributed plugins):")
        for dep, last_standard in xref["unbundled-unlisted"]:
            print(f"  {dep:<40} standard through {last_standard}")
    if xref["parents"]:
        print(f"\n{len(xref['parents'])} dependent(s) declaring an apparent "
              f"parent (subplugin-family evidence, camp-tools#16):")
        for component, dep in xref["parents"]:
            print(f"  {component:<40} -> {dep}")
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        with open(out / "dependency-edges.tsv", "w") as fh:
            fh.writelines(f"{c}\t{d}\t{m}\n" for c, d, m in xref["edges"])
        with open(out / "dependency-unlisted.tsv", "w") as fh:
            fh.writelines(f"{d}\t{','.join(deps)}\n"
                          for d, deps in sorted(xref["unlisted"].items()))
        print(f"\nreports written to {out}")
    return 0


def _cmd_org_claim(args: argparse.Namespace) -> int:
    from .orgclaim import ManifestError, load_enrolled, org_claim
    if args.all_enrolled:
        orgs = load_enrolled(args.index_dir)
        if not orgs:
            print("no enrolled organizations")
            return 0
    elif args.org:
        orgs = [args.org]
    else:
        print("error: give an org or --all-enrolled")
        return 2
    exit_code = 0
    for org in orgs:
        try:
            report = org_claim(args.index_dir, org,
                               manifest_repo=args.manifest_repo,
                               dry_run=args.dry_run)
        except ManifestError as exc:
            # An enrolled org's broken/vanished manifest must not block the
            # other orgs' sweep; nothing was changed for this org.
            print(f"{org}: manifest error: {exc}")
            exit_code = 1
            continue
        would = "would " if args.dry_run else ""
        print(f"{org}: {would}claimed {len(report.claimed)}, "
              f"{would}updated {len(report.updated)}"
              + (f": {', '.join(report.claimed + report.updated)}"
                 if report.claimed or report.updated else ""))
        for kind, items in (
                ("NEEDS HUMAN — individually claimed, untouched", report.conflicts),
                ("NEEDS HUMAN — stamped but now excluded, untouched",
                 report.excluded_claimed),
                ("excluded by manifest", report.excluded),
                ("skipped (non-active status)", report.skipped)):
            if items:
                print(f"{org}: {kind}: {', '.join(items)}")
        if report.claimed and not args.dry_run:
            from .scan import fill_repo_ids
            failed = fill_repo_ids(args.index_dir, report.claimed)
            if failed:
                print(f"{org}: source-repo-id failed for: {', '.join(failed)}")
                exit_code = 1
    return exit_code


def _cmd_fill_repo_ids(args: argparse.Namespace) -> int:
    from .scan import fill_repo_ids
    failed = fill_repo_ids(args.index_dir, args.components or None)
    return 1 if failed else 0


def _cmd_refresh_metrics(args: argparse.Namespace) -> int:
    from .scan import refresh_metrics
    failed = refresh_metrics(args.index_dir, args.components)
    done = len(args.components) - len(failed)
    print(f"{done} entr(ies) refreshed"
          + (f"; {len(failed)} failed: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


def _cmd_migrate_metrics(args: argparse.Namespace) -> int:
    from . import metricsfile
    stats = metricsfile.migrate(args.index_dir, dry_run=args.dry_run)
    orphans = metricsfile.orphans(args.index_dir)
    for component in orphans:
        print(f"  ! orphan sidecar: {component} (no entry)", file=sys.stderr)
    if args.check:
        stray = metricsfile.stray_blocks(args.index_dir)
        for component in stray:
            print(f"  ! entry still carries a metrics block: {component}", file=sys.stderr)
        return 1 if (orphans or stray) else 0
    return 0


def _cmd_opt_out(args: argparse.Namespace) -> int:
    from .scan import opt_out
    failed = opt_out(args.index_dir, args.components, reason=args.reason,
                     marker_key=args.marker_key)
    done = len(args.components) - len(failed)
    print(f"{done} listing(s) removed and opted out"
          + (f"; {len(failed)} refused: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


def _cmd_ledger_prune(args: argparse.Namespace) -> int:
    from .scan import ledger_prune
    ledger_prune(args.index_dir, limit=args.limit, dry_run=args.dry_run)
    return 0


def _cmd_reclassify_mismatches(args: argparse.Namespace) -> int:
    from .scan import reclassify_mismatches
    reclassify_mismatches(args.index_dir, dry_run=args.dry_run,
                          prune_gone=not args.no_prune_gone)
    return 0


def _cmd_check_collisions(args: argparse.Namespace) -> int:
    from .scan import check_collisions
    check_collisions(args.index_dir, component=args.component,
                     reclassify=args.reclassify, include_copies=args.copies,
                     dry_run=args.dry_run, include_resolved=args.all)
    # Warn-only by design (NAMESPACE.md): collisions are surfaced for
    # humans, never a gate.
    return 0


def _cmd_resolve_collision(args: argparse.Namespace) -> int:
    from .scan import resolve_collision
    try:
        resolve_collision(args.index_dir, args.repo, args.verdict, args.ref,
                          decided=args.decided, force=args.force)
    except (ValueError, KeyError) as exc:
        print(f"error: {exc.args[0] if exc.args else exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_resolve_review(args: argparse.Namespace) -> int:
    from .scan import resolve_review
    try:
        resolve_review(args.index_dir, args.repo, args.verdict, args.ref,
                       decided=args.decided, force=args.force)
    except (ValueError, KeyError) as exc:
        print(f"error: {exc.args[0] if exc.args else exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_scan_report(args: argparse.Namespace) -> int:
    from .scan import listed_unknown_types, load_ledger, unknown_type_families
    if args.html:
        from . import scanreport
        scanreport.write(args.index_dir, args.html)
        print(f"review page written to {args.html}")
        return 0
    ledger = load_ledger(args.index_dir)
    if not ledger:
        print("scan ledger is empty — run `camp scan` first")
        return 0
    by_outcome: dict[str, list[tuple[str, dict]]] = {}
    for repo, record in ledger.items():
        by_outcome.setdefault(record["outcome"], []).append((repo, record))
    print(f"{len(ledger)} repositories evaluated:")
    for outcome, records in sorted(by_outcome.items()):
        print(f"  {len(records):4d} {outcome}")
    families = unknown_type_families(args.index_dir)
    if families:
        print(f"\n{len(families)} unknown plugin-type prefix(es) awaiting "
              f"family establishment review (camp-tools#16):")
        for prefix, members in families.items():
            print(f"  {prefix} ({len(members)} member(s))")
            for repo, record in members:
                print(f"    {repo:<53} {record['detail']}")
    legacy = listed_unknown_types(args.index_dir)
    if legacy:
        print(f"\n{len(legacy)} unknown plugin-type prefix(es) ALREADY LISTED "
              f"(pre-gate; hygiene queue, camp-index#21) — establish the "
              f"family or route members through removal:")
        for prefix, components in legacy.items():
            if components:
                print(f"  {prefix}: {', '.join(components)}")
            else:
                print(f"  {prefix}: (empty type directory, removable)")
    if args.outcome:
        print()
        for repo, record in sorted(by_outcome.get(args.outcome, [])):
            print(f"  {repo:<55} {record['detail']}  (last checked {record['last-checked']})")
    return 0


def _cmd_unknown_type_families(args: argparse.Namespace) -> int:
    from .scan import unknown_type_families
    for prefix, members in unknown_type_families(args.index_dir).items():
        detail = members[0][1]["detail"]
        repos = ",".join(repo for repo, _ in members)
        print(f"{prefix}\t{len(members)}\t{repos}\t{detail}")
    return 0


def _cmd_ci_deps(args: argparse.Namespace) -> int:
    from .cideps import resolve, tsv_line
    text = Path(args.plugin_dir, "version.php").read_text(errors="replace")
    res = resolve(args.index_dir, text, args.moodle_branch)
    for dep in res.deps:
        print(tsv_line(dep))
    for component in res.bundled:
        print(f"{component}: bundled with Moodle {args.moodle_branch}; nothing to add",
              file=sys.stderr)
    for component, via in res.unlisted:
        print(f"::warning::{component} (needed by {via}) is not listed in the "
              f"index; not installed, so the install may fail on it", file=sys.stderr)
    return 0


def _cmd_parked_families_check(args: argparse.Namespace) -> int:
    from .parkedfamilies import check, tsv_line
    for status in check(args.index_dir):
        if args.all or status.flipped:
            print(tsv_line(status))
    return 0


def _cmd_site(args: argparse.Namespace) -> int:
    from . import site as site_mod
    count = site_mod.generate(args.index_dir, args.base_url.rstrip("/"), args.out_dir,
                              listings_dir=args.listings, checks_dir=args.checks,
                              reviews_source=args.reviews,
                              artifacts_base=(args.artifacts_base or "").rstrip("/") or None,
                              authors_md=args.authors_md,
                              installing_md=args.installing_md)
    print(f"generated site in {args.out_dir} ({count} plugins)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="camp", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("validate", help="validate index entries against schema and invariants")
    p.add_argument("entries", nargs="+")
    p.set_defaults(func=_cmd_validate)

    p = sub.add_parser("validate-listing", help="validate .camp/listing.yml manifests")
    p.add_argument("listings", nargs="+")
    p.set_defaults(func=_cmd_validate_listing)

    p = sub.add_parser("verify", help="rebuild and verify the releases of an entry")
    p.add_argument("entry")
    p.add_argument("--source", help="use a local checkout instead of cloning")
    p.add_argument("--base", help="entry file at the PR base (may not exist for new "
                                  "plugins): releases already in it only have their "
                                  "tag checked, not rebuilt")
    p.set_defaults(func=_cmd_verify)

    p = sub.add_parser("build", help="build a canonical distribution ZIP")
    p.add_argument("repo")
    p.add_argument("tag")
    p.add_argument("component")
    p.add_argument("--out")
    p.set_defaults(func=_cmd_build)

    p = sub.add_parser("release", help="compute and append a release record to an entry")
    p.add_argument("entry")
    p.add_argument("tag")
    p.add_argument("--source", help="use a local checkout instead of cloning")
    p.add_argument("--supported-moodle", help="comma-separated branches, e.g. 4.3,4.4,4.5")
    p.set_defaults(func=_cmd_release)

    p = sub.add_parser("ledger-check", help="enforce the append-only ledger between two entry versions")
    p.add_argument("base", help="entry file at the PR base (may not exist for new plugins)")
    p.add_argument("head", help="entry file at the PR head")
    p.set_defaults(func=_cmd_ledger_check)

    p = sub.add_parser("composer", help="generate Composer packages.json from the index")
    p.add_argument("index_dir")
    p.add_argument("base_url")
    p.add_argument("out")
    p.add_argument("--artifacts-base", help="artifact archive base URL "
                   "(default: <base_url>/artifacts)")
    p.add_argument("--listings", metavar="DIR",
                   help="ingested listing manifests (camp ingest-all --out), the "
                        "source of each package's display name and summary "
                        "(default: the listings/ directory beside <out>, if any)")
    p.add_argument("--no-requirements", action="store_true",
                   help="do not link packages to their parent and declared "
                        "dependencies (D29 switch; the mapping is camp's, "
                        "revisable if HQ defines one)")
    p.set_defaults(func=_cmd_composer)

    for verb, fn, hlp in (
            ("deposit", _cmd_deposit,
             "deposit every ledger release into the append-only archive"),
            ("archive-audit", _cmd_archive_audit,
             "verify the archive holds every ledger release, hash-exact")):
        p = sub.add_parser(verb, help=hlp)
        p.add_argument("index_dir")
        p.add_argument("--bucket", required=True)
        p.add_argument("--endpoint", required=True,
                       help="S3-compatible endpoint hostname")
        if verb == "archive-audit":
            p.add_argument("--lengths-out", metavar="FILE",
                           help="write {artifact path: byte length} JSON for "
                                "`camp tuf sign --artifact-lengths`")
        p.set_defaults(func=fn)

    p = sub.add_parser("rekor", help="build a Rekor transparency-log entry (dry-run unless --submit)")
    p.add_argument("artifact")
    p.add_argument("--key", default="rekor-signing.pem",
                   help="ECDSA P-256 signing key (generated if missing)")
    p.add_argument("--submit", action="store_true",
                   help="actually publish to the public log — PERMANENT")
    p.set_defaults(func=_cmd_rekor)

    p = sub.add_parser("tuf", help="TUF metadata signing over the published file tree")
    tuf_sub = p.add_subparsers(dest="tuf_command", required=True)
    q = tuf_sub.add_parser("init", help="generate role keys (dev/staging)")
    q.add_argument("keys_dir")
    q.add_argument("--root-keys", type=int, default=1)
    q.add_argument("--threshold", type=int, default=1)
    q.set_defaults(func=_cmd_tuf)
    q = tuf_sub.add_parser("sign", help="sign the target tree, writing versioned metadata")
    q.add_argument("targets_dir")
    q.add_argument("keys_dir")
    q.add_argument("metadata_dir")
    q.add_argument("--only", action="append", metavar="RELPATH",
                   help="sign only these files under targets_dir (repeatable; "
                        "default: every file)")
    q.add_argument("--index", metavar="INDEX_DIR",
                   help="also sign every served ledger release as a target "
                        "(ZIPs on the artifact host; needs --artifact-lengths)")
    q.add_argument("--artifact-lengths", metavar="FILE",
                   help="JSON {artifact path: byte length} from "
                        "`camp archive-audit --lengths-out`")
    q.add_argument("--expiry", action="append", metavar="ROLE=DAYS",
                   help="override an online role's expiry, e.g. timestamp=14 "
                        "(repeatable; root is never written here)")
    q.set_defaults(func=_cmd_tuf)
    q = tuf_sub.add_parser("verify", help="client-style verification of metadata + targets")
    q.add_argument("metadata_dir")
    q.add_argument("targets_dir")
    q.add_argument("--missing-ok-suffix", action="append", metavar="SUFFIX",
                   help="targets whose name ends with this may be absent locally "
                        "(the artifact-host ZIPs: .zip); repeatable")
    q.set_defaults(func=_cmd_tuf)
    # root ceremony (host side); stewards sign with pkcs11-tool, not camp
    r = tuf_sub.add_parser("root", help="root ceremony: build, check and assemble the steward-signed root")
    root_sub = r.add_subparsers(dest="root_command", required=True)
    q = root_sub.add_parser("build", help="write the unsigned root, its canonical payload and the steward map")
    q.add_argument("out_dir")
    q.add_argument("--steward", action="append", required=True, metavar="NAME=PUB.pem",
                   help="a steward's public key (repeat per steward)")
    q.add_argument("--online-keys", required=True, metavar="DIR",
                   help="directory holding targets/snapshot/timestamp keys (.pub or .pem)")
    q.add_argument("--threshold", type=int, required=True)
    q.add_argument("--expires-days", type=int, default=365)
    q.add_argument("--previous", metavar="ROOT.json", help="previous root: makes this a rotation")
    q.set_defaults(func=_cmd_tuf)
    q = root_sub.add_parser("check", help="print what a signer confirms before signing")
    q.add_argument("root_json")
    q.add_argument("--stewards", metavar="STEWARDS.json")
    q.add_argument("--previous", metavar="ROOT.json")
    q.set_defaults(func=_cmd_tuf)
    q = root_sub.add_parser("assemble", help="attach steward DER signatures and verify the threshold")
    q.add_argument("out_dir")
    q.add_argument("--sig", action="append", required=True, metavar="NAME=FILE.sig")
    q.add_argument("--previous", metavar="ROOT.json", help="previous root: its threshold must hold too")
    q.set_defaults(func=_cmd_tuf)

    p = sub.add_parser("scan-malware", help="malware-scan an artifact or an entry's latest release")
    p.add_argument("path", nargs="?", help="ZIP or directory to scan")
    p.add_argument("--entry", help="index entry: rebuild latest release and scan it")
    p.add_argument("--source", help="local checkout for --entry (skips cloning)")
    p.add_argument("--require-engine", action="store_true",
                   help="fail if no scan engine is available (CI mode)")
    p.set_defaults(func=_cmd_scan_malware)

    p = sub.add_parser("checks",
                       help="static code-check summaries for released plugins (the prechecker)")
    p.add_argument("index_dir")
    p.add_argument("out_dir")
    p.add_argument("--reuse", help="previous publish's checks (URL base or dir); "
                   "commit-matched summaries are reused instead of recomputed")
    p.add_argument("--moodle-rig",
                   help="Moodle checkout with node_modules installed; enables "
                        "the AMD rebuild-and-diff verdict (camp-tools#4). "
                        "Omitted: the rebuild records nothing, never guesses")
    p.add_argument("--store", help="committed checks store to read first "
                   "(default: <index_dir>/checks, camp-index#532)")
    p.set_defaults(func=_cmd_checks)

    p = sub.add_parser("checks-refresh",
                       help="fill and age the committed checks store (<index>/checks): "
                            "missing summaries first, then facets behind their "
                            "checker version, up to --budget releases (camp-tools#79)")
    p.add_argument("index_dir")
    p.add_argument("--budget", type=int, help="releases to compute this run (default: all)")
    p.add_argument("--moodle-rig", help="as for `checks`")
    p.add_argument("--reuse", help="previously published /checks base URL or dir: "
                   "documents the store lacks are imported, not recomputed")
    p.set_defaults(func=_cmd_checks_refresh)

    p = sub.add_parser("ingest-all",
                       help="ingest listings for every released entry (one clone "
                       "each; --reuse skips entries unchanged since the last publish)")
    p.add_argument("index_dir")
    p.add_argument("--out", required=True)
    p.add_argument("--reuse", help="the live site's base URL (or a prior dist dir)")
    p.set_defaults(func=_cmd_ingest_all)

    p = sub.add_parser("artifacts",
                       help="materialize every ledger release's canonical ZIP (rebuild + hash-gate)")
    p.add_argument("index_dir")
    p.add_argument("out_dir")
    p.set_defaults(func=_cmd_artifacts)

    p = sub.add_parser("scaffold", help="scaffold .camp/listing.yml + .gitattributes in a plugin repo")
    p.add_argument("source_dir")
    p.add_argument("--component", help="frankenstyle name (default: read from version.php)")
    p.add_argument("--check", action="store_true", help="report what's missing without writing")
    p.set_defaults(func=_cmd_scaffold)

    p = sub.add_parser("lint-labels", help="heuristic disclosure-label check over plugin source")
    p.add_argument("source_dir")
    p.add_argument("--declared", help="comma-separated declared labels to compare against")
    p.add_argument("--strict", action="store_true", help="exit 1 on possible misdeclaration")
    p.set_defaults(func=_cmd_lint_labels)

    p = sub.add_parser("audit", help="basic security lint over plugin source (warn-only)")
    p.add_argument("source_dir")
    p.add_argument("--strict", action="store_true", help="exit 1 when findings exist")
    p.set_defaults(func=_cmd_audit)

    p = sub.add_parser("ingest", help="ingest .camp/listing.yml (+screenshots) at the released commit")
    p.add_argument("entries", nargs="+")
    p.add_argument("--source", help="local checkout to read from instead of cloning (single entry only)")
    p.add_argument("--out", default="dist/listings", help="output listings directory")
    p.set_defaults(func=_cmd_ingest)

    p = sub.add_parser("scan", help="discover Moodle plugins on GitHub and write Tier 0 entries")
    p.add_argument("index_dir")
    p.add_argument("--query", action="append",
                   help="GitHub search query (repeatable; default: topic + naming convention)")
    p.add_argument("--limit", type=int, default=30, help="max results per query (default 30)")
    p.add_argument("--dry-run", action="store_true", help="report without writing entries")
    p.add_argument("--recheck-days", type=int, default=30,
                   help="re-evaluate ledger-rejected repos older than this (0 = always recheck)")
    p.add_argument("--allow-mismatch", action="store_true",
                   help="lift the repository-name gate for this targeted run: the "
                        "human sign-off of a seed request (RFC §8, camp-tools#60)")
    p.add_argument("--allow-core-since", action="store_true",
                   help="lift the core-since park for this targeted run: the "
                        "human sign-off that this repository is the canonical "
                        "pre-integration source for older Moodle versions "
                        "(camp-tools#68); pure-core components stay refused")
    p.set_defaults(func=_cmd_scan)

    p = sub.add_parser("advisory", help="scaffold an advisory (RFC §5.3)")
    p.add_argument("index_dir")
    p.add_argument("component")
    p.add_argument("--kind", choices=["security", "withdrawal"], default="security",
                   help="security: a vulnerability in the plugin's code (the "
                        "default). withdrawal: a release taken out of "
                        "installation for another reason; implies --revoke")
    p.add_argument("--severity", choices=["low", "medium", "high", "critical"], required=True)
    p.add_argument("--title")
    p.add_argument("--affected", help='constraint, e.g. ">=1.0,<1.4.2"')
    p.add_argument("--year", help="advisory-id year (default: current)")
    p.add_argument("--unlisted", action="store_true",
                   help="the registry does not list this plugin: the component "
                        "has no index entry. Needs references, cannot revoke")
    p.add_argument("--revoke", action="store_true",
                   help="withdraw the affected versions from installation channels")
    p.add_argument("--fixed-in", dest="fixed_in", metavar="VERSION",
                   help="the version that supersedes the affected ones")
    p.set_defaults(func=_cmd_advisory_new)

    p = sub.add_parser("validate-advisory", help="validate advisory files")
    p.add_argument("advisories", nargs="+")
    p.add_argument("--index-dir", help="also cross-check against this index: the component "
                   "has an entry, or the advisory says unlisted: true")
    p.set_defaults(func=_cmd_validate_advisory)

    p = sub.add_parser("scan-gitlab", help="discover Moodle plugins on GitLab.com and write Tier 0 entries")
    p.add_argument("index_dir")
    p.add_argument("--term", action="append",
                   help="GitLab project search term (repeatable; default: frankenstyle prefixes)")
    p.add_argument("--project", action="append", metavar="GROUP/NAME",
                   help="look one project up by path instead of searching "
                        "(repeatable; targeted seeds). Search matches project "
                        "names, not namespace paths, so a seed request's URL "
                        "goes here. Given alone, no sweep runs.")
    p.add_argument("--limit", type=int, default=50, help="max results per term (default 50)")
    p.add_argument("--dry-run", action="store_true", help="report without writing entries")
    p.add_argument("--recheck-days", type=int, default=30,
                   help="re-evaluate ledger-rejected repos older than this (0 = always recheck)")
    p.add_argument("--allow-mismatch", action="store_true",
                   help="lift the repository-name gate for this targeted run: the "
                        "human sign-off of a seed request (RFC §8, camp-tools#60)")
    p.add_argument("--allow-core-since", action="store_true",
                   help="lift the core-since park for this targeted run: the "
                        "human sign-off that this repository is the canonical "
                        "pre-integration source for older Moodle versions "
                        "(camp-tools#68); pure-core components stay refused")
    p.set_defaults(func=_cmd_scan_gitlab)

    p = sub.add_parser("backfill-supported-range",
                       help="record the declared $plugin->supported range on "
                            "release records that predate the field, read "
                            "from version.php at each pinned commit "
                            "(camp-tools#64)")
    p.add_argument("index_dir")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=_cmd_backfill_supported_range)

    p = sub.add_parser("backfill-maturity",
                       help="record $plugin->maturity on release records that "
                            "predate the field, read from version.php at each "
                            "pinned commit (camp-tools#67)")
    p.add_argument("index_dir")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=_cmd_backfill_maturity)

    p = sub.add_parser("check-moodle-branches",
                       help="fail if Moodle has stable branches our table lacks")
    p.set_defaults(func=_cmd_check_moodle_branches)

    p = sub.add_parser("enrich",
                       help="backfill/refresh Tier 0 metrics + README-derived summaries")
    p.add_argument("index_dir")
    p.add_argument("--limit", type=int, default=None,
                   help="cap repos contacted (for sampling); default: all un-enriched entries")
    p.add_argument("--force", action="store_true",
                   help="refresh entries even if they already have metrics/summary")
    p.add_argument("--no-readme", action="store_true",
                   help="skip the README summary fallback (metrics only)")
    p.add_argument("--stale-days", type=int, default=None,
                   help="also refresh entries whose metrics are older than "
                   "this many days (rolling refresh; combine with --limit)")
    p.set_defaults(func=_cmd_enrich)

    p = sub.add_parser("recheck-licenses",
                       help="re-check NOASSERTION rejections by classifying license file text")
    p.add_argument("index_dir")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--allow-core-since", action="store_true",
                   help="lift the core-since park for this targeted run: the "
                        "human sign-off that this repository is the canonical "
                        "pre-integration source for older Moodle versions "
                        "(camp-tools#68); pure-core components stay refused")
    p.set_defaults(func=_cmd_recheck_licenses)

    p = sub.add_parser("crosscheck-directory",
                       help="classify entry sources against the old "
                            "moodle.org directory's VCS URLs (camp-tools#14); "
                            "reports only, never repoints")
    p.add_argument("index_dir")
    p.add_argument("--pluglist",
                   default="https://download.moodle.org/api/1.3/pluglist.php",
                   help="pluglist JSON path or URL")
    p.add_argument("--out", default="crosscheck-report",
                   help="directory for the per-class TSV reports")
    p.add_argument("--no-probe", action="store_true",
                   help="skip liveness/history probes (fast, coarse)")
    p.set_defaults(func=_cmd_crosscheck_directory)

    p = sub.add_parser("check-standard-plugins",
                       help="check the committed Moodle-standard-components "
                            "table against upstream lib/plugins.json per "
                            "branch (camp-tools#25); --write refreshes it")
    p.add_argument("--write", action="store_true",
                   help="rewrite camp/standardplugins.json from upstream")
    p.set_defaults(func=_cmd_check_standard_plugins)

    p = sub.add_parser("ci-deps",
                       help="TSV of listed plugins to install beside a plugin "
                            "under moodle-plugin-ci test (component, source, "
                            "ref, needed-by): its version.php dependencies and "
                            "third-party parent, transitively, minus what "
                            "Moodle bundles on the branch (camp-tools#50)")
    p.add_argument("index_dir")
    p.add_argument("plugin_dir", help="checkout of the plugin under test (version.php at its root)")
    p.add_argument("--moodle-branch", required=True,
                   help="branch under test: MOODLE_405_STABLE or 4.5")
    p.set_defaults(func=_cmd_ci_deps)

    p = sub.add_parser("parked-families-check",
                       help="TSV of parked family prefixes whose gate has "
                            "flipped (the watched repository now declares "
                            "the type and the parent is listed): prefix, "
                            "parent, issue, declaring repos, state (drives "
                            "the scan workflow's issue reopen, camp-tools#49)")
    p.add_argument("index_dir")
    p.add_argument("--all", action="store_true",
                   help="print every parked prefix with its state, not only flipped ones")
    p.set_defaults(func=_cmd_parked_families_check)

    p = sub.add_parser("unknown-type-families",
                       help="TSV of unknown-plugin-type prefixes awaiting "
                            "family establishment review, one line per "
                            "prefix (drives the scan workflow's per-family "
                            "issue filing, camp-tools#16)")
    p.add_argument("index_dir")
    p.set_defaults(func=_cmd_unknown_type_families)

    p = sub.add_parser("check-name",
                       help="is this component name in use, or has it ever "
                            "been — aggregated across listings, removals, "
                            "the old directory, Moodle core and the "
                            "plugin-type registry (camp-tools#33)")
    p.add_argument("index_dir")
    p.add_argument("components", nargs="+")
    p.set_defaults(func=_cmd_check_name)

    p = sub.add_parser("build-directory-map",
                       help="regenerate the frozen component-to-repository "
                            "map from a moodle.org pluglist snapshot "
                            "(camp-tools#30); the committed JSON is the "
                            "durable artifact")
    p.add_argument("pluglist", help="pluglist JSON path or URL")
    p.add_argument("--merge", action="store_true",
                   help="fold the pluglist into the committed map instead of "
                        "replacing it: keep anchors the directory dropped, add "
                        "new ones, hold re-pointed ones unless --accept'ed "
                        "(camp-tools#66)")
    p.add_argument("--accept", action="append", metavar="COMPONENT",
                   help="with --merge: apply the directory's new repository "
                        "for this component (repeatable)")
    p.add_argument("--dry-run", action="store_true", help="report, write nothing")
    p.set_defaults(func=_cmd_build_directory_map)

    p = sub.add_parser("check-plugin-types",
                       help="check the committed plugin-type table against "
                            "upstream lib/components.json and core "
                            "db/subplugins.json per branch (camp-tools#16); "
                            "--write refreshes it")
    p.add_argument("--write", action="store_true",
                   help="rewrite camp/plugintypes.json from upstream")
    p.set_defaults(func=_cmd_check_plugin_types)

    p = sub.add_parser("dependency-report",
                       help="cross-reference declared plugin dependencies "
                            "against the index: unlisted dependencies are "
                            "seeding candidates, parent-declaring dependents "
                            "are subplugin-family evidence (camp-tools#20)")
    p.add_argument("index_dir")
    p.add_argument("--out", default=None,
                   help="directory for TSV reports (edges + unlisted)")
    p.set_defaults(func=_cmd_dependency_report)

    p = sub.add_parser("refresh-metrics",
                       help="immediately re-fetch upstream metrics for named "
                            "entries (use after a source repoint; camp-tools#9)")
    p.add_argument("index_dir")
    p.add_argument("components", nargs="+",
                   help="frankenstyle component names to refresh")
    p.set_defaults(func=_cmd_refresh_metrics)

    p = sub.add_parser("org-claim",
                       help="claim an organization's unclaimed listed entries "
                            "from its <org>/camp-claim manifest; "
                            "already-claimed entries are reported, never touched")
    p.add_argument("index_dir")
    p.add_argument("org", nargs="?", help="GitHub organization login")
    p.add_argument("--all-enrolled", action="store_true",
                   help="sweep every org in discovery/org-claims.yml "
                        "(the watch workflow's mode)")
    p.add_argument("--manifest-repo", default="camp-claim",
                   help="manifest repository name (default: camp-claim)")
    p.add_argument("--dry-run", action="store_true",
                   help="report what would change without writing")
    p.set_defaults(func=_cmd_org_claim)

    p = sub.add_parser("fill-repo-ids",
                       help="record claimed entries' permanent numeric source "
                            "repo id as source-repo-id, the OIDC publishing "
                            "identity anchor (camp-index#66); no components = "
                            "backfill every Tier 1+ entry missing the field")
    p.add_argument("index_dir")
    p.add_argument("components", nargs="*",
                   help="components to (re-)resolve, overwriting — the "
                        "source-repoint case; omit for the backfill sweep")
    p.set_defaults(func=_cmd_fill_repo_ids)

    p = sub.add_parser("migrate-metrics",
                       help="move entries' metrics blocks into metrics/<type>/<component>.yml sidecars (camp-tools#70)")
    p.add_argument("index_dir")
    p.add_argument("--dry-run", action="store_true", help="count only; write nothing")
    p.add_argument("--check", action="store_true",
                   help="exit 1 when any entry still carries a block or any sidecar has no entry")
    p.set_defaults(func=_cmd_migrate_metrics)

    p = sub.add_parser("opt-out",
                       help="remove discovered Tier 0 listings at maintainer "
                            "request; the repos are permanently opted out of "
                            "discovery (RFC §4.4)")
    p.add_argument("index_dir")
    p.add_argument("components", nargs="+",
                   help="frankenstyle component names to remove")
    p.add_argument("--reason", default="",
                   help="recorded in the ledger detail, e.g. 'camp-index#42'")
    p.add_argument("--marker-key", default=None, metavar="OWNER/NAME",
                   help="ledger key for the opted-out marker when another "
                        "listed entry shares the source (a renamed "
                        "repository: pass the old path); one component only "
                        "(camp-tools#87)")
    p.set_defaults(func=_cmd_opt_out)

    p = sub.add_parser("ledger-prune",
                       help="rolling pass: drop scan-ledger records whose repository is "
                            "gone or renamed (camp-tools#61)")
    p.add_argument("index_dir")
    p.add_argument("--limit", type=int, default=1500,
                   help="records probed this run, oldest probe first (default 1500)")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=_cmd_ledger_prune)

    p = sub.add_parser("reclassify-mismatches",
                       help="one-off: move legacy needs-review name mismatches to the "
                            "name-mismatch rejection, applying the mechanical rules "
                            "first (camp-tools#60)")
    p.add_argument("index_dir")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-prune-gone", action="store_true",
                   help="skip the per-repository existence check")
    p.set_defaults(func=_cmd_reclassify_mismatches)

    p = sub.add_parser("check-collisions",
                       help="report component-name collisions recorded in the scan ledger")
    p.add_argument("index_dir")
    p.add_argument("--component", help="only report entries for this component")
    p.add_argument("--copies", action="store_true",
                   help="also list detached copies (shared-history repos)")
    p.add_argument("--reclassify", action="store_true",
                   help="backfill legacy 'exists' entries whose repo differs "
                        "from the listing source (writes the ledger)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--all", action="store_true",
                   help="also list collisions that carry a recorded verdict "
                        "(hidden by default so claim-time CI stops routing them)")
    p.set_defaults(func=_cmd_check_collisions)

    p = sub.add_parser("resolve-review",
                       help="record a human verdict on a needs-review ledger "
                            "record (camp-tools#68): declined keeps it out of "
                            "the sweep while its reason is unchanged")
    p.add_argument("index_dir")
    p.add_argument("repo", help="ledger key, e.g. someone/moodle-local_example")
    p.add_argument("--verdict", required=True, choices=["declined", "listed"])
    p.add_argument("--ref", required=True,
                   help="public issue or PR URL where the decision is written down")
    p.add_argument("--decided", help="decision date YYYY-MM-DD (default: today)")
    p.add_argument("--force", action="store_true", help="replace an existing verdict")
    p.set_defaults(func=_cmd_resolve_review)

    p = sub.add_parser("resolve-collision",
                       help="record a human verdict on a name-collision ledger "
                            "record (camp-tools#57)")
    p.add_argument("index_dir")
    p.add_argument("repo", help="ledger key, e.g. someone/moodle-local_example")
    p.add_argument("--verdict", required=True,
                   choices=("copy-of-listed", "dispute-lost", "dispute-won"),
                   help="copy-of-listed: a copy or re-upload of the listed plugin; "
                        "dispute-lost / dispute-won: a NAMESPACE.md name-dispute "
                        "decided against / for this repository")
    p.add_argument("--ref", required=True,
                   help="URL of the issue or pull request where the decision is written down")
    p.add_argument("--decided", help="decision date YYYY-MM-DD (default: today)")
    p.add_argument("--force", action="store_true",
                   help="replace an existing verdict")
    p.set_defaults(func=_cmd_resolve_collision)

    p = sub.add_parser("scan-report", help="summarize the scan ledger (rejections and why)")
    p.add_argument("--html", metavar="FILE",
                   help="write a self-contained operator review page instead "
                        "of the terminal summary (camp-tools#31)")
    p.add_argument("index_dir")
    p.add_argument("--outcome", help="list all repos with this outcome (e.g. bad-license)")
    p.set_defaults(func=_cmd_scan_report)

    p = sub.add_parser("site", help="generate the static browse/detail website from the index")
    p.add_argument("index_dir")
    p.add_argument("base_url")
    p.add_argument("out_dir")
    p.add_argument("--listings", help="directory of <component>.yml listing manifests "
                                      "(preview flag until release-time ingestion lands)")
    p.add_argument("--checks", help="directory of code-check summaries (camp checks)")
    p.add_argument("--reviews", help="published security-reviews feed to render "
                   "(URL or local path; omit to render no review chips)")
    p.add_argument("--artifacts-base", help="artifact archive base URL "
                   "(default: <base_url>/artifacts)")
    p.add_argument("--authors-md", help="path to camp-docs AUTHORS.md; "
                   "rendered as /authors.html (omit for a stub linking GitHub)")
    p.add_argument("--installing-md", help="path to camp-docs INSTALLING.md; "
                   "rendered as /install.html (omit for a stub linking GitHub)")
    p.set_defaults(func=_cmd_site)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
