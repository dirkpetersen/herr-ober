"""Tests for the systemd unit templates, reload/restart and upgrade lifecycle."""

import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from ober.cli import main
from ober.commands import bootstrap as bs
from ober.commands import upgrade as up
from ober.config import OberConfig


def _units(tmp: Path) -> dict[str, str]:
    config = OberConfig(install_path=Path("/opt/ober"))
    with patch.object(bs, "run_command"):
        bs._create_systemd_services(config, Path("/opt/pipx/venvs/herr-ober"), tmp)
    return {f.name: f.read_text() for f in tmp.iterdir()}


def test_http_unit_is_master_worker_with_validated_reload(temp_dir: Path) -> None:
    lines = _units(temp_dir)["ober-http.service"].splitlines()
    assert "Type=notify" in lines
    cfg = "/opt/ober/etc/haproxy/haproxy.cfg"
    assert f"ExecStartPre=/usr/sbin/haproxy -Ws -f {cfg} -c" in lines
    assert any(x.startswith(f"ExecStart=/usr/sbin/haproxy -Ws -f {cfg} ") for x in lines)
    reloads = [x for x in lines if x.startswith("ExecReload=")]
    # The check runs first, so a bad config fails the reload before USR2 is sent
    assert reloads == [
        f"ExecReload=/usr/sbin/haproxy -Ws -f {cfg} -c",
        "ExecReload=/bin/kill -USR2 $MAINPID",
    ]
    assert not any(" -D " in x for x in lines)


@pytest.mark.parametrize("name", ["ober-bgp.service", "ober-ha.service"])
def test_ha_units_bound_to_and_wanted_by_http(temp_dir: Path, name: str) -> None:
    lines = _units(temp_dir)[name].splitlines()
    assert "BindsTo=ober-http.service" in lines
    assert "WantedBy=multi-user.target ober-http.service" in lines


def test_rerender_reports_only_changed_units(temp_dir: Path) -> None:
    config = OberConfig(install_path=Path("/opt/ober"))
    venv = Path("/opt/pipx/venvs/herr-ober")
    (temp_dir / "ober-http.service").write_text("[Service]\nType=forking\n")
    with patch.object(bs, "run_command") as run:
        changed = bs._create_systemd_services(config, venv, temp_dir)
        assert sorted(changed) == ["ober-bgp.service", "ober-ha.service", "ober-http.service"]
        assert bs._create_systemd_services(config, venv, temp_dir) == []
    assert ["systemctl", "daemon-reload"] in [c.args[0] for c in run.call_args_list]


def test_bootstrap_disables_distro_units() -> None:
    with patch.object(bs, "run_command") as run:
        bs._disable_distro_units()
    run.assert_called_once_with(
        ["systemctl", "disable", "--now", "haproxy", "keepalived", "frr"], check=False
    )


def test_exabgp_pin_matches_bgp_extra() -> None:
    pyproject = Path(__file__).parent.parent / "pyproject.toml"
    extras = tomllib.loads(pyproject.read_text())["project"]["optional-dependencies"]
    assert extras["bgp"] == [bs.EXABGP_SPEC]


# --- start / restart -------------------------------------------------------------------------


def _service_env(ha_mode: str, check_rc: int = 0, reload_fails: bool = False) -> Any:
    """Patch service.py; return the list that collects every command run."""
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_: Any) -> MagicMock:
        calls.append(cmd)
        if reload_fails and cmd[:2] == ["systemctl", "reload"]:
            raise subprocess.CalledProcessError(1, cmd)
        rc = check_rc if "-c" in cmd or "-t" in cmd else 0
        return MagicMock(returncode=rc, stdout="", stderr="[ALERT] bad keyword")

    config = MagicMock()
    config.ha_mode = ha_mode
    config.validate.return_value = ([], [])
    svc = MagicMock(is_active=True, is_enabled=True)
    patches = [
        patch("ober.cli.SystemInfo", return_value=MagicMock(is_root=True)),
        patch("ober.commands.service.OberConfig.load", return_value=config),
        patch("ober.commands.service.ServiceInfo.from_service_name", return_value=svc),
        patch("ober.commands.service.run_command", side_effect=fake_run),
        patch("ober.commands.service.time.sleep"),
        patch("ober.commands.service._drain", return_value=False),
    ]
    return calls, patches


def _invoke(args: list[str], **env: Any) -> tuple[Any, list[list[str]]]:
    calls, patches = _service_env(**env)
    for p in patches:
        p.start()
    try:
        result = CliRunner().invoke(main, args)
    finally:
        for p in patches:
            p.stop()
    return result, calls


def test_restart_default_is_validated_reload() -> None:
    result, calls = _invoke(["restart"], ha_mode="bgp")
    assert result.exit_code == 0, result.output
    assert calls[0][0] == "/usr/sbin/haproxy" and "-c" in calls[0]
    assert ["systemctl", "reload", "ober-http"] in calls
    assert not any("restart" in c for c in calls)


def test_restart_invalid_config_changes_nothing() -> None:
    result, calls = _invoke(["restart"], ha_mode="bgp", check_rc=1)
    assert result.exit_code == 1
    assert "bad keyword" in result.output
    assert not any(c[0] == "systemctl" for c in calls)


def test_restart_hard_invalid_config_keeps_running_haproxy() -> None:
    result, calls = _invoke(["restart", "--hard"], ha_mode="bgp", check_rc=1)
    assert result.exit_code == 1
    assert not any(c[0] == "systemctl" for c in calls)


def test_failed_reload_never_falls_back_to_restart() -> None:
    result, calls = _invoke(["restart"], ha_mode="bgp", reload_fails=True)
    assert result.exit_code == 1
    assert not any("restart" in c or "stop" in c for c in calls)


def test_restart_keepalived_validates_then_reloads() -> None:
    result, calls = _invoke(["restart"], ha_mode="keepalived")
    assert result.exit_code == 0, result.output
    assert any(c[0] == "/usr/sbin/keepalived" and "-t" in c for c in calls)
    assert ["systemctl", "reload", "ober-ha"] in calls


def test_restart_hard_restarts_http_and_starts_ha_unit() -> None:
    result, calls = _invoke(["restart", "--hard"], ha_mode="bgp")
    assert result.exit_code == 0, result.output
    assert ["systemctl", "restart", "ober-http"] in calls
    assert ["systemctl", "start", "ober-bgp"] in calls


@pytest.mark.parametrize(("mode", "other"), [("bgp", "ober-ha"), ("keepalived", "ober-bgp")])
def test_start_disables_other_mode_unit_before_http(mode: str, other: str) -> None:
    result, calls = _invoke(["start"], ha_mode=mode)
    assert result.exit_code == 0, result.output
    disable = ["systemctl", "disable", "--now", other]
    assert calls.index(disable) < calls.index(["systemctl", "start", "ober-http"])


# --- upgrade ---------------------------------------------------------------------------------


def _pipx_venv(tmp: Path) -> OberConfig:
    """A config whose venv looks like pipx: bin/python but no bin/pip."""
    config = OberConfig(install_path=tmp)
    config._venv_path_override = tmp / "venv"
    (tmp / "venv" / "bin").mkdir(parents=True)
    (tmp / "venv" / "bin" / "python").touch()
    return config


def test_exabgp_check_works_without_pip_and_stays_in_pinned_major(temp_dir: Path) -> None:
    config = _pipx_venv(temp_dir)
    out = MagicMock(
        returncode=0, stdout="exabgp (5.0.15)\nAvailable versions: 5.0.15, 4.2.25, 4.2.21\n"
    )
    with (
        patch.object(up, "get_exabgp_version", return_value="4.2.21"),
        patch("subprocess.run", return_value=out) as run,
    ):
        result = up._check_exabgp_update(config)
    assert run.call_args.args[0][:3] == [str(temp_dir / "venv/bin/python"), "-m", "pip"]
    assert result == {"current": "4.2.21", "available": "4.2.25", "update_available": True}


def test_exabgp_upgrade_uses_python_m_pip_and_pin(temp_dir: Path) -> None:
    config = _pipx_venv(temp_dir)
    with patch.object(up, "run_command") as run:
        up._upgrade_exabgp(config)
    python = str(temp_dir / "venv/bin/python")
    run.assert_called_once_with(
        [python, "-m", "pip", "install", "--upgrade", bs.EXABGP_SPEC], timeout=600
    )


def test_upgrade_rerenders_units_and_reenables_ha_unit(temp_dir: Path) -> None:
    config = OberConfig(install_path=temp_dir)
    with (
        patch.object(up, "_create_systemd_services", return_value=["ober-http.service"]) as cs,
        patch.object(up, "ServiceInfo") as svc,
        patch.object(up, "run_command") as run,
        patch.object(up, "_allow_haproxy_backend_ports") as sebool,
        patch.object(up, "_own_state_dir"),
        patch.object(up, "_get_current_venv_path", return_value=None),
    ):
        svc.from_service_name.return_value.is_enabled = True
        up._rerender_units(config)
    sebool.assert_called_once_with(config.install_path)
    cs.assert_called_once_with(config, config.venv_path)
    run.assert_called_once_with(["systemctl", "enable", "ober-bgp"], check=False)


def test_upgrade_units_use_running_venv_without_venv_path(temp_dir: Path) -> None:
    # ober.yaml without venv_path, <install>/venv empty: the units must use the running venv
    config = OberConfig(install_path=temp_dir)
    (temp_dir / "venv").mkdir()
    with (
        patch.object(up, "_create_systemd_services", return_value=[]) as cs,
        patch.object(up, "ServiceInfo"),
        patch.object(up, "run_command"),
        patch.object(up, "_allow_haproxy_backend_ports"),
        patch.object(up, "_own_state_dir"),
        patch.object(up, "_get_current_venv_path", return_value=Path("/opt/herr-ober")),
    ):
        up._rerender_units(config)
        assert up._venv_pip(config) is None  # /opt/herr-ober/bin/python does not exist here
    cs.assert_called_once_with(config, Path("/opt/herr-ober"))


def test_upgrade_rewrites_keepalived_conf_and_restores_on_bad_check(temp_dir: Path) -> None:
    """Upgrade writes the new keepalived.conf and reloads; a failed check puts the old one back."""
    from ober.config import VIPConfig

    config = OberConfig(install_path=temp_dir, ha_mode="keepalived", local_ip="10.0.0.1")
    config.vips = [VIPConfig(address="10.0.0.100")]
    config.keepalived_config_path.parent.mkdir(parents=True)
    path = config.keepalived_config_path
    for check_rc, want_reload in ((0, True), (1, False)):
        path.write_text("old\n")
        with (
            patch.object(up, "ServiceInfo") as svc,
            patch.object(up, "run_command", return_value=MagicMock(returncode=check_rc)) as run,
            patch("ober.system.SystemInfo.get_local_ip", return_value="10.0.0.1"),
        ):
            svc.from_service_name.return_value.is_active = True
            up._rerender_keepalived(config)
        reloaded = ["systemctl", "reload", "ober-ha"] in [c.args[0] for c in run.call_args_list]
        assert reloaded is want_reload
        assert ("ober health --once" in path.read_text()) is want_reload


def test_exabgp_check_offers_install_when_missing(temp_dir: Path) -> None:
    config = _pipx_venv(temp_dir)
    out = MagicMock(returncode=0, stdout="Available versions: 5.0.15, 4.2.25\n")
    with (
        patch.object(up, "get_exabgp_version", return_value=None),
        patch("subprocess.run", return_value=out),
    ):
        result = up._check_exabgp_update(config)
    assert result["update_available"] is True


def test_ha_units_can_write_the_state_dir(temp_dir: Path) -> None:
    units = _units(temp_dir)
    # ProtectSystem=strict: without this the health/notify state files are never written
    assert "ReadWritePaths=-/opt/ober/var/run" in units["ober-bgp.service"].splitlines()
    assert "ReadWritePaths=/run -/opt/ober/var/run" in units["ober-ha.service"].splitlines()


def test_restart_keepalived_checks_before_haproxy_reload() -> None:
    result, calls = _invoke(["restart"], ha_mode="keepalived", check_rc=1)
    assert result.exit_code == 1
    assert ["systemctl", "reload", "ober-http"] not in calls


def test_uninstall_removes_kernel_tuning_files(tmp_path: Path) -> None:
    from unittest.mock import patch

    from ober.commands import uninstall

    sysctl, modules = tmp_path / "99-herr-ober.conf", tmp_path / "herr-ober.conf"
    sysctl.write_text("x")
    modules.write_text("nf_conntrack\n")
    with patch.object(uninstall, "run_command") as run:
        uninstall._remove_kernel_tuning(sysctl, modules)
        uninstall._remove_kernel_tuning(sysctl, modules)  # nothing left: no error
    assert not sysctl.exists() and not modules.exists()
    assert run.call_count == 1


def test_http_unit_allows_selinux_domain_switch(temp_dir: Path) -> None:
    # NoNewPrivileges blocks init_t -> haproxy_t; HAProxy then cannot create /run/ober sockets
    units = _units(temp_dir)
    assert "NoNewPrivileges=true" not in units["ober-http.service"]
    assert "NoNewPrivileges=true" not in units["ober-ha.service"]  # VRRP raw socket, ping


def _selinux_cmds(state: str, tools: bool = True, fail: str = "") -> list[list[str]]:
    def run(cmd: list[str], **_kw: object) -> MagicMock:
        return MagicMock(stdout=state + "\n", returncode=1 if fail and fail in cmd else 0)

    with (
        patch.object(bs, "check_command_exists", side_effect=lambda t: tools or t == "getenforce"),
        patch.object(bs, "run_command", side_effect=run) as rc,
    ):
        bs._allow_haproxy_backend_ports(Path("/opt/herr-ober"))
    return [c.args[0] for c in rc.call_args_list]


def test_selinux_module_replaces_permissive_domain() -> None:
    for state, expected in (("Enforcing", True), ("Permissive", True), ("Disabled", False)):
        cmds = _selinux_cmds(state)
        assert (["setsebool", "-P", "haproxy_connect_any", "1"] in cmds) is expected
        assert any(c[:2] == ["semodule", "-i"] for c in cmds) is expected
        spec = r"/opt/herr\-ober/var/run(/.*)?"
        assert (["semanage", "fcontext", "-a", "-t", "ober_state_t", spec] in cmds) is expected
        assert (["semanage", "permissive", "-d", "keepalived_t"] in cmds) is expected
        assert ["semanage", "permissive", "-a", "keepalived_t"] not in cmds


def test_selinux_falls_back_to_permissive_domain() -> None:
    # no checkmodule (or a failed build): keepalived mode must still work
    for cmds in (_selinux_cmds("Enforcing", tools=False), _selinux_cmds("Enforcing", fail="-i")):
        assert ["semanage", "permissive", "-d", "keepalived_t"] not in cmds
    assert ["semanage", "permissive", "-a", "keepalived_t"] in _selinux_cmds("Enforcing", fail="-i")
    # an existing label rule (bootstrap again) is modified, not an error
    cmds = _selinux_cmds("Enforcing", fail="-a")
    assert any(c[:3] == ["semanage", "fcontext", "-m"] for c in cmds)
    with (
        patch.object(bs, "check_command_exists", return_value=False),
        patch.object(bs, "run_command") as run,
    ):
        bs._allow_haproxy_backend_ports(Path("/x"))
    run.assert_not_called()


def test_selinux_module_compiles() -> None:
    checkmodule = shutil.which("checkmodule")
    if not checkmodule:
        pytest.skip("checkmodule not installed")
    with tempfile.TemporaryDirectory() as tmp:
        te = Path(tmp) / "herr_ober.te"
        te.write_text(bs.SELINUX_MODULE)
        out = subprocess.run(
            [checkmodule, "-M", "-m", "-o", str(te.with_suffix(".mod")), str(te)],
            capture_output=True,
            text=True,
        )
    assert out.returncode == 0, out.stderr


def test_state_dir_owned_by_exabgp_user(temp_dir: Path) -> None:
    # ExaBGP drops to nobody, and so does the health process that writes ober-health.json
    config = OberConfig(install_path=temp_dir)
    with patch.object(bs.os, "chown") as chown:
        bs._own_state_dir(config)
    nobody = bs.pwd.getpwnam("nobody")
    chown.assert_called_once_with(config.health_state_path.parent, nobody.pw_uid, nobody.pw_gid)


def test_watchdog_dropin(temp_dir: Path) -> None:
    # Amazon Linux 2027 has no /etc/systemd/system.conf, so only a drop-in works everywhere
    dropin = temp_dir / "system.conf.d" / "90-herr-ober-watchdog.conf"
    with patch.object(bs, "run_command") as run:
        bs._configure_watchdog(dropin)
    assert dropin.read_text().startswith("[Manager]\nRuntimeWatchdogSec=10s\n")
    assert run.call_count == int(Path("/dev/watchdog").exists())  # re-exec only with a device


def test_uninstall_removes_label_before_module() -> None:
    from ober.commands import uninstall

    with (
        patch.object(uninstall, "check_command_exists", return_value=True),
        patch.object(uninstall, "run_command") as run,
    ):
        uninstall._remove_selinux_module(Path("/opt/herr-ober"))
    cmds = [c.args[0] for c in run.call_args_list]
    assert cmds == [
        ["semanage", "fcontext", "-d", r"/opt/herr\-ober/var/run(/.*)?"],
        ["semodule", "-r", "herr_ober"],
    ]
