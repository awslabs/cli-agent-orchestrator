"""Test processes never contact a developer's server on the default port."""

import os
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.mark.parametrize(
    "address",
    [("10.0.0.5", 9889), ("127.0.0.1", 9890), ("ip6-localhost", 9889), "/tmp/cao-test.sock"],
)
def test_unrelated_socket_addresses_are_allowed(address):
    from test.conftest import _is_default_cao_connection

    assert _is_default_cao_connection(address) is False


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost", "0.0.0.0", "::", b"127.0.0.1"]
)
@pytest.mark.parametrize("method", ["connect", "connect_ex"])
def test_default_cao_port_is_rejected(host, method, expect_default_cao_port_hit):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        with pytest.raises(AssertionError, match="Test isolation.*default loopback port 9889"):
            getattr(connection, method)((host, 9889))


def test_default_port_rejection_precedes_socket_address_validation(expect_default_cao_port_hit):
    address = ("::1", 9889, 0, 0)
    assert len(address) == 4
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        with pytest.raises(AssertionError, match="Test isolation.*default loopback port 9889"):
            connection.connect(address)


def test_mapped_loopback_rejected_with_legacy_ipaddress(expect_default_cao_port_hit):
    from test import conftest

    original_ip_address = conftest.ipaddress.ip_address
    mapped_address = original_ip_address("::ffff:127.0.0.1")

    class LegacyMappedAddress:
        is_loopback = False
        is_unspecified = False
        ipv4_mapped = mapped_address.ipv4_mapped

    def legacy_ip_address(host):
        if host == "::ffff:127.0.0.1":
            return LegacyMappedAddress()
        return original_ip_address(host)

    with (
        patch.object(conftest.ipaddress, "ip_address", side_effect=legacy_ip_address),
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection,
        pytest.raises(AssertionError, match="Test isolation.*default loopback port 9889"),
    ):
        connection.connect(("::ffff:127.0.0.1", 9889, 0, 0))


@pytest.mark.parametrize("inherited_port", [None, "9889"])
def test_imported_constants_use_isolated_port_in_child(inherited_port):
    environment = os.environ.copy()
    environment.pop("CAO_API_PORT", None)
    environment["CAO_API_HOST"] = "example.invalid"
    if inherited_port is not None:
        environment["CAO_API_PORT"] = inherited_port
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import test.conftest; from cli_agent_orchestrator.constants import SERVER_PORT, SERVER_HOST; print(SERVER_PORT, SERVER_HOST)",
        ],
        capture_output=True,
        text=True,
        check=True,
        env=environment,
        cwd=Path(__file__).resolve().parents[1],
    )
    assert result.stdout.strip() == "1 127.0.0.1"


@pytest.mark.parametrize(
    "fixture_source",
    [
        "",
        "@pytest.fixture(scope='module')\n"
        "def swallowed_hit():\n"
        "    try:\n"
        "        with socket.socket(socket.AF_UNIX) as connection:\n"
        "            connection.connect(('127.0.0.1', 9889))\n"
        "    except Exception:\n"
        "        pass\n",
    ],
)
def test_swallowed_default_port_hit_fails_the_test(tmp_path, fixture_source):
    probe = tmp_path / "test_swallowed.py"
    probe.write_text(
        "import socket\nimport pytest\n"
        + fixture_source
        + ("def test_swallowed(swallowed_hit):\n" if fixture_source else "def test_swallowed():\n")
        + (
            "    try:\n"
            "        with socket.socket(socket.AF_UNIX) as connection:\n"
            "            connection.connect(('127.0.0.1', 9889))\n"
            "    except Exception:\n"
            "        pass\n"
            if not fixture_source
            else "    assert swallowed_hit is None\n"
        )
    )
    result = _run_isolation_probe(tmp_path, {"test_swallowed.py": probe.read_text()})
    assert result.returncode != 0
    assert "Test isolation" in result.stdout
    assert "test_swallowed" in result.stdout
    assert "('127.0.0.1', 9889)" in result.stdout


def _probe_child_env():
    return {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("PYTEST_", "COV_CORE_", "TMUX"))
        and name not in ("_CAO_TEST_HOME_ISOLATION", "CAO_MUST_RUN", "CAO_TEST_SHUFFLE_SEED")
    }


def _run_isolation_probe(tmp_path, sources):
    for filename, source in sources.items():
        (tmp_path / filename).write_text(source)
    environment = _probe_child_env()
    root = str(Path(__file__).resolve().parents[1])
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, (root, environment.get("PYTHONPATH"))))
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "test.conftest",
            *(str(tmp_path / filename) for filename in sources),
            "-q",
            "-p",
            "no:cacheprovider",
            "--basetemp",
            str(tmp_path / "child-basetemp"),
        ],
        capture_output=True,
        text=True,
        env=environment,
        cwd=root,
    )


def test_probe_child_env_drops_outer_assurance_settings(monkeypatch):
    for name in (
        "CAO_TEST_SHUFFLE_SEED",
        "CAO_MUST_RUN",
        "PYTEST_ADDOPTS",
        "PYTEST_CURRENT_TEST",
        "COV_CORE_SOURCE",
        "_CAO_TEST_HOME_ISOLATION",
    ):
        monkeypatch.setenv(name, "outer-only")

    child = _probe_child_env()

    assert not any(
        name in child
        for name in (
            "CAO_TEST_SHUFFLE_SEED",
            "CAO_MUST_RUN",
            "PYTEST_ADDOPTS",
            "PYTEST_CURRENT_TEST",
            "COV_CORE_SOURCE",
            "_CAO_TEST_HOME_ISOLATION",
        )
    )
    assert child["CAO_API_PORT"] == "1"
    assert child["HOME"] == os.environ["HOME"]


def test_module_fixture_teardown_hit_fails_at_session_end(tmp_path):
    result = _run_isolation_probe(
        tmp_path,
        {
            "test_module.py": (
                "import pytest\nimport socket\n"
                "@pytest.fixture(scope='module')\n"
                "def cleanup_hit():\n"
                "    yield\n"
                "    try:\n"
                "        with socket.socket(socket.AF_UNIX) as connection:\n"
                "            connection.connect(('127.0.0.1', 9889))\n"
                "    except Exception:\n"
                "        pass\n"
                "def test_last(cleanup_hit):\n    pass\n"
            )
        },
    )
    assert result.returncode != 0
    assert "unclaimed default loopback port 9889" in result.stdout
    assert "('127.0.0.1', 9889)" in result.stdout


def test_fixture_teardown_hit_diagnostic_names_earlier_fixture(tmp_path):
    result = _run_isolation_probe(
        tmp_path,
        {
            "test_earlier.py": (
                "import pytest\nimport socket\n"
                "@pytest.fixture(scope='module')\n"
                "def cleanup_hit():\n"
                "    yield\n"
                "    try:\n"
                "        with socket.socket(socket.AF_UNIX) as connection:\n"
                "            connection.connect(('127.0.0.1', 9889))\n"
                "    except Exception:\n"
                "        pass\n"
                "def test_earlier(cleanup_hit):\n    pass\n"
            ),
            "test_later.py": "def test_unrelated():\n    pass\n",
        },
    )
    assert result.returncode != 0
    assert "may come from an earlier fixture's teardown" in result.stdout


@pytest.fixture(scope="module")
def _dirty_port_before_hermetic_fixture():
    original_port = os.environ.get("CAO_API_PORT")
    os.environ["CAO_API_PORT"] = "9889"
    try:
        yield
    finally:
        if original_port is None:
            os.environ.pop("CAO_API_PORT", None)
        else:
            os.environ["CAO_API_PORT"] = original_port


def test_hermetic_fixture_forwards_pinned_port(_dirty_port_before_hermetic_fixture):
    from cli_agent_orchestrator.utils.mcp_resolution import cao_server_env

    assert os.environ["CAO_API_PORT"] == "1"
    assert cao_server_env()["CAO_API_PORT"] == "1"
