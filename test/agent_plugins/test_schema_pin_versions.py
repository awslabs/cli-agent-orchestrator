"""The vendored schema pins, one per supported Agent Plugins version (#1762).

``scripts/vendor_agent_plugins_schemas.py`` used to know exactly one version. It now
knows several; each has its own folder under ``schemas/agent_plugins/`` and its own
``PIN.json``. Three promises are pinned here:

* the 1.0.0 folder did not change by one byte when 1.1.0 arrived;
* 1.1.0 is pinned from the tag's commit, and ``hooks.schema.json`` is left out
  because nothing loads it (CAO detects ``hooks.json`` and never reads it);
* ``--check`` stays offline and covers every version, and what the validator
  supports is exactly the set that is pinned.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path
from typing import Dict

import pytest

from cli_agent_orchestrator.agent_plugins import validation

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_ROOT = REPO_ROOT / "src" / "cli_agent_orchestrator" / "schemas" / "agent_plugins"
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import vendor_agent_plugins_schemas as vendor  # noqa: E402

FILES = ["plugin.schema.json", "mcp.schema.json"]

#: Recorded from ``main`` before this change. If one of these moves, a 1.0.0 byte moved.
FROZEN_100 = {
    "PIN.json": "b34b2da6c4705f8788722c95d860bce41bc6c63466ed06dbacf0ffb18b5e8b73",
    "plugin.schema.json": "0a4aad95ce337878ad38802ebf0daa3fde76abe3f65400c86bcbb1ec0b3ab883",
    "mcp.schema.json": "6539175bfcdf43085855183e86da40ea94b166547a72b47ae9a0a390516d3acb",
}
#: The bytes at the ``v1.1.0`` tag of the specification repository.
TAG_110 = {
    "plugin.schema.json": "58edf739f599ba05c7faa4d62eca1895131d12bbf95b22ada92d76a0d70968e3",
    "mcp.schema.json": "e6df2f35a1869744fd86d48ade283d876071350ea9db940ea2c62433b7581784",
}
COMMIT_110 = "3d00b03add3144cf21697ece5b233cb2af41d886"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pin_of(version: str) -> dict:
    return json.loads((SCHEMA_ROOT / version / "PIN.json").read_text("utf-8"))


@pytest.fixture
def scratch_root(tmp_path, monkeypatch) -> Path:
    """A copy of every pinned folder, wired in as the script's schema root."""
    root = tmp_path / "agent_plugins"
    shutil.copytree(SCHEMA_ROOT, root)
    monkeypatch.setattr(vendor, "SCHEMA_ROOT", root)
    return root


class TestOneFolderPerVersion:
    def test_the_script_and_the_validator_support_the_same_versions(self):
        assert tuple(vendor.SPEC_PINS) == validation.supported_spec_versions() == ("1.0.0", "1.1.0")

    @pytest.mark.parametrize("version", ["1.0.0", "1.1.0"])
    def test_each_version_has_a_folder_with_a_pin_that_names_it(self, version):
        assert (SCHEMA_ROOT / version / "PIN.json").is_file()
        assert pin_of(version)["version"] == version
        assert set(pin_of(version)["files"]) == set(FILES)

    def test_no_folder_exists_that_the_script_does_not_know(self):
        on_disk = {p.name for p in SCHEMA_ROOT.iterdir() if p.is_dir()}

        assert on_disk == set(vendor.SPEC_PINS)

    @pytest.mark.parametrize("version", ["1.0.0", "1.1.0"])
    @pytest.mark.parametrize("filename", FILES)
    def test_the_validator_supports_exactly_the_pinned_id_of_each_version(self, version, filename):
        recorded = pin_of(version)["files"][filename]["schema_id"]

        assert validation.supported_schema_id(filename, version) == recorded
        assert recorded == f"https://agent-plugins.org/schemas/{version}/{filename}"


class TestOneZeroZeroDidNotMove:
    @pytest.mark.parametrize("name", sorted(FROZEN_100))
    def test_every_file_is_byte_identical_to_main(self, name):
        assert sha(SCHEMA_ROOT / "1.0.0" / name) == FROZEN_100[name]

    def test_the_folder_holds_nothing_else(self):
        assert {p.name for p in (SCHEMA_ROOT / "1.0.0").iterdir()} == set(FROZEN_100)


class TestOneOneZeroIsPinnedFromTheTag:
    def test_the_pin_records_the_tags_commit_in_full(self):
        pin = pin_of("1.1.0")

        assert pin["specification_commit"] == COMMIT_110
        assert (
            pin["specification_repository"] == "https://github.com/agentplugins/agent-plugins-spec"
        )

    @pytest.mark.parametrize("filename", FILES)
    def test_the_vendored_bytes_are_the_tags_bytes(self, filename):
        assert sha(SCHEMA_ROOT / "1.1.0" / filename) == TAG_110[filename]
        assert pin_of("1.1.0")["files"][filename]["sha256"] == TAG_110[filename]

    def test_the_hooks_schema_is_left_out_on_purpose_and_the_pin_says_why(self):
        pin = pin_of("1.1.0")

        assert not (SCHEMA_ROOT / "1.1.0" / "hooks.schema.json").exists()
        assert "hooks.schema.json" not in pin["files"]
        assert "never read" in pin["not_vendored"]["hooks.schema.json"]
        assert "hooks.schema.json" in Path(vendor.__file__).read_text("utf-8")

    def test_no_code_reads_a_hooks_schema(self):
        source = "\n".join(
            p.read_text("utf-8")
            for p in (REPO_ROOT / "src" / "cli_agent_orchestrator" / "agent_plugins").glob("*.py")
        )

        assert "hooks.schema" not in source


class TestCheckStaysOfflineAndCoversEveryVersion:
    def test_the_committed_tree_passes(self, capsys):
        assert vendor.main(["--check"]) == 0
        out = capsys.readouterr().out
        assert "1.0.0" in out and "1.1.0" in out

    @pytest.mark.parametrize("version", ["1.0.0", "1.1.0"])
    def test_a_tampered_byte_in_either_version_fails_and_names_it(
        self, scratch_root, capsys, version
    ):
        (scratch_root / version / "plugin.schema.json").write_text("{}", encoding="utf-8")

        assert vendor.main(["--check"]) == 1
        assert version in capsys.readouterr().err

    def test_a_version_flag_checks_only_that_version(self, scratch_root):
        (scratch_root / "1.1.0" / "mcp.schema.json").write_text("{}", encoding="utf-8")

        assert vendor.main(["--check", "--version", "1.0.0"]) == 0
        assert vendor.main(["--check", "--version", "1.1.0"]) == 1

    @pytest.mark.parametrize("version", ["1.0.0", "1.1.0"])
    def test_a_missing_schema_or_pin_fails(self, scratch_root, version):
        (scratch_root / version / "mcp.schema.json").unlink()
        assert vendor.main(["--check"]) == 1

    def test_a_missing_pin_fails(self, scratch_root):
        (scratch_root / "1.1.0" / "PIN.json").unlink()
        assert vendor.main(["--check"]) == 1

    def test_an_unknown_version_flag_is_refused(self):
        with pytest.raises(SystemExit) as raised:
            vendor.main(["--check", "--version", "9.9.9"])
        assert raised.value.code == 2

    def test_check_opens_no_connection(self, monkeypatch):
        def blocked(*_a, **_k):
            raise AssertionError("--check must be offline")

        monkeypatch.setattr(vendor, "_fetch", blocked)

        assert vendor.main(["--check"]) == 0


class TestAnUnusablePinFailsTheCheck:
    @pytest.mark.parametrize(
        "text,reason",
        [
            ("{not json", "not valid JSON"),
            (json.dumps({"version": "1.1.0"}), "no 'files' object"),
            (json.dumps({"files": {"plugin.schema.json": {"sha256": "x"}}}), "records no sha256"),
        ],
    )
    def test_each_way_a_pin_can_be_unusable(self, scratch_root, capsys, text, reason):
        (scratch_root / "1.1.0" / "PIN.json").write_text(text, encoding="utf-8")

        assert vendor.main(["--check"]) == 1
        err = capsys.readouterr().err
        assert "unusable" in err and "1.1.0" in err and reason in err


class TestTheValidatorRefusesAnUnknownVersionFolder:
    def test_a_version_that_is_not_in_the_table_is_never_read(self):
        with pytest.raises(
            validation.SchemaUnavailableError, match="Unknown Agent Plugins version"
        ):
            validation.load_pinned_schema(validation.PLUGIN_SCHEMA_FILENAME, "9.9.9")


class TestRefreshAndRemoteVerification:
    @pytest.fixture
    def served(self, monkeypatch) -> Dict[str, bytes]:
        """A fake origin serving the committed bytes at each pinned URL."""
        served: Dict[str, bytes] = {}
        for version, spec in vendor.SPEC_PINS.items():
            for filename in spec.files:
                served[f"{spec.source_base_url}{filename}"] = (
                    SCHEMA_ROOT / version / filename
                ).read_bytes()
        monkeypatch.setattr(vendor, "_fetch", lambda url: served[url])
        return served

    def test_refresh_rebuilds_both_folders_byte_for_byte(self, tmp_path, monkeypatch, served):
        root = tmp_path / "fresh"
        for version in vendor.SPEC_PINS:  # a refresh keeps the policy text already in a pin
            (root / version).mkdir(parents=True)
            shutil.copy(SCHEMA_ROOT / version / "PIN.json", root / version / "PIN.json")
        monkeypatch.setattr(vendor, "SCHEMA_ROOT", root)

        assert vendor.main([]) == 0

        for version in vendor.SPEC_PINS:
            for name in ["PIN.json", *FILES]:
                assert (root / version / name).read_bytes() == (
                    SCHEMA_ROOT / version / name
                ).read_bytes(), f"{version}/{name}"

    def test_a_refresh_with_no_pin_on_disk_writes_the_default_policy(
        self, tmp_path, monkeypatch, served
    ):
        monkeypatch.setattr(vendor, "SCHEMA_ROOT", tmp_path / "empty")

        assert vendor.main(["--version", "1.1.0"]) == 0

        written = json.loads((tmp_path / "empty" / "1.1.0" / "PIN.json").read_text("utf-8"))
        assert written["pin_policy"] == vendor.SPEC_PINS["1.1.0"].default_policy
        assert written == pin_of("1.1.0")

    def test_refreshing_one_version_leaves_the_other_alone(self, scratch_root, served):
        before = {p.name: p.read_bytes() for p in (scratch_root / "1.0.0").iterdir()}
        (scratch_root / "1.1.0" / "plugin.schema.json").write_text("{}", encoding="utf-8")

        assert vendor.main(["--version", "1.1.0"]) == 0

        assert {p.name: p.read_bytes() for p in (scratch_root / "1.0.0").iterdir()} == before
        assert sha(scratch_root / "1.1.0" / "plugin.schema.json") == TAG_110["plugin.schema.json"]

    def test_verify_remote_passes_when_upstream_still_serves_the_pinned_bytes(self, served):
        assert vendor.main(["--check", "--verify-remote"]) == 0

    def test_verify_remote_fails_when_upstream_changed_one_version(self, served):
        url = f"{vendor.SPEC_PINS['1.1.0'].source_base_url}mcp.schema.json"
        served[url] = b"{}"

        assert vendor.main(["--check", "--verify-remote"]) == 1

    def test_verify_remote_is_unverifiable_not_wrong_when_the_network_is_down(self, monkeypatch):
        def down(url):
            raise vendor.VendorError("no network")

        monkeypatch.setattr(vendor, "_fetch", down)

        assert vendor.main(["--check", "--verify-remote"]) == 2

    def test_verify_remote_without_check_is_refused(self):
        with pytest.raises(SystemExit):
            vendor.main(["--verify-remote"])
