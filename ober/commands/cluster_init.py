#!/usr/bin/env python3
"""Ober cluster init: set up a keepalived cluster from a list of IPs, a backend and a cert.

``ober cluster init 10.0.0.11 10.0.0.12 10.0.0.13 10.0.0.100 --backend s3.example.org``
logs in to each IP over SSH. An IP that a host has on a NIC (prefix shorter than /32) is a
node. The other IPs (no SSH, or held as /32 like a VIP) are floating IPs, one VIP each. A
floating IP that answers ping or ARP and is not on one of the nodes is in use, and init stops.
Init installs and bootstraps ober where needed, writes ober.yaml and ober.local.yaml
(``local_ip``) on each node, renders the configs and starts ober, one node at a time.
"""

import ipaddress
import json
import os
import pwd
import re
import shlex
import ssl
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import click
import yaml
from rich.console import Console
from rich.markup import escape

from ober import __version__
from ober.commands.cert import check_pem
from ober.commands.cluster import _run_on
from ober.config import LOCAL_CONFIG_NAME, OberConfig

console = Console()

PROBE = (
    "cat /etc/machine-id; echo ---; ip -o -4 addr show; echo ---; command -v ober; echo ---;"
    " cat /etc/ober/install_path 2>/dev/null; true"
)
# After an install: the node must run this version or newer (pip may hold back new releases)
VERSION_CHECK = (
    "v=$(ober --version 2>/dev/null | awk 'NR==1{{print $3}}');"
    ' [ -n "$v" ] || {{ echo "ober is not installed: see the install output above."; exit 1; }};'
    ' [ "$(printf \'%s\\n\' {v} "$v" | sort -V | head -1)" = {v} ] && exit 0;'
    ' echo "This server got ober $v, older than {v} on this host.";'
    ' grep -qs uploaded-prior-to /etc/pip.conf && echo "Its pip installs only packages that are'
    " older than the time in /etc/pip.conf (uploaded-prior-to). Wait until then, or run there:"
    " sudo PIPX_HOME=/opt/pipx PIPX_BIN_DIR=/usr/local/bin /usr/local/bin/pipx runpip"
    ' herr-ober install --uploaded-prior-to=P0D herr-ober=={v}"; exit 1'
)
# After start: wait up to 90 s until the node reports OK
HEALTH_WAIT = (
    "for i in $(seq 18); do sudo -n ober status --check >/dev/null 2>&1 && exit 0; sleep 5;"
    " done; sudo -n ober status --check; exit 1"
)
# A file, not "curl | bash": a pipe hides a failed download (bash exits 0 on empty input)
INSTALL = (
    "f=$(mktemp) && curl -fsSL -o $f"
    " https://raw.githubusercontent.com/dirkpetersen/herr-ober/v{v}/install.sh"
    " && sudo -n env OBER_VERSION={v} bash $f; rc=$?; rm -f $f; exit $rc"
)
_ADDR_RE = re.compile(r"^\d+:\s+(\S+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)/(\d+)", re.M)
_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
_ROUTE_RE = re.compile(r"\bdev\s+(\S+).*?\bsrc\s+(\S+)")


@dataclass
class Host:
    """What one SSH login to an IP found."""

    ip: str
    machine_id: str = ""
    addrs: list[tuple[str, str, int]] = field(default_factory=list)  # (dev, ip, prefix)
    has_ober: bool = False
    install_path: str = ""
    error: str = ""

    @property
    def dev(self) -> str:
        """The NIC that holds this IP."""
        return next((d for d, a, _ in self.addrs if a == self.ip), "")

    @property
    def ssh(self) -> str:
        """``ok``, ``auth`` (SSH answers, the key is refused), ``hostkey`` or ``none``."""
        e = self.error.lower()
        if not e:
            return "ok"
        if "permission denied" in e:
            return "auth"
        if "host key" in e or "identification has changed" in e:
            return "hostkey"
        return "none"

    @property
    def is_node(self) -> bool:
        """The host has this IP on a NIC as a normal address (a VIP is a /32)."""
        return any(a == self.ip and p < 32 for _, a, p in self.addrs)


def parse_probe(ip: str, rc: int, out: str) -> Host:
    """Read the output of PROBE."""
    parts = out.split("---\n")
    if rc != 0 or len(parts) < 4:
        return Host(ip, error=(out.strip().splitlines() or [f"exit {rc}"])[-1][:200])
    return Host(
        ip,
        machine_id=parts[0].strip(),
        addrs=[(d, a, int(p)) for d, a, p in _ADDR_RE.findall(parts[1])],
        has_ober=bool(parts[2].strip()),
        # stderr follows stdout here, so take only a path (not an SSH or shell warning)
        install_path=next((x for x in parts[3].splitlines() if x.startswith("/")), ""),
    )


def classify(hosts: list[Host]) -> tuple[list[Host], list[str], list[str]]:
    """Nodes, floating IPs and errors. Two IPs of one machine as nodes is an error."""
    nodes = [h for h in hosts if h.is_node]
    floating = [h.ip for h in hosts if not h.is_node]
    errors = []
    seen: dict[str, str] = {}
    for h in nodes:
        if h.machine_id in seen:
            errors.append(
                f"{h.ip} and {seen[h.machine_id]} are two addresses of the same server."
                " Give only one address per server."
            )
        seen[h.machine_id] = h.ip
    held = {a for h in nodes for _, a, _ in h.addrs}
    for ip in floating:
        on_host = next((h for h in hosts if h.ip == ip and not h.error), None)
        if on_host and ip not in held:  # SSH works and the IP is a /32, but not on a node
            errors.append(
                f"{ip} is an extra address of a server that is not in your list. Remove {ip},"
                " or add the main address of that server."
            )
    if len(nodes) < 2:
        errors.append(
            f"Ober found {len(nodes)} server(s) it can log in to. A cluster needs 2 or more:"
            " give the main address of each server."
        )
    if not floating:
        errors.append(
            "All addresses belong to servers. Add one free address per server: clients"
            " connect to these floating IPs, and they move to another server when one fails."
        )
    return nodes, floating, errors


def parse_backend(text: str) -> tuple[str, bool]:
    """``host[:port]`` or ``https://host[/...]`` -> (``host:port``, tls). Default: 443, TLS."""
    url = text.strip()
    scheme, _, rest = url.rpartition("://")
    hostport = rest.split("/", 1)[0]
    host, _, port = hostport.rpartition(":") if ":" in hostport else (hostport, "", "")
    if not host:
        raise click.BadParameter(f"{text!r} has no host name, example: s3.example.org")
    port = port or ("80" if scheme == "http" else "443")
    if not port.isdigit():
        raise click.BadParameter(f"{text!r} has a bad port, example: rgw1.example.org:7480")
    return f"{host}:{port}", scheme == "https" or (scheme != "http" and port == "443")


def cert_hostnames(text: str) -> list[str]:
    """The SAN DNS names of a PEM without wildcards (``*.x`` covers buckets of ``x``)."""
    fd, tmp = tempfile.mkstemp(suffix=".pem")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        info = ssl._ssl._test_decode_cert(tmp)  # type: ignore[attr-defined]
    finally:
        os.unlink(tmp)
    names = [v.lower() for k, v in info.get("subjectAltName", ()) if k == "DNS"]
    return [n for n in dict.fromkeys(names) if not n.startswith("*.")]


def self_signed(names: list[str]) -> str:
    """A PEM (EC key plus a self-signed cert for each name and ``*.name``) made with openssl."""
    sans = ",".join(f"DNS:{n},DNS:*.{n}" for n in names)
    with tempfile.TemporaryDirectory() as tmp:
        key, crt = f"{tmp}/key.pem", f"{tmp}/crt.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
             "-nodes", "-days", "825", "-subj", f"/CN={names[0]}",
             "-addext", f"subjectAltName={sans}", "-keyout", key, "-out", crt],
            check=True, capture_output=True,
        )  # fmt: skip
        return Path(crt).read_text() + Path(key).read_text()


def dns_records(hostnames: list[str], floating: list[str]) -> list[str]:
    """The A records clients need: each S3 name and its bucket names on every floating IP."""
    return [f"{n}  A  {ip}" for h in hostnames for n in (h, f"*.{h}") for ip in floating]


def build_config(
    nodes: list[str],
    floating: list[str],
    backends: list[tuple[str, bool]],
    cert_path: str,
    hostnames: list[str],
    allow: list[str],
) -> dict[str, Any]:
    """The shared ober.yaml (no per-node values) as a dict."""
    internet = [ip for ip in floating if ipaddress.ip_address(ip).is_global]
    data: dict[str, Any] = {
        "ha_mode": "keepalived",
        "nodes": nodes,
        "keepalived": {"peers": nodes},
        "vips": [
            {
                "address": ip,
                "exposure": "internet" if ip in internet else "internal",
                "owner": nodes[i % len(nodes)],  # the md5 rule can give one node two VIPs
            }
            for i, ip in enumerate(floating)
        ],
        "backends": [
            {
                "name": "s3",
                "servers": [s for s, _ in backends],
                "tls": backends[0][1],
                "health_check_expect": "rstatus ^[234]",  # S3 answers / with 403 without auth
            }
        ],
        "certs": {"path": cert_path},
        "security": {"s3_hostnames": hostnames},
    }
    if internet:
        data["security"]["allowlist"] = allow
    return data


def _in_use(probe_node: str, config: OberConfig, ip: str) -> bool:
    """True when ``ip`` answers ping or has a MAC in the probe node's ARP table."""
    q = shlex.quote(ip)
    _, out = _run_on(
        probe_node, config, f"ping -c 2 -W 1 {q} >/dev/null 2>&1 && echo ANSWER; ip neigh show {q}"
    )
    return "ANSWER" in out or "lladdr" in out


CURL_ERRORS = {
    6: "cannot find this name: check the spelling and the DNS server of this server",
    7: "the connection is refused: check the port, and that the storage service runs",
    28: "no answer: check the network and firewalls between this server and the storage",
    35: "the TLS handshake fails: is this port HTTPS?",
    60: "its TLS certificate is not trusted by this server",
}


def check_backends(
    node: Host, config: OberConfig, backends: list[tuple[str, bool]]
) -> tuple[list[str], list[str]]:
    """Lines to show and errors: can ``node`` reach each backend, and over which NIC."""
    lines, errors = [], []
    nics = {d for d, _, p in node.addrs if d != "lo" and p < 32}  # lo-vip has only /32s
    for server, tls in backends:
        url = shlex.quote(f"{'https' if tls else 'http'}://{server}/")
        _, out = _run_on(
            node.ip,
            config,
            f"curl -sS -o /dev/null --max-time 10 -w '%{{http_code}}' {url}; echo \" rc=$?\";"
            f" ip route get $(getent ahostsv4 {shlex.quote(server.rsplit(':', 1)[0])}"
            " | awk 'NR==1{print $1}') 2>/dev/null",
        )
        m = re.search(r"\brc=(\d+)", out)
        rc = int(m.group(1)) if m else 1
        if rc != 0:
            why = CURL_ERRORS.get(rc, f"curl error {rc}")
            errors.append(f"{node.ip} cannot reach the storage {server}: {why}.")
            continue
        route = _ROUTE_RE.search(out)
        via = f" over {route.group(1)}, source {route.group(2)}" if route else ""
        note = ""
        if route and route.group(1) == node.dev and len(nics) > 1:
            note = (
                " [yellow](the same network card as the clients, although this server has"
                " more: check the routes if the storage has its own network)[/yellow]"
            )
        lines.append(f"{node.ip}: reached {escape(server)}{via}{note}")
    return lines, errors


def _existing_cert(nodes: list[Host], config: OberConfig) -> tuple[str, str] | None:
    """(path, PEM) of a certificate that a node already uses, or None."""
    for node in nodes:
        _, out = _run_on(node.ip, config, "sudo -n ober --json status")  # exit 1/2 = not OK
        try:  # stderr follows the JSON in ``out``
            data = json.JSONDecoder().raw_decode(out[out.find("{") :])[0]
            path = data.get("certificate", {}).get("path", "")
        except (AttributeError, ValueError):
            path = ""
        if not path:
            continue
        rc, pem = _run_on(node.ip, config, f"sudo -n cat {shlex.quote(path)}")
        if rc == 0 and "PRIVATE KEY" in pem:
            return path, pem
    return None


def _public_key() -> str:
    """This user's SSH public key; makes an ed25519 key when there is none."""
    ssh = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".ssh"  # ssh uses this, not $HOME
    keys = sorted(ssh.glob("id_*.pub"))
    if not keys:
        ssh.mkdir(mode=0o700, exist_ok=True)
        key = ssh / "id_ed25519"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=False)
        keys = sorted(ssh.glob("id_*.pub"))
    return keys[0].read_text().strip() if keys else ""


def _forget_host_key(ip: str) -> None:
    """A VIP moves between servers: a saved host key for it would later look like an attack."""
    subprocess.run(["ssh-keygen", "-R", ip], capture_output=True, check=False)


def _probe(ips: list[str], config: OberConfig) -> list[Host]:
    with ThreadPoolExecutor(max_workers=min(16, len(ips))) as pool:
        return list(pool.map(lambda ip: parse_probe(ip, *_run_on(ip, config, PROBE)), ips))


def _probe_with_keys(ips: list[str], config: OberConfig, ask: bool) -> list[Host] | None:
    """Probe; while a server refuses this user's SSH key, show how to add it and try again."""
    user = pwd.getpwuid(os.getuid()).pw_name
    while True:
        hosts = _probe(ips, config)
        for h in hosts:
            if h.ssh == "hostkey":
                console.print(
                    f"[red]Error:[/red] {h.ip} shows another SSH host key than before. If you"
                    f" installed that server again, run: ssh-keygen -R {h.ip}, then start"
                    " again. If not, stop: someone may be between you and that server."
                )
                return None
        refused = [h.ip for h in hosts if h.ssh == "auth"]
        if not refused:
            return hosts
        key = _public_key()
        console.print(
            f"[yellow]{', '.join(refused)} answer(s) SSH but do not accept the key of {user}"
            " on this server yet.[/yellow] Log in to each of them once and run:"
        )
        click.echo(
            f"  sudo install -d -m 700 -o {user} -g $(id -gn {user}) ~{user}/.ssh && echo '{key}'"
            f" | sudo tee -a ~{user}/.ssh/authorized_keys"
        )
        console.print(
            "If one of these addresses is not one of your servers, another device uses it:"
            " remove it from the list and choose a free address."
        )
        if not ask:
            console.print("Then start ober cluster init again.")
            return None
        click.confirm("Done on all of them? Check again", default=True, abort=True)


def run_init(
    ips: list[str],
    backend_specs: list[str],
    cert_text: str | None,
    allow: list[str],
    yes: bool,
    names: list[str] | None = None,
) -> bool:
    """Set up the cluster. Returns False on any error (already printed)."""
    config = OberConfig.load()
    for ip in ips:
        try:
            ipaddress.IPv4Address(ip)
        except ValueError:
            console.print(f"[red]Error:[/red] {escape(ip)} is not an IP address like 10.0.0.11")
            return False
    try:
        backends = [parse_backend(b) for b in backend_specs]
    except click.BadParameter as exc:
        console.print(f"[red]Error:[/red] {escape(exc.message)}")
        return False
    if not backends:
        console.print("[red]Error:[/red] give the storage address, example: s3.example.org")
        return False
    if len({tls for _, tls in backends}) > 1:
        console.print("[red]Error:[/red] give only HTTPS or only HTTP storage addresses")
        return False

    ask = not yes and sys.stdin.isatty()
    found_hosts = _probe_with_keys(ips, config, ask)
    if found_hosts is None:
        return False
    hosts = found_hosts
    nodes, floating, errors = classify(hosts)
    for ip in floating:
        _forget_host_key(ip)
    held = {a for h in nodes for _, a, _ in h.addrs}
    for ip in floating:
        if ip in held or not nodes:
            continue
        if _in_use(nodes[0].ip, config, ip):
            errors.append(
                f"Another device already uses {ip}, but ober cannot log in to it. If {ip} is"
                " one of your servers, start SSH on it. If not, choose a free address."
            )
        elif ask and not click.confirm(
            f"{ip} does not answer at all. Use it as a floating IP? Say no if {ip} is one"
            " of your servers that is switched off.",
            default=True,
        ):
            errors.append(f"Start the server {ip}, then run ober cluster init again.")
    paths = {h.install_path for h in nodes if h.install_path}
    if len(paths) > 1:
        errors.append(
            f"The servers have ober in different folders ({', '.join(sorted(paths))})."
            " Use the same folder on all of them."
        )
    for node in nodes:
        lines, backend_errors = check_backends(node, config, backends)
        for line in lines:
            console.print(line)
        errors += backend_errors
    if errors:
        for e in errors:
            console.print(f"[red]Error:[/red] {escape(e)}")
        return False

    install = paths.pop() if paths else "/opt/herr-ober"
    cert_path = f"{install}/etc/certs/server.pem"
    if cert_text is None:
        found = _existing_cert(nodes, config)
        if found:
            cert_path, cert_text = found
            console.print(f"Using the certificate the nodes have: {escape(cert_path)}")
        else:
            if not names and ask:
                console.print(
                    "No server has a certificate yet. Ober can make a temporary one now"
                    " (self-signed: clients warn about it until you install a real one)."
                )
                names = (
                    click.prompt(
                        "S3 name clients use (example: s3.example.org), or Enter to stop",
                        default="",
                        show_default=False,
                    )
                    .replace(",", " ")
                    .split()
                )
            if not names:
                console.print(
                    "[red]Error:[/red] No server has a certificate yet. Give the file with the"
                    " certificate and its private key (--cert FILE.pem), or the S3 name"
                    " (--name s3.example.org) for a temporary self-signed one."
                )
                return False
            names = [n.lower() for n in names]
            bad = [n for n in names if not _NAME_RE.match(n)]
            if bad:
                console.print(
                    f"[red]Error:[/red] {escape(bad[0])} is not a name like s3.example.org"
                )
                return False
            try:
                cert_text = self_signed(names)
            except (OSError, subprocess.CalledProcessError) as exc:
                console.print(f"[red]Error:[/red] openssl could not make the certificate: {exc}")
                return False
            console.print(
                f"[yellow]Made a self-signed certificate for {', '.join(names)}.[/yellow]"
                " Clients do not trust it. To install a real one later, on one server run:"
                " sudo ober cert install --all-nodes FILE.pem (deploy/lego in the ober"
                " repository renews a free Let's Encrypt certificate automatically)."
            )
    hostnames = cert_hostnames(cert_text)
    cert_errors, cert_warnings = check_pem(cert_text, hostnames)
    for w in cert_warnings:
        console.print(f"[yellow]Warning:[/yellow] {escape(w)}")
    if cert_errors:
        for e in cert_errors:
            console.print(f"[red]Error:[/red] {escape(e)}")
        return False
    data = build_config([h.ip for h in nodes], floating, backends, cert_path, hostnames, allow)
    if "allowlist" in data["security"] and not allow:
        public = [v["address"] for v in data["vips"] if v["exposure"] == "internet"]
        console.print(
            f"[red]Error:[/red] {', '.join(public)} is a public internet address. Say which"
            " client networks may connect, for example --allow 192.0.2.0/24 (your office) or"
            " --allow 0.0.0.0/0 (everyone)."
        )
        return False

    console.print(f"[bold]Servers (nodes):[/bold] {', '.join(h.ip for h in nodes)}")
    console.print(f"[bold]Floating IPs (clients connect here):[/bold] {', '.join(floating)}")
    console.print(f"[bold]Storage:[/bold] {', '.join(s for s, _ in backends)}")
    console.print(f"[bold]S3 names (from the certificate):[/bold] {', '.join(hostnames) or 'any'}")
    if not yes:
        click.confirm("Set up ober on these servers, one at a time?", abort=True)

    text = yaml.safe_dump(data, sort_keys=False)
    for done, node in enumerate(nodes):
        console.print(f"[bold]== {node.ip}[/bold]")
        etc = shlex.quote(f"{install}/etc")
        steps: list[tuple[str, str, str | None]] = []
        # Also on a repeat: an earlier run may have left an older ober on this server
        check = VERSION_CHECK.format(v=__version__)
        install_cmd = INSTALL.format(v=__version__)
        steps.append(("install ober", f"({check}) >/dev/null 2>&1 || ({install_cmd})", None))
        steps.append(("check the ober version", check, None))
        if not node.install_path:
            steps.append(("bootstrap", f"sudo -n ober bootstrap -y {shlex.quote(install)}", None))
        cert_q = shlex.quote(cert_path)
        cert_dir, new = shlex.quote(os.path.dirname(cert_path)), shlex.quote(cert_path + ".new")
        steps += [
            (  # the cert first: haproxy -c fails without it
                "write the certificate",
                "sudo -n sh -c "
                + shlex.quote(
                    f"umask 077; mkdir -p {cert_dir} && cat > {new} && mv {new} {cert_q}"
                ),
                cert_text,
            ),
            (
                f"write {LOCAL_CONFIG_NAME}",
                f"sudo -n tee {etc}/{LOCAL_CONFIG_NAME} >/dev/null",
                f"local_ip: {node.ip}\n",
            ),
            (
                "write ober.yaml and apply it",
                # same mode running: gated reload; else the mode switch (stop, render, start)
                "if systemctl is-active -q ober-http && systemctl is-active -q ober-ha; then"
                " sudo -n ober apply --no-diff -f -; else sudo -n ober stop </dev/null >/dev/null"
                f" 2>&1; sudo -n tee {etc}/ober.yaml >/dev/null"
                " && sudo -n ober config --non-interactive; fi",
                text,
            ),
            ("start ober", "sudo -n ober start", None),
            ("health check", HEALTH_WAIT, None),
        ]
        for step, cmd, stdin in steps:
            rc, out = _run_on(node.ip, config, cmd, stdin=stdin)
            if rc != 0:
                console.print(out.rstrip(), markup=False)
                hint = ""
                if "password is required" in out:
                    hint = " The SSH user needs sudo without a password there."
                elif cmd == HEALTH_WAIT:
                    hint = (
                        " The server is not healthy after the start. Run 'sudo ober status' and"
                        " 'sudo ober logs' there to see why."
                    )
                console.print(
                    f"[red]Stopped on {escape(node.ip)}[/red] (step: {escape(step)}).{hint}"
                    " Fix the problem shown above and run the same command again; it is safe"
                    " to repeat."
                )
                if done:
                    console.print(f"Already set up: {', '.join(h.ip for h in nodes[:done])}")
                return False
    console.print("[green]Cluster set up.[/green] Check: ober cluster status")
    records = dns_records(hostnames, floating)
    if records:
        console.print(
            "Last step: in your DNS, add these records, so that clients find the floating"
            " IPs (the *. records are for bucket names in the address):"
        )
        for line in records:
            click.echo(f"  {line}")
    return True


@click.command("init")
@click.argument("ips", nargs=-1, required=True)
@click.option(
    "--backend",
    "backends",
    multiple=True,
    required=True,
    help="S3 endpoint host[:port] or https://host (repeat for more). Port 443 uses TLS.",
)
@click.option("--cert", type=click.File("r"), help="PEM (cert plus key). Default: the nodes' one.")
@click.option(
    "--name", "names", multiple=True, help="S3 name for a self-signed cert when none exists."
)
@click.option("--allow", multiple=True, help="Client CIDR allowed on public VIPs (repeat).")
@click.option("-y", "--yes", is_flag=True, help="Do not ask for confirmation.")
@click.pass_context
def init(
    ctx: click.Context,
    ips: tuple[str, ...],
    backends: tuple[str, ...],
    cert: Any,
    names: tuple[str, ...],
    allow: tuple[str, ...],
    yes: bool,
) -> None:
    """Set up a keepalived cluster from node IPs plus floating IPs (found over SSH)."""
    text = cert.read() if cert else None
    if not run_init(list(dict.fromkeys(ips)), list(backends), text, list(allow), yes, list(names)):
        ctx.exit(1)
