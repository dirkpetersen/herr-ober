"""Tests for ober cluster init (IP classification, config, the steps it runs)."""

import shutil
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from ober.commands import cluster_init as ci
from tests.test_cert import make_pem


def probe_out(mid: str, addrs: list[tuple[str, str]], ober: bool = True, path: str = "") -> str:
    lines = "".join(f"2: {dev}    inet {a} brd x scope global {dev}\n" for dev, a in addrs)
    return f"{mid}\n---\n{lines}---\n{'/usr/local/bin/ober' if ober else ''}\n---\n{path}\n"


def test_parse_probe_and_classify() -> None:
    """A NIC address is a node, a /32 or an unreachable IP is floating; one host twice fails."""
    n1 = ci.parse_probe(
        "10.0.0.11", 0, probe_out("a", [("eth0", "10.0.0.11/24"), ("eth0", "10.0.0.100/32")])
    )
    n2 = ci.parse_probe("10.0.0.12", 0, probe_out("b", [("eth0", "10.0.0.12/24")]))
    vip_on_n1 = ci.parse_probe(
        "10.0.0.100", 0, probe_out("a", [("eth0", "10.0.0.11/24"), ("eth0", "10.0.0.100/32")])
    )
    down = ci.parse_probe("10.0.0.101", 255, "ssh: connect to host 10.0.0.101: No route")
    assert n1.is_node and n1.dev == "eth0" and not vip_on_n1.is_node and down.error
    nodes, floating, errors = ci.classify([n1, n2, vip_on_n1, down])
    assert [h.ip for h in nodes] == ["10.0.0.11", "10.0.0.12"]
    assert floating == ["10.0.0.100", "10.0.0.101"] and not errors

    twice = ci.parse_probe("10.0.1.11", 0, probe_out("a", [("eth1", "10.0.1.11/24")]))
    _, _, errors = ci.classify([n1, twice, down])
    assert any("same server" in e for e in errors)
    _, _, errors = ci.classify([n1, n2])
    assert any("All addresses belong to servers" in e for e in errors)


@pytest.mark.parametrize(
    ("spec", "want"),
    [
        ("s3.example.org", ("s3.example.org:443", True)),
        ("rgw1:7480", ("rgw1:7480", False)),
        ("https://bucket.s3.amazonaws.com/x", ("bucket.s3.amazonaws.com:443", True)),
        ("http://rgw1", ("rgw1:80", False)),
    ],
)
def test_parse_backend(spec: str, want: tuple[str, bool]) -> None:
    assert ci.parse_backend(spec) == want


@pytest.mark.skipif(not shutil.which("openssl"), reason="openssl not installed")
def test_cert_hostnames(tmp_path: Path) -> None:
    pem = make_pem(tmp_path, "c")
    assert ci.cert_hostnames(pem) == ["s3.example.com"]


def test_build_config_is_valid(tmp_path: Path) -> None:
    """The shared ober.yaml validates; a public VIP is internet with the allowlist."""
    from ober.config import OberConfig

    data = ci.build_config(
        ["10.0.0.11", "10.0.0.12"],
        ["10.0.0.100", "8.8.4.4"],
        [("s3.example.org:443", True)],
        "/opt/herr-ober/etc/certs/server.pem",
        ["s3.example.org"],
        ["192.0.2.0/24"],
    )
    assert [v["exposure"] for v in data["vips"]] == ["internal", "internet"]
    assert data["security"]["allowlist"] == ["192.0.2.0/24"]
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / "ober.yaml").write_text(yaml.safe_dump(data))
    (tmp_path / "etc" / "ober.local.yaml").write_text("local_ip: 10.0.0.11\n")
    with patch.dict("os.environ", {"OBER_INSTALL_PATH": str(tmp_path)}):
        errors, _ = OberConfig.load().validate()
    assert errors == []


@pytest.mark.skipif(not shutil.which("openssl"), reason="openssl not installed")
def test_run_init_reuses_node_cert_and_runs_steps(tmp_path: Path) -> None:
    """No --cert: the PEM from a node is used; fresh nodes are installed and bootstrapped."""
    pem = make_pem(tmp_path, "c")
    probes = {
        "10.0.0.11": probe_out("a", [("eth0", "10.0.0.11/24")], path="/opt/herr-ober"),
        "10.0.0.12": probe_out("b", [("eth0", "10.0.0.12/24")], ober=False),
    }
    calls: list[tuple[str, str, str | None]] = []

    def run_on(ip: str, _cfg: object, cmd: str, **kw: object):
        calls.append((ip, cmd, kw.get("stdin")))  # type: ignore[arg-type]
        if cmd == ci.PROBE:
            return (0, probes[ip]) if ip in probes else (255, "No route to host")
        if cmd.startswith("ping"):
            return 0, ""  # no answer, no lladdr: free
        if cmd == "sudo -n ober --json status":
            return 2, '{"certificate": {"path": "/opt/herr-ober/etc/certs/old.pem"}}\nwarn\n'
        if cmd.startswith("sudo -n cat"):
            return 0, pem
        if cmd.startswith("curl"):
            return 0, "403 rc=0\n54.1.2.3 via 10.0.0.1 dev eth0 src 10.0.0.11 uid 0"
        return 0, ""

    with patch.object(ci, "_run_on", side_effect=run_on):
        assert ci.run_init(
            ["10.0.0.11", "10.0.0.12", "10.0.0.100"], ["s3.example.com"], None, [], yes=True
        )
    steps = [(ip, cmd) for ip, cmd, _ in calls if cmd != ci.PROBE]
    n2 = [cmd for ip, cmd in steps if ip == "10.0.0.12"]
    assert any("install.sh" in c for c in n2)
    assert "sudo -n ober bootstrap -y /opt/herr-ober" in n2
    # a server that has ober installs only when its version is too old (a failed earlier run)
    n1 = next(c for ip, c in steps if ip == "10.0.0.11" and "install.sh" in c)
    assert n1.startswith("(v=$(ober --version") and " || (" in n1
    assert n2[-2:] == ["sudo -n ober start", ci.HEALTH_WAIT]
    assert any(c.startswith("v=$(ober --version") for c in n2)  # fresh install: version check
    shared = next(s for ip, c, s in calls if ip == "10.0.0.12" and "ober apply" in c)
    assert shared is not None
    data = yaml.safe_load(shared)
    assert data["vips"] == [{"address": "10.0.0.100", "exposure": "internal", "owner": "10.0.0.11"}]
    assert data["certs"]["path"] == "/opt/herr-ober/etc/certs/old.pem"
    assert data["security"]["s3_hostnames"] == ["s3.example.com"]
    local = next(s for ip, c, s in calls if ip == "10.0.0.12" and "ober.local.yaml" in c)
    assert local == "local_ip: 10.0.0.12\n"


@pytest.mark.skipif(not shutil.which("openssl"), reason="openssl not installed")
def test_run_init_self_signed_cert_and_dns_records() -> None:
    """No cert anywhere plus --name: a self-signed cert for the name; DNS records at the end."""
    probes = {
        "10.0.0.11": probe_out("a", [("eth0", "10.0.0.11/24")], ober=False),
        "10.0.0.12": probe_out("b", [("eth0", "10.0.0.12/24")], ober=False),
    }
    ips = ["10.0.0.11", "10.0.0.12", "10.0.0.100"]
    written: list[str] = []

    def run_on(ip: str, _cfg: object, cmd: str, **kw: object):
        if cmd == ci.PROBE:
            return (0, probes[ip]) if ip in probes else (255, "No route to host")
        if cmd.startswith("curl"):
            return 0, "403 rc=0"
        if "server.pem" in cmd:
            written.append(str(kw["stdin"]))
        return (1, "") if "--json status" in cmd else (0, "")

    with (
        patch.object(ci, "_run_on", side_effect=run_on),
        patch.object(ci.click, "echo") as echo,
    ):
        assert not ci.run_init(ips, ["s3.example.com"], None, [], True)
        assert ci.run_init(ips, ["s3.example.com"], None, [], True, ["S3.Example.org"])
    assert ci.cert_hostnames(written[0]) == ["s3.example.org"]
    assert "PRIVATE KEY" in written[0]
    printed = [c.args[0] for c in echo.call_args_list]
    assert "  s3.example.org  A  10.0.0.100" in printed
    assert "  *.s3.example.org  A  10.0.0.100" in printed
    assert "OBER_VERSION=" in ci.INSTALL


def test_run_init_refuses_ip_in_use() -> None:
    """A floating IP that answers ping is in use: nothing is changed."""
    probes = {
        "10.0.0.11": probe_out("a", [("eth0", "10.0.0.11/24")]),
        "10.0.0.12": probe_out("b", [("eth0", "10.0.0.12/24")]),
    }

    def run_on(ip: str, _cfg: object, cmd: str, **_kw: object):
        if cmd == ci.PROBE:
            return (0, probes[ip]) if ip in probes else (255, "Connection refused")
        if cmd.startswith("ping"):
            return 0, "ANSWER\n10.0.0.100 dev eth0 lladdr 52:54:00:00:00:01 REACHABLE"
        if cmd.startswith("curl"):
            return 0, "403 rc=0"
        raise AssertionError(f"must not run {cmd}")

    with patch.object(ci, "_run_on", side_effect=run_on):
        assert not ci.run_init(
            ["10.0.0.11", "10.0.0.12", "10.0.0.100"], ["s3.example.com"], "x", [], yes=True
        )


def test_wizard_quick_setup_asks_four_things(tmp_path: Path) -> None:
    """With no ober.yaml, 'ober config' asks only IPs, backend, cert and client CIDRs."""
    from ober.commands import config as cfg

    pem = tmp_path / "c.pem"
    pem.write_text("PEM")
    answers = iter(["10.0.0.11, 10.0.0.12 10.0.0.100", "s3.example.org", str(pem)])
    with (
        patch.object(cfg.inquirer, "text", side_effect=lambda **_: next(answers)),  # no CIDR:
        patch.object(ci, "run_init", return_value=True) as run,
    ):
        assert cfg._quick_setup()
    run.assert_called_once_with(
        ["10.0.0.11", "10.0.0.12", "10.0.0.100"], ["s3.example.org"], "PEM", [], yes=False
    )


def test_ssh_problems_are_explained() -> None:
    """A refused key prints the line to paste; a changed host key stops."""
    assert ci.parse_probe("a", 255, "root@a: Permission denied (publickey).").ssh == "auth"
    assert ci.parse_probe("a", 255, "Host key verification failed.").ssh == "hostkey"
    assert ci.parse_probe("a", 255, "connect to host a port 22: No route to host").ssh == "none"
    refused = ci.parse_probe("10.0.0.12", 255, "Permission denied (publickey).")
    with (
        patch.object(ci, "_probe", return_value=[refused]),
        patch.object(ci, "_public_key", return_value="ssh-ed25519 AAAA root@n1"),
        patch.object(ci.click, "echo") as echo,
    ):
        assert ci._probe_with_keys(["10.0.0.12"], None, ask=False) is None  # type: ignore[arg-type]
    assert "ssh-ed25519 AAAA root@n1" in echo.call_args.args[0]
    assert "authorized_keys" in echo.call_args.args[0]


def test_each_node_owns_a_floating_ip() -> None:
    """The md5 rule can give one node two floating IPs and another none."""
    nodes = ["10.0.0.1", "10.0.0.2"]
    floating = ["10.0.0.7", "10.0.0.8", "10.0.0.9"]
    data = ci.build_config(nodes, floating, [("rgw:7480", False)], "/c.pem", [], [])
    assert [v["owner"] for v in data["vips"]] == [*nodes, nodes[0]]


def test_ssh_warning_is_not_an_install_path() -> None:
    """First contact: ssh prints "Permanently added" after the probe output (lab, 0.6.4)."""
    warning = "Warning: Permanently added '10.0.0.12' (ED25519) to the list of known hosts.\n"
    out = f"id\n---\n2: eth0    inet 10.0.0.12/24\n---\n---\n{warning}"
    assert ci.parse_probe("10.0.0.12", 0, out).install_path == ""
    out = out.replace(warning, f"/opt/herr-ober\n{warning}")
    assert ci.parse_probe("10.0.0.12", 0, out).install_path == "/opt/herr-ober"


def test_unreachable_backend_is_an_error() -> None:
    node = ci.parse_probe("10.0.0.11", 0, probe_out("a", [("eth0", "10.0.0.11/24")]))
    with patch.object(ci, "_run_on", return_value=(0, "000 rc=6\n")):
        lines, errors = ci.check_backends(node, None, [("s3.example.org:443", True)])  # type: ignore[arg-type]
    assert not lines and "cannot find this name" in errors[0]
    out = "403 rc=0\n10.20.0.9 dev eth1 src 10.20.0.5 uid 0\n"
    with patch.object(ci, "_run_on", return_value=(0, out)):
        lines, errors = ci.check_backends(node, None, [("rgw1:7480", False)])  # type: ignore[arg-type]
    assert not errors and "over eth1, source 10.20.0.5" in lines[0]


def test_el10_haproxy_rpm_checks_the_pinned_checksum(tmp_path: Path) -> None:
    """EL10 with HAProxy 3.0 downloads the RPM; a wrong checksum is refused; 3.4 skips it."""
    import hashlib

    from ober.commands import bootstrap as bs
    from ober.system import OSFamily, SystemInfo

    system = SystemInfo()
    system.os_family, system.os_id, system.os_version, system.arch = (
        OSFamily.RHEL,
        "almalinux",
        "10.1",
        "x86_64",
    )
    body = b"rpm bytes"
    answer = patch("urllib.request.urlopen")
    with (
        answer as urlopen,
        patch.object(bs, "get_haproxy_version", return_value="3.0.5"),
        patch.object(bs.tempfile, "mkdtemp", return_value=str(tmp_path)),
        patch.dict(bs.EL10_HAPROXY_SHA256, {"x86_64": hashlib.sha256(body).hexdigest()}),
    ):
        urlopen.return_value.__enter__.return_value.read.return_value = body
        path = bs._el10_haproxy_rpm(system)
        assert path and Path(path).read_bytes() == body
        assert urlopen.call_args.args[0].endswith("haproxy-3.4.8-1.el10.x86_64.rpm")
        urlopen.return_value.__enter__.return_value.read.return_value = b"changed"
        assert bs._el10_haproxy_rpm(system) is None
    with patch.object(bs, "get_haproxy_version", return_value="3.4.8"):
        assert not bs.el10_needs_haproxy_rpm(system)
    system.os_id = "amzn"
    assert not bs.el10_needs_haproxy_rpm(system)
