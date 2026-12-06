"""T1 unit tests: plugin manifest schema, atomic I/O, semver range evaluation."""

import json

from agentstore_cli.plugin_manifest import (
    HOST_CONSTRAINT,
    MANIFEST_NAME,
    make_manifest,
    parse_version,
    read_manifest,
    satisfies,
    write_manifest,
)


class TestParseVersion:
    def test_full(self):
        assert parse_version("1.19.4") == (1, 19, 4)

    def test_short_forms_pad_zero(self):
        assert parse_version("2.0") == (2, 0, 0)
        assert parse_version("2") == (2, 0, 0)

    def test_leading_v_and_suffix(self):
        assert parse_version("v1.2.3") == (1, 2, 3)
        assert parse_version("1.2.3-rc1") == (1, 2, 3)
        assert parse_version("1.2.3+build5") == (1, 2, 3)

    def test_invalid(self):
        assert parse_version("abc") is None
        assert parse_version("") is None
        assert parse_version("1.x") is None
        assert parse_version(None) is None
        assert parse_version("1.2.3.4") is None


class TestSatisfies:
    def test_shared_host_constraint(self):
        # opencode 1.19.4 in range; opencode 2.x and zl-brand 1.7.1 out of range
        assert satisfies("1.19.4", HOST_CONSTRAINT) is True
        assert satisfies("1.19.0", HOST_CONSTRAINT) is True
        assert satisfies("2.0.0", HOST_CONSTRAINT) is False
        assert satisfies("1.18.9", HOST_CONSTRAINT) is False
        assert satisfies("1.7.1", HOST_CONSTRAINT) is False

    def test_all_comparators(self):
        assert satisfies("1.0.0", ">0.9.0") is True
        assert satisfies("1.0.0", "<=1.0.0") is True
        assert satisfies("1.0.0", "==1.0.0") is True
        assert satisfies("1.0.0", "!=1.0.0") is False
        assert satisfies("1.0.0", ">1.0.0") is False
        assert satisfies("1.0.1", ">1.0.0 <1.1.0") is True

    def test_boundary_inclusive(self):
        assert satisfies("2.0.0", "<2.0.0") is False
        assert satisfies("1.19.0", ">=1.19.0") is True

    def test_empty_constraint_vacuous(self):
        assert satisfies("1.2.3", "") is True
        assert satisfies("1.2.3", None) is True

    def test_undecidable_returns_none(self):
        assert satisfies("not-a-version", ">=1.0.0") is None
        assert satisfies("1.0.0", "~1.0") is None  # unsupported operator
        assert satisfies("1.0.0", ">=x.y.z") is None


class TestManifestIO:
    def test_roundtrip(self, tmp_path):
        m = make_manifest(
            name="@agentstore/opencode-plugin",
            version="0.1.0",
            source="bundled:0.0.1",
            agentstore_min_version="0.0.1",
            host_agent="opencode",
        )
        write_manifest(tmp_path, m)
        back = read_manifest(tmp_path)
        assert back == m
        assert back["host"]["constraint"] == HOST_CONSTRAINT
        assert back["installed_at"]  # stamped

    def test_read_missing_returns_none(self, tmp_path):
        assert read_manifest(tmp_path) is None

    def test_read_corrupt_returns_none(self, tmp_path):
        (tmp_path / MANIFEST_NAME).write_text("{not json", encoding="utf-8")
        assert read_manifest(tmp_path) is None

    def test_read_non_dict_returns_none(self, tmp_path):
        (tmp_path / MANIFEST_NAME).write_text('["a"]', encoding="utf-8")
        assert read_manifest(tmp_path) is None

    def test_write_creates_dir_and_is_atomic(self, tmp_path):
        target = tmp_path / "nested" / "plugin"
        write_manifest(target, {"name": "x"})
        assert not (target / (MANIFEST_NAME + ".tmp")).exists()
        assert json.loads((target / MANIFEST_NAME).read_text()) == {"name": "x"}
