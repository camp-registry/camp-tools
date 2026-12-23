"""How the site words an advisory: security advisory or withdrawal
(camp-tools#98), plugin listed by the registry or not (camp-tools#100)."""

import re

import pytest
import yaml

from camp.site import generate as site_generate

UNLISTED = ("CAMP does not list this plugin. The advisory applies to any site "
            "that has it installed.")
WITHDRAWAL_INTRO = ("A withdrawal takes a release out of installation for a reason "
                    "other than a vulnerability, for example a defective release or "
                    "a defective publication record.")


def _advisory(index_dir, number, **extra):
    """Write one record. A None value drops the key."""
    advisory = {
        "id": f"CAMP-2026-{number:04d}",
        "component": "mod_example",
        "title": "SQL injection in <report> page",
        "severity": "high",
        "affected-versions": "<=1.0.0",
        "fixed-in": "1.1.0",
        "revoke": False,
        "published": "2026-07-11T00:00:00Z",
        "description": "Update immediately.",
    }
    advisory.update(extra)
    advisory = {k: v for k, v in advisory.items() if v is not None}
    path = index_dir / "advisories" / f'{advisory["id"]}.yml'
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump(advisory, sort_keys=False))


def _withdrawal(index_dir, number, **extra):
    _advisory(index_dir, number, **{
        "kind": "withdrawal", "revoke": True, "severity": "low",
        "title": "Defective <release>", **extra})


def _add_release(index_dir, version):
    path = index_dir / "plugins" / "mod" / "mod_example.yml"
    entry = yaml.safe_load(path.read_text())
    entry["releases"].append({**entry["releases"][0], "version": version,
                              "tag": f"v{version}",
                              "published": "2026-02-01T12:30:00Z"})
    path.write_text(yaml.safe_dump(entry, sort_keys=False))


@pytest.fixture
def build(index_dir, tmp_path):
    """Build the site and return a reader of its pages."""
    def _build():
        out = tmp_path / "site"
        site_generate(index_dir, "https://repo.test", out)
        return lambda page: (out / page).read_text()
    return _build


def _facts(html):
    """The facts table as [(label, value html)]."""
    return re.findall(r'<div class="kvrow"><span class="fk">(.*?)</span>'
                      r'<span>(.*?)</span></div>', html)


def _main(html):
    return html[html.index("<main"):html.index("</main>")]


def _section(html):
    """The advisories section of a plugin page: (heading, body)."""
    match = re.search(r'<h2 class="sect" id="advisories">(.*?)</h2>(.*?)<h2',
                      html, re.S)
    return match.group(1), match.group(2)


# --- the advisory page ------------------------------------------------------

def test_withdrawal_page(index_dir, build):
    _withdrawal(index_dir, 1)
    html = build()("advisories/CAMP-2026-0001.html")
    facts = _facts(html)
    assert facts[0] == ("Kind", "Withdrawal")
    labels = [label for label, _ in facts]
    assert "Severity" not in labels and "Fixed in" not in labels
    assert "Revocation" in labels
    assert dict(facts)["Superseded by"] == '<span class="mono">1.1.0</span>'
    assert ('<meta name="description" content="CAMP withdrawal of a mod_example '
            'release: Defective &lt;release&gt;">') in html
    assert "security advisory" not in _main(html).lower()


def test_withdrawal_page_without_a_superseding_version(index_dir, build):
    _withdrawal(index_dir, 1, **{"fixed-in": None})
    facts = dict(_facts(build()("advisories/CAMP-2026-0001.html")))
    assert facts["Superseded by"] == "none"


@pytest.mark.parametrize("kind", [None, "security"])
def test_security_page(index_dir, build, kind):
    """A record without the field reads the same as one that says security."""
    _advisory(index_dir, 1, kind=kind)
    html = build()("advisories/CAMP-2026-0001.html")
    facts = _facts(html)
    assert facts[0] == ("Kind", "Security advisory")
    assert dict(facts)["Severity"] == "HIGH"
    assert dict(facts)["Fixed in"] == '<span class="mono">1.1.0</span>'
    assert "Superseded by" not in dict(facts)
    assert ('content="CAMP security advisory for mod_example: '
            'SQL injection in &lt;report&gt; page"') in html


def test_security_page_without_a_fixed_version(index_dir, build):
    _advisory(index_dir, 1, **{"fixed-in": None})
    facts = dict(_facts(build()("advisories/CAMP-2026-0001.html")))
    assert facts["Fixed in"] == "no fixed version"


def test_listed_component_is_linked(index_dir, build):
    _advisory(index_dir, 1)
    html = build()("advisories/CAMP-2026-0001.html")
    assert dict(_facts(html))["Component"] == \
        '<a class="mono" href="/plugin/mod_example.html">mod_example</a>'
    assert UNLISTED not in html


def test_unlisted_component_is_not_linked(index_dir, build):
    _advisory(index_dir, 1, component="block_ghost")
    html = build()("advisories/CAMP-2026-0001.html")
    assert dict(_facts(html))["Component"] == '<span class="mono">block_ghost</span>'
    assert "/plugin/" not in html
    # between the facts table and the details
    assert html.index("Published") < html.index(UNLISTED) < html.index(">Details<")


def test_delisted_component_is_not_linked_either(index_dir, build):
    """A delisted entry has no plugin page, so a link would lead nowhere.
    The sentence holds for it too: it says nothing of what CAMP published
    before."""
    path = index_dir / "plugins" / "mod" / "mod_example.yml"
    entry = yaml.safe_load(path.read_text())
    entry["status"] = "delisted"
    path.write_text(yaml.safe_dump(entry, sort_keys=False))
    _advisory(index_dir, 1)
    read = build()
    html = read("advisories/CAMP-2026-0001.html")
    assert dict(_facts(html))["Component"] == '<span class="mono">mod_example</span>'
    assert "/plugin/mod_example.html" not in html
    assert UNLISTED in html
    assert "/plugin/mod_example.html" not in read("advisories/index.html")


# --- the index --------------------------------------------------------------

def _headings(html):
    return re.findall(r'<h2 class="sect">(.*?)</h2>', html)


def test_index_without_advisories(build):
    html = build()("advisories/index.html")
    assert "<title>Advisories — CAMP</title>" in html
    assert ">Advisories</h1>" in html
    assert "No advisories have been published." in html
    assert _headings(html) == []


def test_index_with_security_advisories_only(index_dir, build):
    _advisory(index_dir, 1)
    _advisory(index_dir, 2)
    html = build()("advisories/index.html")
    assert _headings(html) == ["Security advisories"]
    assert WITHDRAWAL_INTRO not in html
    assert ('<li><a class="mono" href="/advisories/CAMP-2026-0001.html">'
            'CAMP-2026-0001</a> — HIGH: SQL injection in &lt;report&gt; page '
            '(<a class="mono" href="/plugin/mod_example.html">mod_example</a>)'
            '</li>') in html
    assert html.index("CAMP-2026-0002") < html.index("CAMP-2026-0001")
    assert ('content="Published advisories for plugins in the CAMP registry: '
            'security advisories and withdrawn releases."') in html


def test_index_with_withdrawals_only(index_dir, build):
    _withdrawal(index_dir, 1)
    html = build()("advisories/index.html")
    assert _headings(html) == ["Security advisories", "Withdrawals"]
    assert "No security advisories have been published." in html
    assert WITHDRAWAL_INTRO in html
    assert ('<li><a class="mono" href="/advisories/CAMP-2026-0001.html">'
            'CAMP-2026-0001</a> Defective &lt;release&gt; '
            '(<a class="mono" href="/plugin/mod_example.html">mod_example</a>)'
            '</li>') in html
    assert "LOW" not in _main(html)


def test_index_with_both_kinds(index_dir, build):
    _advisory(index_dir, 1)
    _withdrawal(index_dir, 2)
    _advisory(index_dir, 3)
    _withdrawal(index_dir, 4)
    html = build()("advisories/index.html")
    assert _headings(html) == ["Security advisories", "Withdrawals"]
    assert "No security advisories" not in html
    assert re.findall(r'<li><a class="mono" href="/advisories/(.*?)\.html">',
                      html) == ["CAMP-2026-0003", "CAMP-2026-0001",
                                "CAMP-2026-0004", "CAMP-2026-0002"]
    security, withdrawals = _main(html).split(">Withdrawals</h2>")
    assert "CAMP-2026-0004" not in security
    assert "CAMP-2026-0003" not in withdrawals


def test_index_does_not_link_an_unlisted_component(index_dir, build):
    _advisory(index_dir, 1, component="block_ghost")
    _withdrawal(index_dir, 2, component="block_ghost")
    html = build()("advisories/index.html")
    assert html.count('(<span class="mono">block_ghost</span>, '
                      'not listed by CAMP)</li>') == 2
    assert "/plugin/" not in html


# --- the plugin page --------------------------------------------------------

def test_plugin_page_with_security_only(index_dir, build):
    _advisory(index_dir, 1)
    heading, body = _section(build()("plugin/mod_example.html"))
    assert heading == "Security advisories"
    assert 'class="adv open sev-high"' in body
    assert "<b>HIGH: SQL injection in &lt;report&gt; page</b>" in body
    assert "affects &lt;=1.0.0 · fixed in 1.1.0</span>" in body


def test_plugin_page_with_a_withdrawal_only(index_dir, build):
    _withdrawal(index_dir, 1)
    html = build()("plugin/mod_example.html")
    heading, body = _section(html)
    assert heading == "Advisories"
    assert 'class="adv open kind-withdrawal"' in body
    assert "sev-" not in body
    assert "<b>WITHDRAWN: Defective &lt;release&gt;</b>" in body
    assert ("affects &lt;=1.0.0 · superseded by 1.1.0 · affected versions "
            "revoked from installation</span>") in body
    assert ".adv.kind-withdrawal{" in html


def test_withdrawal_card_without_a_superseding_version(index_dir, build):
    _withdrawal(index_dir, 1, **{"fixed-in": None})
    _, body = _section(build()("plugin/mod_example.html"))
    assert ("no superseding version · affected versions revoked from "
            "installation</span>") in body


def test_plugin_page_with_both_kinds(index_dir, build):
    _advisory(index_dir, 1)
    _withdrawal(index_dir, 2)
    heading, body = _section(build()("plugin/mod_example.html"))
    assert heading == "Advisories"
    assert "HIGH: " in body and "WITHDRAWN: " in body


def test_past_withdrawal_is_marked_when_nothing_is_active(index_dir, build):
    _add_release(index_dir, "1.1.0")
    _advisory(index_dir, 1)
    _withdrawal(index_dir, 2)
    heading, body = _section(build()("plugin/mod_example.html"))
    assert heading == "Advisories"
    assert ('Past advisories: <a href="/advisories/CAMP-2026-0002.html">'
            'CAMP-2026-0002</a> (withdrawal), '
            '<a href="/advisories/CAMP-2026-0001.html">CAMP-2026-0001</a>'
            '</span>') in body


def test_past_withdrawal_is_marked_beside_an_active_advisory(index_dir, build):
    _add_release(index_dir, "1.1.0")
    _withdrawal(index_dir, 1)
    _advisory(index_dir, 2, **{"affected-versions": "<=1.1.0", "fixed-in": None})
    _, body = _section(build()("plugin/mod_example.html"))
    assert "HIGH: " in body
    assert ('Past advisories, resolved in the current release: '
            '<a href="/advisories/CAMP-2026-0001.html">CAMP-2026-0001</a> '
            '(withdrawal)</div>') in body


def test_withdrawal_stays_out_of_the_security_wording(index_dir, build):
    """The release rows and the install card call what they show a security
    advisory. A withdrawn release is revoked, so it never reaches them."""
    _add_release(index_dir, "1.1.0")
    _withdrawal(index_dir, 1)
    html = build()("plugin/mod_example.html")
    assert 'class="vrow revoked"' in html
    assert "vrow-adv\"" not in html and 'class="advtag"' not in html
    assert 'id="adv-line"' not in html
    assert '<span class="fk">Security advisories</span>' not in html
