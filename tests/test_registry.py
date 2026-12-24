"""Registry invariants: validation, ledger immutability, composer/site output."""

import json

import yaml

from camp.cli import main
from camp.composer import generate as composer_generate
from camp.site import generate as site_generate
from camp.validate import validate_entry


def _mutate(entry_path, fn):
    """Edit the entry as one document, metrics included: the block is read
    from and written back to the sidecar (camp-tools#70)."""
    from camp import metricsfile
    index_dir = entry_path.parent.parent.parent
    entry = metricsfile.attach(index_dir, yaml.safe_load(entry_path.read_text()))
    fn(entry)
    metricsfile.save_entry(index_dir, entry_path, entry)
    return entry


def test_valid_entry_passes(entry_path):
    assert validate_entry(entry_path) == []


def test_bad_component_rejected(entry_path):
    _mutate(entry_path, lambda e: e.update(component="NotValid"))
    assert validate_entry(entry_path)


def test_tier0_with_releases_rejected(entry_path):
    _mutate(entry_path, lambda e: e.update(tier=0))
    assert any("releases" in p and "empty" in p for p in validate_entry(entry_path))


def test_tier1_claimed_with_releases_rejected(entry_path):
    _mutate(entry_path, lambda e: e.update(tier=1))
    assert any("releases" in p and "empty" in p for p in validate_entry(entry_path))


def test_tier1_claimed_without_releases_valid(entry_path):
    _mutate(entry_path, lambda e: e.update(tier=1, releases=[]))
    assert validate_entry(entry_path) == []


def test_tier1_up_requires_labels_and_contact(entry_path):
    def strip(entry):
        del entry["labels"]
        del entry["security-contact"]
    _mutate(entry_path, strip)
    problems = validate_entry(entry_path)
    assert any("labels" in p for p in problems)
    assert any("security-contact" in p for p in problems)


def test_security_contact_rejects_placeholders(entry_path):
    # "none" satisfied the old minLength floor but is not a contact;
    # the field must be an email address or an http(s) URL.
    for bad in ("none", "n/a", "ask in the forum"):
        _mutate(entry_path, lambda e, b=bad: e.update({"security-contact": b}))
        assert any("security-contact" in p for p in validate_entry(entry_path)), bad


def test_security_contact_accepts_email_and_url(entry_path):
    for good in ("security@example.org",
                 "https://github.com/o/r/security/advisories/new"):
        _mutate(entry_path, lambda e, g=good: e.update({"security-contact": g}))
        assert validate_entry(entry_path) == [], good


def test_tier0_needs_no_labels(entry_path):
    def make_tier0(entry):
        entry["tier"] = 0
        entry["releases"] = []
        del entry["labels"]
        del entry["security-contact"]
    _mutate(entry_path, make_tier0)
    assert validate_entry(entry_path) == []


def test_release_flips_claimed_to_verified(entry_path, plugin_repo):
    def make_claimed(entry):
        entry["tier"] = 1
        entry["releases"] = []
    _mutate(entry_path, make_claimed)
    assert main(["release", str(entry_path), "v1.0.0",
                 "--source", str(plugin_repo), "--supported-moodle", "4.5,5.0"]) == 0
    entry = yaml.safe_load(entry_path.read_text())
    assert entry["tier"] == 2
    assert validate_entry(entry_path) == []


def test_release_warns_when_override_disagrees_with_version_php(
        entry_path, plugin_repo, capsys):
    # fixture version.php has requires→4.5 and no $plugin->supported, so
    # the derivation says ["4.5"]; the explicit "4.5,5.0" disagrees
    _mutate(entry_path, lambda e: e.update(releases=[]))
    assert main(["release", str(entry_path), "v1.0.0",
                 "--source", str(plugin_repo), "--supported-moodle", "4.5,5.0"]) == 0
    err = capsys.readouterr().err
    assert "disagrees with version.php" in err
    entry = yaml.safe_load(entry_path.read_text())
    # warn-only: the override still wins
    assert entry["releases"][0]["supported-moodle"] == ["4.5", "5.0"]


def test_release_no_warning_when_override_matches(entry_path, plugin_repo, capsys):
    _mutate(entry_path, lambda e: e.update(releases=[]))
    assert main(["release", str(entry_path), "v1.0.0",
                 "--source", str(plugin_repo), "--supported-moodle", "4.5"]) == 0
    assert "disagrees" not in capsys.readouterr().err


def test_artifacts_materialize_hash_gated_and_idempotent(index_dir, entry_path, plugin_repo, tmp_path):
    from camp.artifacts import materialize

    _mutate(entry_path, lambda e: e.update(source=str(plugin_repo)))
    out = tmp_path / "artifacts"

    result = materialize(index_dir, out)
    assert result.built == 1 and not result.problems
    entry = yaml.safe_load(entry_path.read_text())
    zip_path = out / "mod_example" / "mod_example-1.0.0.zip"
    import hashlib
    assert hashlib.sha256(zip_path.read_bytes()).hexdigest() == entry["releases"][0]["zip-sha256"]

    # Second run rebuilds nothing.
    result = materialize(index_dir, out)
    assert result.built == 0 and result.kept == 1

    # A ledger hash the rebuild can't reproduce is never shipped.
    _mutate(entry_path, lambda e: e["releases"][0].update({"zip-sha256": "f" * 64}))
    zip_path.unlink()
    result = materialize(index_dir, out)
    assert result.built == 0 and result.problems
    assert not zip_path.exists()


def test_tier_badges_emitted_for_claimed_and_up(index_dir, entry_path, tmp_path):
    from camp.site import generate as site_generate
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out)   # fixture entry is tier 2
    import json
    doc = json.loads((out / "badge" / "mod_example.json").read_text())
    assert doc == {"schemaVersion": 1, "label": "CAMP",
                   "message": "Tier 2 \u00b7 Verified", "color": "#23854f"}
    svg = (out / "badge" / "mod_example.svg").read_text()
    assert "Tier 2" in svg and "<script" not in svg

    _mutate(entry_path, lambda e: e.update(tier=0, releases=[]))
    entry = yaml.safe_load(entry_path.read_text())
    del entry["labels"]; del entry["security-contact"]
    entry_path.write_text(yaml.safe_dump(entry, sort_keys=False))
    out2 = tmp_path / "site2"
    site_generate(index_dir, "https://repo.test", out2)
    assert not (out2 / "badge" / "mod_example.svg").exists()


def test_endpoint_badge_sanitization():
    from camp.badge import sanitize_endpoint_document, allowed_endpoint
    ok = sanitize_endpoint_document(
        b'{"schemaVersion":1,"label":"MDL Shield","message":"A","color":"#22c55e"}')
    assert ok == {"label": "MDL Shield", "message": "A", "color": "#22c55e"}
    # hostile/junk inputs
    assert sanitize_endpoint_document(b"not json") is None
    assert sanitize_endpoint_document(b'{"schemaVersion":2,"label":"x","message":"y"}') is None
    evil = sanitize_endpoint_document(
        b'{"schemaVersion":1,"label":"<script>","message":"x","color":"url(javascript:1)"}')
    assert evil["color"] == "#555"          # unknown color collapses to grey
    assert evil["label"] == "<script>"      # escaped at render, kept as data
    long = sanitize_endpoint_document(
        b'{"schemaVersion":1,"label":"L","message":"' + b"m" * 500 + b'"}')
    assert len(long["message"]) <= 40
    assert allowed_endpoint("https://mdlshield.com/api/badge/x")
    assert not allowed_endpoint("https://evil.example/api/badge/x")
    assert not allowed_endpoint("http://mdlshield.com/api/badge/x")


def test_listing_badges_validated_against_allowlist(tmp_path):
    from camp.validate import validate_listing
    good = tmp_path / "good.yml"
    good.write_text(
        "name: X\nsummary: s\nlabels: [fully-free]\nbadges:\n"
        "- endpoint: https://mdlshield.com/api/badge/mod_x\n")
    assert validate_listing(good) == []
    bad = tmp_path / "bad.yml"
    bad.write_text(
        "name: X\nsummary: s\nlabels: [fully-free]\nbadges:\n"
        "- endpoint: https://evil.example/api/badge/mod_x\n")
    assert any("allowlist" in p for p in validate_listing(bad))


def test_author_badges_rendered_from_stubbed_fetch(index_dir, tmp_path, monkeypatch):
    import camp.badge as badge_mod
    from camp.site import generate as site_generate
    monkeypatch.setattr(badge_mod, "fetch_endpoint",
                        lambda url: {"label": "MDL Shield", "message": "A",
                                     "color": "#22c55e"})
    listings = tmp_path / "listings"
    listings.mkdir()
    # mdlshield endpoints are registry-level now (suppressed here); any other
    # allowlisted host still renders via the author-declared path.
    (listings / "mod_example.yml").write_text(
        "name: Example\nsummary: s\nbadges:\n"
        "- endpoint: https://camp-registry.org/badge/mod_example.json\n"
        "  link: https://camp-registry.org/plugin/mod_example.html\n")
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out, listings_dir=listings)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert "Author badges" in html
    assert "MDL Shield" in html and "#22c55e" in html
    assert "declared by the maintainer" in html


def test_upstream_release_and_drift_shown(index_dir, entry_path, tmp_path):
    from camp.site import generate as site_generate
    _mutate(entry_path, lambda e: e.update(metrics={
        "updated": "2026-07-01T00:00:00Z", "stars": 3, "forks": 1,
        "open-issues": 0, "archived": False, "checked": "2026-07-15",
        "latest-release": {"tag": "v9.9.9", "date": "2026-07-10T00:00:00Z"},
    }))
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert "Upstream release" in html and "v9.9.9" in html
    # fixture ledger tag is v1.0.0, upstream v9.9.9 -> drift banner
    assert "not yet verified" in html
    # the newest upstream version is its own row, not part of the Development
    # run, and links to the host's page for it (camp-tools#59)
    assert '<span class="fk">Upstream release</span><span class="fv"><a class="mono" href="' in html
    assert '/releases/tag/v9.9.9">v9.9.9</a>' in html
    assert "not verified or archived by the registry" in html


UPSTREAM_ATTRIB = "reported by the source platform · not verified or archived by the registry"


def _with_upstream_release(entry_path):
    _mutate(entry_path, lambda e: e.update(metrics={
        "updated": "2026-07-01T00:00:00Z", "stars": 3, "forks": 1,
        "open-issues": 0, "archived": False, "checked": "2026-07-15",
        "latest-release": {"tag": "v9.9.9", "date": "2026-07-10T00:00:00Z"},
    }))


def test_upstream_attribution_stays_inside_its_row(index_dir, entry_path, tmp_path):
    """camp-tools#101: the row's attribution was also printed under the
    summary, where it took the place of the note about the summary."""
    from camp.site import generate as site_generate
    _with_upstream_release(entry_path)
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert html.count(UPSTREAM_ATTRIB) == 1
    assert f'<div class="attrib" style="margin-top:6px">{UPSTREAM_ATTRIB}</div>' in html
    # no listing manifest here, so the note under the summary is still owed
    assert "No listing manifest published yet." in html \
        or "Summary from the source repository" in html


def test_page_with_a_description_has_no_note_and_no_loose_attribution(
        index_dir, entry_path, tmp_path):
    from camp.site import generate as site_generate
    _with_upstream_release(entry_path)
    listings = tmp_path / "listings"
    listings.mkdir()
    (listings / "mod_example.yml").write_text(
        "name: Example\nsummary: One line.\ndescription: The long text.\n")
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out, listings_dir=listings)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert '<h2 class="sect">About</h2>' in html
    assert html.count(UPSTREAM_ATTRIB) == 1
    summary = html.index('<p class="dsummary">One line.</p>')
    assert UPSTREAM_ATTRIB not in html[summary:summary + 400]
    assert "No listing manifest published yet." not in html


def test_repository_facts_name_their_host(index_dir, entry_path, tmp_path):
    # "★ 3 · 5 forks" read as a 3-of-5 rating; the line now says whose
    # numbers these are and spells out "stars" (GitHub counts PRs among
    # open issues, GitLab does not)
    from camp.site import generate as site_generate
    metrics = {"updated": "2026-07-01T00:00:00Z", "stars": 3, "forks": 5,
               "open-issues": 8, "archived": False, "checked": "2026-07-15"}
    _mutate(entry_path, lambda e: e.update(
        source="https://github.com/tester/moodle-mod_example", metrics=metrics))
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert "On GitHub: 3 stars · 5 forks · 8 open issues &amp; PRs" in html
    assert "★" not in html
    assert 'aria-label="On GitHub: 3 stars, 5 forks, 8 open issues and pull requests"' in html
    browse = (out / "index.html").read_text()
    assert "On GitHub: 3 stars · 5 forks · 8 open issues &amp; PRs" in browse
    import json
    rec = json.loads((out / "index.json").read_text())["plugins"][0]
    assert rec["r"] ==1

    _mutate(entry_path, lambda e: e.update(
        source="https://gitlab.com/tester/moodle-mod_example", metrics=metrics))
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert "On GitLab: 3 stars · 5 forks · 8 open issues</span>" in html
    assert "PRs" not in html.split("Development")[1].split("</div>")[0]
    rec = json.loads((out / "index.json").read_text())["plugins"][0]
    assert rec["r"] ==2

    # An OLDER upstream formal release must not warn (tags can outpace
    # releases; only genuinely newer upstream versions are drift).
    _mutate(entry_path, lambda e: e["metrics"].update(
        {"latest-release": {"tag": "v0.5.0"}}))
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert "not yet verified" not in html

    # Nor does a pre-release of the version the registry already has: the
    # fixture ledger tag is v1.0.0, and v1.0.0-rc1 came before it.
    _mutate(entry_path, lambda e: e["metrics"].update(
        {"latest-release": {"tag": "v1.0.0-rc1", "date": "2026-07-10T00:00:00Z"}}))
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert "not yet verified" not in html
    # A pre-release of the next version is newer.
    _mutate(entry_path, lambda e: e["metrics"].update(
        {"latest-release": {"tag": "v1.0.1-rc1", "date": "2026-07-10T00:00:00Z"}}))
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert "not yet verified" in html


def test_code_check_chip_and_badge(index_dir, tmp_path):
    import json
    from camp.site import generate as site_generate
    from camp.checks import chip
    checks = tmp_path / "checks"
    checks.mkdir()
    (checks / "mod_example.json").write_text(json.dumps({
        "component": "mod_example", "checked": "2026-07-16",
        "versions": {"1.0.0": {"tag": "v1.0.0", "commit": "0" * 40,
                               "phplint": True, "errors": 0, "warnings": 7}}}))
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out, checks_dir=checks)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert "Code check" in html and "0 errors · 7 warnings" in html
    badge = (out / "badge" / "mod_example-checks.svg").read_text()
    assert "CAMP check" in badge

    assert chip({"phplint": False}) == ("parse errors", "bad")
    assert chip({"phplint": True, "errors": 3, "warnings": 1})[0] == "3 errors · 1 warnings"
    assert chip({"phplint": True, "errors": 0, "warnings": 0}) == ("clean", "ok")


def test_release_history_multiple_versions_and_revocation(index_dir, entry_path, tmp_path):
    from camp.site import generate as site_generate
    _mutate(entry_path, lambda e: e["releases"].append({**e["releases"][0],
        "version": "2.0.0", "tag": "v2.0.0",
        "published": "2026-03-01T00:00:00Z"}))

    adv_dir = index_dir / "advisories"
    adv_dir.mkdir(parents=True, exist_ok=True)
    (adv_dir / "CAMP-2026-0001.yml").write_text(yaml.safe_dump({
        "id": "CAMP-2026-0001", "component": "mod_example",
        "title": "RCE in old version", "severity": "critical",
        "affected-versions": "<2.0.0", "revoke": True,
        "published": "2026-03-02T00:00:00Z",
        "description": "x"}))

    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    # Newest release drives the rail; both rows render; revoked row has no
    # download and says so.
    assert "mod_example-2.0.0.zip" in html
    assert "revoked" in html
    assert "mod_example-1.0.0.zip" not in html
    # Version picker data rides the page; the revoked release is excluded
    # from the selectable set.
    assert 'id="rel-data"' in html
    # The ledger appends in publication order; a backfilled OLDER version
    # must not become the rail default. 2.0.0 was appended second here but
    # is newest; reverse case: append an older 0.9.0 and recheck.
    _mutate(entry_path, lambda e: e["releases"].append({**e["releases"][0],
        "version": "0.9.0", "tag": "v0.9.0",
        "published": "2026-04-01T00:00:00Z"}))
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert 'id="zip-ver">2.0.0<' in html
    assert '"v": "2.0.0"' in html
    assert '"v": "1.0.0"' not in html


def test_screenshots_rendered_when_ingested(index_dir, tmp_path):
    from camp.site import generate as site_generate
    listings = tmp_path / "listings"
    (listings / "screenshots" / "mod_example").mkdir(parents=True)
    (listings / "screenshots" / "mod_example" / "dashboard.png").write_bytes(b"png")
    (listings / "mod_example.yml").write_text(
        "name: Example\nsummary: s\nlabels: [fully-free]\nscreenshots:\n"
        "- path: pix/dashboard.png\n  caption: The dashboard\n")
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out, listings_dir=listings)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert "/shots/mod_example/dashboard.png" in html
    assert "The dashboard" in html
    assert (out / "shots" / "mod_example" / "dashboard.png").exists()

    # A declared screenshot with no ingested file renders nothing (never a
    # hotlink, never a broken frame).
    (listings / "mod_example.yml").write_text(
        "name: Example\nsummary: s\nlabels: [fully-free]\nscreenshots:\n"
        "- path: pix/missing.png\n")
    site_generate(index_dir, "https://repo.test", out, listings_dir=listings)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert 'class="shots"' not in html
    assert '/shots/' not in html


def test_maintainer_and_ledger_on_detail_page(index_dir, tmp_path):
    from camp.site import generate as site_generate
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert "Maintainer" in html and "tester" in html
    assert "Browse known issues or report a problem" in html
    assert "https://example.org/mod_example/issues" in html
    assert "verification ledger" in html
    assert "Source tagged by maintainer" in html
    assert "planned — TUF signing" in html
    assert "exactly what the\n      maintainer published" in html or "exactly what the" in html


def test_plugins_json_is_the_consolidated_consumer_file(index_dir, entry_path, tmp_path):
    # camp-index#219: one file, full keys, every release with a download URL
    import json
    from camp.site import generate as site_generate
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out,
                  artifacts_base="https://artifacts.test")
    doc = json.loads((out / "plugins.json").read_text())
    assert doc["schema"] == 1 and doc["base-url"] == "https://repo.test"
    assert doc["generated"] == json.loads((out / "version.json").read_text())["built"]
    (plugin,) = doc["plugins"]
    assert plugin["component"] == "mod_example" and plugin["type"] == "mod"
    assert plugin["tier"] == 2 and plugin["status"] == "active"
    assert plugin["source"] == "https://example.org/mod_example"
    assert plugin["maintainers"] == [{"github": "tester"}]
    assert plugin["page"] == "https://repo.test/plugin/mod_example.html"
    assert plugin["latest"] == "1.0.0"
    (release,) = plugin["releases"]
    assert release["download"] == "https://artifacts.test/mod_example/mod_example-1.0.0.zip"
    assert len(release["zip-sha256"]) == 64
    assert release["supported-moodle"] == ["4.5", "5.0"]
    assert release["php-min"] == "8.1.0"

    # a discovered (tier 0) listing is present with an empty release list
    _mutate(entry_path, lambda e: e.update(tier=0, releases=[]))
    site_generate(index_dir, "https://repo.test", out)
    (plugin,) = json.loads((out / "plugins.json").read_text())["plugins"]
    assert plugin["tier"] == 0 and plugin["releases"] == [] and plugin["latest"] is None
    assert plugin["releases"] == []


def test_plugins_json_takes_the_listing_summary_before_the_entrys(
        index_dir, entry_path, tmp_path):
    """camp-tools#99: one order everywhere. The listing's summary is the
    maintainer's own; the entry's is what discovery took from the source
    platform, and stands in when there is no manifest."""
    import json
    from camp.composer import generate as composer_generate
    from camp.site import generate as site_generate
    _mutate(entry_path, lambda e: e.update(summary="Example plugin repository"))
    out = tmp_path / "site"

    site_generate(index_dir, "https://repo.test", out)
    (plugin,) = json.loads((out / "plugins.json").read_text())["plugins"]
    assert plugin["summary"] == "Example plugin repository"
    assert plugin["name"] is None

    listings = tmp_path / "listings"
    listings.mkdir()
    (listings / "mod_example.yml").write_text(yaml.safe_dump(
        {"name": "Example Activity", "summary": "An example plugin for tests.",
         "labels": ["fully-free"]}))
    site_generate(index_dir, "https://repo.test", out, listings_dir=listings)
    (plugin,) = json.loads((out / "plugins.json").read_text())["plugins"]
    assert plugin["summary"] == "An example plugin for tests."
    assert plugin["name"] == "Example Activity"
    # the same text the Composer feed carries as the description
    (versions,) = composer_generate(index_dir, "https://repo.test",
                                    listings_dir=listings)["packages"].values()
    assert versions["1.0.0"]["description"] == plugin["summary"]
    assert "An example plugin for tests." in (out / "plugin" / "mod_example.html").read_text()


def test_plugins_json_omits_revoked_versions(index_dir, tmp_path):
    import json
    from camp.site import generate as site_generate
    advisories = index_dir / "advisories"
    advisories.mkdir()
    (advisories / "CAMP-2026-0001.yml").write_text(yaml.safe_dump({
        "id": "CAMP-2026-0001", "component": "mod_example",
        "title": "Withdrawn", "severity": "low",
        "affected-versions": "=1.0.0", "revoke": True,
        "published": "2026-07-27T00:00:00Z", "description": "test",
    }, sort_keys=False))
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out)
    (plugin,) = json.loads((out / "plugins.json").read_text())["plugins"]
    assert plugin["releases"] == [] and plugin["latest"] is None


def test_browse_ships_shell_plus_json(index_dir, tmp_path):
    import json
    from camp.site import generate as site_generate
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out)
    idx = json.loads((out / "index.json").read_text())
    assert len(idx["plugins"]) == 1
    rec = idx["plugins"][0]
    assert rec["c"] == "mod_example" and rec["t"] == 2
    assert "tester" in rec["n"]          # maintainers searchable
    html = (out / "index.html").read_text()
    assert "row-item" in html            # server-rendered first page
    assert "/all.html" in html           # no-JS fallback advertised
    assert "index.json" in html          # client fetch wired
    allpage = (out / "all.html").read_text()
    assert "mod_example" in allpage
    import camp
    ver = json.loads((out / "version.json").read_text())
    assert ver["camp-tools"] == camp.__version__ and ver["plugins"] == 1
    assert f"camp-tools v{camp.__version__}" in html


def test_misplaced_file_rejected(entry_path):
    wrong = entry_path.parent / "wrongname.yml"
    wrong.write_text(entry_path.read_text())
    assert any("belongs at" in p for p in validate_entry(wrong))


def test_ledger_check_append_only(entry_path, tmp_path):
    base = tmp_path / "base.yml"
    base.write_text(entry_path.read_text())

    # unchanged head passes
    assert main(["ledger-check", str(base), str(entry_path)]) == 0

    # appending passes
    _mutate(entry_path, lambda e: e["releases"].append({**e["releases"][0],
        "version": "1.1.0", "tag": "v1.1.0", "published": "2026-02-01T00:00:00Z"}))
    assert main(["ledger-check", str(base), str(entry_path)]) == 0

    # mutating an existing record fails
    _mutate(entry_path, lambda e: e["releases"][0].update({"zip-sha256": "f" * 64}))
    assert main(["ledger-check", str(base), str(entry_path)]) == 1


def test_moved_requires_pointer(entry_path):
    _mutate(entry_path, lambda e: e.update(status="moved"))
    assert any("moved-to" in p for p in validate_entry(entry_path))

    _mutate(entry_path, lambda e: e.update(**{"moved-to": "https://marketplace.example/mod_example"}))
    assert validate_entry(entry_path) == []


def test_moved_stays_installable_with_abandoned_pointer(index_dir, entry_path):
    _mutate(entry_path, lambda e: e.update(
        status="moved", **{"moved-to": "https://marketplace.example/mod_example"}))
    doc = composer_generate(index_dir, "https://repo.test")
    definition = doc["packages"]["tester/moodle-mod_example"]["1.0.0"]
    assert definition["abandoned"] == "https://marketplace.example/mod_example"
    assert definition["extra"]["camp"]["moved-to"] == "https://marketplace.example/mod_example"


def test_moved_page_shows_successor_notice(index_dir, entry_path, tmp_path):
    _mutate(entry_path, lambda e: e.update(
        status="moved", **{"moved-to": "https://marketplace.example/mod_example"}))
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert "This plugin has moved" in html
    assert "https://marketplace.example/mod_example" in html


def test_validate_bare_filename_reports_misplacement(entry_path, tmp_path, monkeypatch):
    # camp-tools#37: a bare filename has no parent parts and used to crash
    # the misplacement message with IndexError instead of reporting it
    (tmp_path / "mod_example.yml").write_text(entry_path.read_text())
    monkeypatch.chdir(tmp_path)
    problems = validate_entry("mod_example.yml")
    assert problems == [
        "file is at mod_example.yml under './' but component mod_example "
        "belongs at plugins/mod/mod_example.yml"
    ]


def test_validate_misplaced_file_names_the_actual_directory(entry_path, tmp_path):
    wrong = tmp_path / "plugins" / "wrongdir" / "mod_example.yml"
    wrong.parent.mkdir(parents=True)
    wrong.write_text(entry_path.read_text())
    (problem,) = validate_entry(wrong)
    assert f"under '{wrong.parent}/'" in problem
    assert "belongs at plugins/mod/mod_example.yml" in problem


def test_composer_excludes_below_tier2_and_delisted(index_dir, entry_path):
    doc = composer_generate(index_dir, "https://repo.test")
    assert list(doc["packages"]) == ["tester/moodle-mod_example"]
    definition = doc["packages"]["tester/moodle-mod_example"]["1.0.0"]
    assert definition["extra"]["camp"]["zip-sha256"] == \
        yaml.safe_load(entry_path.read_text())["releases"][0]["zip-sha256"]
    assert "shasum" not in definition["dist"]

    original = entry_path.read_text()
    _mutate(entry_path, lambda e: e.update(status="delisted"))
    assert composer_generate(index_dir, "https://repo.test")["packages"] == {}

    # A claimed (tier 1) listing has no verified artifact and is never served.
    entry_path.write_text(original)
    _mutate(entry_path, lambda e: e.update(tier=1, releases=[]))
    assert composer_generate(index_dir, "https://repo.test")["packages"] == {}


def test_discovered_page_shows_summary_in_about(index_dir, entry_path, tmp_path):
    _mutate(entry_path, lambda e: e.update(
        tier=0, releases=[], summary="Scans uploads with seven antiviruses."))
    entry = yaml.safe_load(entry_path.read_text())
    del entry["labels"]; del entry["security-contact"]
    entry_path.write_text(yaml.safe_dump(entry, sort_keys=False))

    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert html.count("Scans uploads with seven antiviruses.") >= 2  # tagline + About
    assert "not published a listing manifest" in html


def test_site_escapes_untrusted_content(index_dir, entry_path, tmp_path):
    _mutate(entry_path, lambda e: e.update(
        tier=0, releases=[], summary='<script>alert(1)</script>'))
    entry = yaml.safe_load(entry_path.read_text())
    del entry["labels"]; del entry["security-contact"]
    entry_path.write_text(yaml.safe_dump(entry, sort_keys=False))

    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_description_markdown_is_sanitized():
    from camp.site import _render_description
    html = _render_description(
        "Real **bold** and a [link](https://example.org).\n\n"
        "- item one\n- item two\n\n"
        '<script>alert(1)</script>\n\n'
        "[bad](javascript:alert(1))\n\n"
        "![tracker](https://evil.example/pixel.png)")
    assert "<strong>bold</strong>" in html
    assert '<a href="https://example.org">link</a>' in html
    assert "<li>item one</li>" in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    # the javascript: link is rejected by the link validator and left as
    # inert text — it must never become an href
    assert 'href="javascript:' not in html
    assert "<img" not in html


def test_release_refuses_non_tag_refs(entry_path, plugin_repo, capsys):
    """camp release must only build at immutable tags: a branch ref
    verifies once and fails forever when it moves (camp-tools#15, the
    tag-main incident)."""
    rc = main(["release", str(entry_path), "master", "--source", str(plugin_repo)])
    captured = capsys.readouterr()
    assert rc == 1
    assert "not a tag" in captured.err


def test_release_names_the_fix_when_not_listed(plugin_repo, tmp_path, capsys):
    """A tag pushed before the listing exists gets the next step, not a
    traceback (format_spiffy's v0.1.0 run, camp-index#674)."""
    missing = tmp_path / "plugins" / "format" / "format_spiffy.yml"
    rc = main(["release", str(missing), "v1.0.0", "--source", str(plugin_repo)])
    err = capsys.readouterr().err
    assert rc == 1
    assert "format_spiffy is not listed on camp yet" in err
    assert "template=seed-request.yml" in err
    assert not missing.exists()


def test_release_accepts_real_tag(entry_path, plugin_repo, tmp_path, capsys):
    import subprocess
    subprocess.run(["git", "-C", str(plugin_repo), "tag", "v2.0.0"], check=True)
    rc = main(["release", str(entry_path), "v2.0.0", "--source", str(plugin_repo)])
    captured = capsys.readouterr()
    # The guard must not be what fails a real tag; downstream validation
    # failures (version collision with the fixture's existing release)
    # are acceptable here.
    assert "not a tag" not in captured.err


def test_release_warns_on_invalid_listing(entry_path, plugin_repo, capsys):
    """A present-but-invalid .camp/listing.yml must not block the release
    (warn-only, D23) but must be reported at publish time instead of the
    page silently falling back to the discovery summary (camp-tools#23)."""
    from conftest import git
    (plugin_repo / ".camp" / "listing.yml").write_text(
        "name: mod_example\nsummary: fine\n links: {}\n")
    git(plugin_repo, "add", "-A")
    git(plugin_repo, "commit", "-q", "-m", "break listing")
    git(plugin_repo, "tag", "v2.1.0")
    main(["release", str(entry_path), "v2.1.0", "--source", str(plugin_repo)])
    captured = capsys.readouterr()
    assert "will not show its content" in captured.err
    assert "camp validate-listing" in captured.err


def test_release_no_listing_warning_when_valid(entry_path, plugin_repo, capsys):
    from conftest import git
    git(plugin_repo, "tag", "v2.2.0")
    main(["release", str(entry_path), "v2.2.0", "--source", str(plugin_repo)])
    captured = capsys.readouterr()
    assert "will not show its content" not in captured.err


def test_release_records_dependencies(entry_path, plugin_repo):
    """$plugin->dependencies at the tagged commit lands in the release
    record as observed data, same footing as supported-moodle (camp-tools#20)."""
    from conftest import git
    (plugin_repo / "version.php").write_text(
        "<?php\n"
        "defined('MOODLE_INTERNAL') || die();\n"
        "$plugin->version   = 2026073100;\n"
        "$plugin->requires  = 2024100700;\n"
        "$plugin->component = 'mod_example';\n"
        "$plugin->release   = '1.1.0';\n"
        "$plugin->php       = '8.1.0';\n"
        "$plugin->dependencies = [\n"
        "    'mod_forum' => 2024042200,\n"
        "    'local_helper' => ANY_VERSION,\n"
        "];\n")
    git(plugin_repo, "add", "-A")
    git(plugin_repo, "commit", "-q", "-m", "declare dependencies")
    git(plugin_repo, "tag", "v1.1.0")
    assert main(["release", str(entry_path), "v1.1.0",
                 "--source", str(plugin_repo)]) == 0
    entry = yaml.safe_load(entry_path.read_text())
    record = entry["releases"][-1]
    assert record["dependencies"] == {"mod_forum": 2024042200,
                                      "local_helper": "any"}
    assert validate_entry(entry_path) == []


def test_release_omits_dependencies_when_none(entry_path, plugin_repo):
    from conftest import git
    (plugin_repo / "version.php").write_text(
        (plugin_repo / "version.php").read_text().replace("'1.0.0'", "'2.3.0'"))
    git(plugin_repo, "add", "-A")
    git(plugin_repo, "commit", "-q", "-m", "bump release")
    git(plugin_repo, "tag", "v2.3.0")
    assert main(["release", str(entry_path), "v2.3.0",
                 "--source", str(plugin_repo)]) == 0
    entry = yaml.safe_load(entry_path.read_text())
    assert "dependencies" not in entry["releases"][-1]


def test_entry_schema_rejects_bad_dependency_shapes(entry_path):
    _mutate(entry_path, lambda e: e["releases"][0].update(
        dependencies={"NotFrankenstyle": 2024042200}))
    assert validate_entry(entry_path)
    _mutate(entry_path, lambda e: e["releases"][0].update(
        dependencies={"mod_ok": "sometimes"}))
    assert validate_entry(entry_path)
    _mutate(entry_path, lambda e: e["releases"][0].update(
        dependencies={"mod_ok": "any"}))
    assert validate_entry(entry_path) == []


def test_requires_core_patch_is_a_valid_label(entry_path):
    def add(entry):
        entry["labels"] = ["fully-free", "requires-core-patch"]
    _mutate(entry_path, add)
    assert validate_entry(entry_path) == []
    def bad(entry):
        entry["labels"] = ["needs-patch"]
    _mutate(entry_path, bad)
    assert any("labels" in p for p in validate_entry(entry_path))


def test_release_counts_as_activity_for_health_and_updated(index_dir, entry_path, tmp_path):
    """metrics.updated is a rolling refresh (up to two weeks stale); a
    verified release landing in the index is proof of activity on its own.
    The page and the browse record take the newer of the two."""
    import datetime
    import json
    from camp.site import generate as site_generate
    # noon of the local date five days back: the page counts whole days
    # against the local date, so a UTC "now" minus five days read 4 d ago
    # for a few hours after midnight UTC
    recent = datetime.datetime.combine(
        datetime.date.today() - datetime.timedelta(days=5), datetime.time(12, 0)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    stale = "2024-01-01T00:00:00Z"

    def mutate(e):
        e["metrics"] = {"updated": stale, "stars": 1, "forks": 0,
                        "open-issues": 0, "archived": False, "checked": "2026-07-15"}
        e["releases"][0]["released"] = recent
    _mutate(entry_path, mutate)
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert "Actively maintained" in html
    assert "updated 5 d ago" in html
    assert "Dormant" not in html
    rec = json.loads((out / "index.json").read_text())["plugins"][0]
    assert rec["u"] == recent
    browse = (out / "index.html").read_text()
    assert f'data-updated="{recent}"' in browse

    # without a newer release the push time still rules (no regression)
    def revert(e):
        e["releases"][0].pop("released", None)
        e["releases"][0]["published"] = "2024-02-01T00:00:00Z"
    _mutate(entry_path, revert)
    site_generate(index_dir, "https://repo.test", out)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert "Actively maintained" not in html


def test_manifest_without_a_description_gets_no_note_about_a_missing_manifest(
        index_dir, entry_path, tmp_path):
    """The note says the maintainer has published no listing manifest. That
    is false for a manifest that has a summary and no description."""
    from camp.site import generate as site_generate
    _with_upstream_release(entry_path)
    listings = tmp_path / "listings"
    listings.mkdir()
    (listings / "mod_example.yml").write_text("name: Example\nsummary: One line.\n")
    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out, listings_dir=listings)
    html = (out / "plugin" / "mod_example.html").read_text()
    assert '<p class="dsummary">One line.</p>' in html
    assert "has not published a listing manifest yet" not in html
    assert "No listing manifest published yet." not in html
    assert html.count(UPSTREAM_ATTRIB) == 1
