import textwrap

from camp.versionphp import parse_dependencies


def php(body: str) -> str:
    return "<?php\ndefined('MOODLE_INTERNAL') || die();\n" + textwrap.dedent(body)


def test_short_array_syntax():
    text = php("""\
        $plugin->component = 'mod_example';
        $plugin->dependencies = [
            'mod_forum' => 2024042200,
            'local_helper' => 2023111300,
        ];
        """)
    assert parse_dependencies(text) == {
        "mod_forum": 2024042200,
        "local_helper": 2023111300,
    }


def test_legacy_array_syntax():
    text = php("""\
        $plugin->dependencies = array(
            'mod_quiz' => 2022041900,
        );
        """)
    assert parse_dependencies(text) == {"mod_quiz": 2022041900}


def test_single_line_declaration():
    text = php("$plugin->dependencies = ['mod_book' => 2021051700];\n")
    assert parse_dependencies(text) == {"mod_book": 2021051700}


def test_any_version_constant_and_string():
    text = php("""\
        $plugin->dependencies = [
            'mod_forum' => ANY_VERSION,
            'mod_wiki' => 'any',
            'mod_glossary' => "any",
        ];
        """)
    assert parse_dependencies(text) == {
        "mod_forum": "any", "mod_wiki": "any", "mod_glossary": "any",
    }


def test_module_style_declaration():
    text = php("$module->dependencies = array('mod_data' => 2020061500);\n")
    assert parse_dependencies(text) == {"mod_data": 2020061500}


def test_comments_and_trailing_comma():
    text = php("""\
        $plugin->dependencies = [
            // needs the parent activity
            'mod_quiz' => 2023042400,  /* pinned for question API */
            # legacy hash comment
            'qbehaviour_deferredfeedback' => ANY_VERSION,
        ];
        """)
    assert parse_dependencies(text) == {
        "mod_quiz": 2023042400,
        "qbehaviour_deferredfeedback": "any",
    }


def test_no_declaration():
    assert parse_dependencies(php("$plugin->version = 2026011500;\n")) == {}


def test_empty_array():
    assert parse_dependencies(php("$plugin->dependencies = [];\n")) == {}
    assert parse_dependencies(php("$plugin->dependencies = array();\n")) == {}


def test_invalid_key_dropped():
    text = php("""\
        $plugin->dependencies = [
            'NotFrankenstyle' => 2023042400,
            'mod_ok' => 2023042400,
        ];
        """)
    assert parse_dependencies(text) == {"mod_ok": 2023042400}


def test_computed_value_dropped():
    text = php("""\
        $plugin->dependencies = [
            'mod_weird' => $someversion,
            'mod_ok' => 2023042400,
        ];
        """)
    assert parse_dependencies(text) == {"mod_ok": 2023042400}


def test_pathological_body_parses_empty_not_wrong():
    # Nested structure the regex cannot read: the non-greedy block match
    # stops at the inner closer and the malformed remainder yields no pairs
    # it can misread as different components' versions.
    text = php("""\
        $plugin->dependencies = [
            'mod_a' => [2023042400],
        ];
        """)
    assert parse_dependencies(text).get("mod_a") is None


def test_dependency_declared_after_other_fields():
    text = php("""\
        $plugin->version = 2026011500;
        $plugin->dependencies = ['tool_camp' => 2025070100];
        $plugin->release = '1.2.3';
        """)
    assert parse_dependencies(text) == {"tool_camp": 2025070100}


def test_plugin_version_accepts_a_decimal_part():
    """Moodle compares versions as numbers; core's own is 2026121500.00
    (camp-tools#94)."""
    from camp.versionphp import plugin_version, version_key

    assert plugin_version("2026011500") == 2026011500
    assert isinstance(plugin_version("2026011500"), int)
    assert isinstance(plugin_version("2026121500.00"), int)
    assert plugin_version("2025032500.01") == 2025032500.01
    assert plugin_version("2026122309.10") == 2026122309.1
    assert plugin_version("MATURITY_STABLE") is None and plugin_version("") is None
    assert version_key("2026121500.00") == version_key(2026121500) == "2026121500"
    assert version_key("2026122309.10") == version_key(2026122309.1) == "2026122309.1"


def test_dependency_minimum_with_a_decimal_part():
    text = php("""\
        $plugin->dependencies = ['mod_forum' => 2025032500.01, 'local_x' => 2024010100];
        """)
    assert parse_dependencies(text) == {"mod_forum": 2025032500.01, "local_x": 2024010100}


def test_release_records_a_decimal_plugin_version(plugin_repo, entry_path):
    import yaml

    from camp.cli import main
    from camp.validate import validate_entry
    from conftest import git

    version_php = plugin_repo / "version.php"
    version_php.write_text(version_php.read_text()
                           .replace("= 2026011500;", "= 2026011600.01;")
                           .replace("'1.0.0'", "'1.1.0'")
                           + "$plugin->dependencies = ['mod_forum' => 2025032500.01];\n")
    git(plugin_repo, "add", "-A")
    git(plugin_repo, "commit", "-q", "-m", "decimal version")
    git(plugin_repo, "tag", "v1.1.0")

    assert main(["release", str(entry_path), "v1.1.0", "--source", str(plugin_repo)]) == 0
    record = yaml.safe_load(entry_path.read_text())["releases"][-1]
    assert record["moodle-version"] == 2026011600.01
    assert record["dependencies"] == {"mod_forum": 2025032500.01}
    assert validate_entry(entry_path) == []
