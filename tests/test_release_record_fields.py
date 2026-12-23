"""The publish service (camp-publisher, src/release.js RECORD_KEYS) keeps
only the release-record fields it knows and drops the rest without an
error. supported-range and maturity were added to the schema here on
2026-10-02 and never to that list, so every release published through the
service lost them until 2026-12-23.

A field added to the release record must be added to RECORD_KEYS, and the
Worker deployed, before any release can carry it. This test is the
reminder: it fails when the schema's fields and the list below differ."""

from camp.validate import _schema

# Keep identical to RECORD_KEYS in camp-publisher src/release.js.
PUBLISHER_KEEPS = [
    "version", "tag", "commit", "moodle-version", "supported-moodle",
    "supported-range", "maturity", "php-min", "dependencies", "build",
    "zip-sha256", "listing-sha256", "published", "released",
]


def test_every_release_field_is_one_the_publisher_keeps():
    release = _schema("index-entry.schema.json")["properties"]["releases"]["items"]
    assert list(release["properties"]) == PUBLISHER_KEEPS
