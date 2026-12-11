"""The Tier 0 banner states that the listing is unclaimed, not how it got
into the index: seeded entries are often requested by their own maintainer
(camp-index#997)."""

import yaml

from camp.site import generate as site_generate


def test_tier0_banner_says_unclaimed(index_dir, tmp_path):
    entry = {
        "component": "mod_seeded",
        "source": "https://example.org/mod_seeded",
        "maintainers": [{"github": "someone"}],
        "tier": 0,
        "status": "active",
        "discovered": "2026-12-11",
        "releases": [],
        "license": "GPL-3.0",
    }
    with open(index_dir / "plugins" / "mod" / "mod_seeded.yml", "w") as f:
        yaml.safe_dump(entry, f, sort_keys=False)

    out = tmp_path / "site"
    site_generate(index_dir, "https://repo.test", out)
    page = (out / "plugin" / "mod_seeded.html").read_text()

    assert "<b>Unclaimed listing.</b>" in page
    assert "The author has not claimed" in page
    assert "Claim this plugin" in page
    assert "request removal" in page
    assert "Found by scanning" not in page
    banner = page[page.index("Unclaimed listing."):]
    banner = banner[:banner.index("</div>")]
    assert "—" not in banner                     # no em-dashes
