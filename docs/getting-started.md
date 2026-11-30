# Getting started

This page takes one node from an empty VM to running services. Repeat it on every node of the
cluster.

## Requirements

- Ubuntu 26.04+, RHEL 10+ (AlmaLinux 10, Rocky 10) running in a Proxmox (KVM) VM, or Amazon Linux 2027 on EC2.
- Python 3.12 or newer, and root access.
- Internet access during installation (packages, PyPI, and the HAProxy PPA on Ubuntu).
- For BGP mode, a BGP-capable upstream router with ECMP.

## 1. Prepare the Proxmox VM

Before installing, configure the VM for high throughput:

- **CPU:** type `host` (passes AES-NI/VAES through to HAProxy's TLS code).
- **Network:** SR-IOV VFs passed through to the VM. VirtIO with multiqueue (queues = vCPUs) is
  a fallback that tops out at tens of Gbit/s.
- **Memory:** fixed size, ballooning off, 1G hugepages.
- **Hardware watchdog:** add device `Intel 6300ESB` with action `Reset`.

For host BIOS and kernel settings, a full VM config and a verification checklist, see
[Proxmox deployment](proxmox-deployment.md).

## 2. Install

=== "One-liner (recommended)"

    Use a release tag (see
    [releases](https://github.com/dirkpetersen/herr-ober/releases)), not `main`, so you run a
    reviewed script. `OBER_VERSION` makes the script install exactly that version.

    ```bash
    V=0.6.4
    curl -fsSL "https://raw.githubusercontent.com/dirkpetersen/herr-ober/v$V/install.sh" | sudo env OBER_VERSION=$V bash
    sudo ober bootstrap
    ```

    The installer installs pipx if needed, then `herr-ober` globally with
    `PIPX_HOME=/opt/pipx` and `PIPX_BIN_DIR=/usr/local/bin`. It also writes
    `/etc/profile.d/herr-ober.sh`, which exports both variables, so a later
    `pipx upgrade herr-ober` in a new root shell finds the global install.

=== "Manual install"

    ```bash
    sudo su -
    apt install -y pipx
    # Install globally (outside /root): the systemd units use ProtectHome=true
    export PIPX_HOME=/opt/pipx PIPX_BIN_DIR=/usr/local/bin
    pipx install 'herr-ober[bgp]'   # [bgp] pins ExaBGP to the tested 4.2.x series
    ober bootstrap
    ```

=== "Amazon Linux 2027"

    There is no pipx package, so the one-liner installs pipx into its own venv at
    `/opt/pipx-tool`. You can also install into a plain venv outside `/root` and `/home`:

    ```bash
    sudo python3 -m venv /opt/herr-ober
    sudo /opt/herr-ober/bin/pip install 'herr-ober[bgp]'
    sudo ln -sf /opt/herr-ober/bin/ober /usr/local/bin/ober
    sudo ober bootstrap
    ```

    Amazon Linux has no NetworkManager, so in BGP mode `ober config` puts the VIPs on
    `lo-vip` with systemd-networkd (`/etc/systemd/network/60-lo-vip.{netdev,network}`).

!!! note "Why a global pipx install"
    The generated systemd units use `ProtectHome=true` and cannot see `/root`. If the install
    or venv path is under `/root` or `/home`, bootstrap falls back to `ProtectHome=read-only`
    and prints a warning recommending a global reinstall.

### Upgrading from v0.3.0 or earlier

Re-run the one-liner. The old install lived under `/root/.local/pipx`; the installer prints how
to keep it (`sudo ober bootstrap /root/.local/pipx/venvs/herr-ober`) or copy its `etc/` to
`/opt/pipx/venvs/herr-ober/etc`. Herr Ober no longer depends on a hostlist package, so
reinstall into a clean venv so that no stale `hostlist` package stays:

```bash
PIPX_HOME=/opt/pipx PIPX_BIN_DIR=/usr/local/bin pipx reinstall herr-ober
sudo ober upgrade   # installs ExaBGP again if the reinstall removed it, and rewrites the units
```

For later upgrades of a running cluster, follow the
[rolling upgrade](operations.md#rolling-upgrade) steps.

## 3. Bootstrap

`sudo ober bootstrap` runs once per node. It:

1. Creates the directories under the install path and writes the install pointer
   `/etc/ober/install_path`.
2. Writes kernel tuning to `/etc/sysctl.d/99-herr-ober.conf` (including conntrack limits) and
   applies it (see [Architecture](architecture.md)).
3. Installs `haproxy`, `keepalived` and `frr` (only its `bfdd` is used, for BFD) from the OS
   packages and disables their distro units. On Ubuntu it first adds `ppa:vbernat/haproxy-3.4`
   (it builds only for Ubuntu 26.04 and later, so bootstrap refuses 24.04 and Debian). On Amazon Linux 2027
   it installs `haproxy-awslc` and no `frr` (AL2027 has no such package, so no BFD). RHEL 10
   ships HAProxy 3.0, so bootstrap downloads the HAProxy 3.4 RPM from the herr-ober releases,
   checks its pinned SHA-256 and installs it (see
   [HAProxy 3.4 on RHEL 10](https://github.com/dirkpetersen/herr-ober#haproxy-34-on-rhel-10)). On RHEL it keeps SELinux enforcing and
   loads the `herr_ober` policy module (see [Architecture](architecture.md#d-selinux-rhel-only)).
4. Installs ExaBGP with pip into the venv `ober` runs from (`exabgp>=4.2,<5`).
5. Writes the systemd units `ober-http`, `ober-bgp` and `ober-ha` (plus the `ober watch` and
   blocklist sync units, which are enabled only when needed).
6. Writes initial configuration templates.
7. Arms the systemd hardware watchdog with a drop-in (`RuntimeWatchdogSec=10s`).
8. Only with `--firewall`: enables ufw (Ubuntu) or firewalld (RHEL) and allows the SSH
   port(s) first, then 443/tcp, VRRP and BFD (3784/udp). An already active firewall gets only
   443/tcp, VRRP and 3784/udp.
   Port 80, BGP and the stats port are not opened. Without `--firewall` no firewall is changed.

When `ober` runs from a venv (the pipx install above), bootstrap reuses an existing install
pointer, or else installs into that venv. Outside a venv, give the install path explicitly:

```bash
sudo ober bootstrap /opt/ober
```

If bootstrap fails midway, run `sudo ober uninstall` before retrying. See
[Configuration](configuration.md#install-path) for how later commands find the install path.

## 4. Configure

**Quickest way: the whole cluster in one command.** On one node, or on any host with ober that
can SSH to the nodes as a user with `sudo -n`:

```bash
sudo ober cluster init 10.0.0.11 10.0.0.12 10.0.0.13 10.0.0.100 10.0.0.101 10.0.0.102 \
    --backend s3.example.org --cert /path/fullchain-and-key.pem
```

- **IPs:** give the server addresses and the floating IPs in one list. Init logs in to each
  address. An address that a server has on a network card is a node. An address that no server
  has is a floating IP (a keepalived VIP): clients connect to it, and it moves to another node
  when one fails. Init stops when another device already uses a floating IP. When an address
  does not answer at all, init asks if it is a new floating IP or a server that is switched off.
  Give one floating IP per node, so all nodes carry traffic (DNS round robin). With one floating
  IP, only one node serves at a time.
- **SSH:** init logs in as the user that runs it (root with `sudo`). When a server does not
  accept that user's SSH key yet, init shows one line to paste on that server and checks again.
  It makes an SSH key when the user has none, and it trusts a server's host key on first contact
  (a changed host key stops init).
- **Backend:** `host[:port]` or `https://host`. Port 443 (the default) uses TLS. Repeat
  `--backend` for more servers. Init connects to each backend from each node first and stops
  with the reason when one cannot reach it (unknown name, refused, no answer, untrusted TLS
  certificate). It shows the network card and source address that each node uses for each
  backend. Linux already sends backend traffic out of the card on the backend VLAN, so ober
  does not set this. Init warns when backend traffic goes out of the client-side card on a host
  that has more cards.
- **Certificate:** without `--cert`, init uses the certificate that the nodes already have. The
  S3 hostnames come from the certificate SAN. When no node has one, `--name s3.example.org`
  (or the name you type when init asks) makes a temporary self-signed certificate for that name
  and its bucket names (`*.s3.example.org`). Clients do not trust it: install a real one later
  with `sudo ober cert install --all-nodes FILE.pem`, or let lego renew one (see Certificates).
- **DNS:** at the end, init prints the DNS records to add: each S3 name (and `*.name`) with
  one A record per floating IP.
- **Public VIPs** need `--allow CIDR` for the client networks, because internet VIPs deny all
  other sources.
- Init installs ober (from this version's release tag) and runs `ober bootstrap` where needed,
  writes `ober.yaml` and `ober.local.yaml` (`local_ip`) on each node, and starts ober, one node
  at a time. It always uses keepalived mode: BGP needs the AS numbers and the router address
  from your network team. On RHEL 10, bootstrap installs HAProxy 3.4 itself (see [Bootstrap](#3-bootstrap)).
- Init shows its plan and asks before it changes anything (`-y` skips all questions; then an
  address that does not answer becomes a floating IP, so a switched-off server must be on).
  After each server starts, init waits until it is healthy (up to 90 s) and stops there if
  not, so a problem never reaches the next server. When a step fails, init says where and why.
  Fix it and run the same command again.
- **New servers on Amazon Linux 2027:** its pip installs only packages that are older than one
  day (`uploaded-prior-to` in `/etc/pip.conf`). Init runs `install.sh` with `OBER_VERSION`,
  which allows that one version, so a new server gets the same version on release day too.
  Init then checks the installed version.

`sudo ober config` on a node with no `ober.yaml` asks the same things, each with an example:
the IPs, the storage address, the certificate file (Enter = the one the servers have, or a
temporary one for the S3 name it then asks for) and, only
when a floating IP is a public address, the client networks. Then it runs `ober cluster init`.
Answer "no" to the first question for the full wizard.

**Full wizard:** the interactive wizard selects the HA mode (BGP or Keepalived) and configures VIPs, backends
and certificates:

```bash
sudo ober config
```

Choose BGP mode if you have a BGP-capable router for ECMP load balancing. Choose Keepalived
mode for VRRP-based failover without BGP. Every prompt is prefilled from `ober.yaml`.
`ober config --dry-run` validates and previews the result without root and without applying
anything. To edit `ober.yaml` by hand instead, use `sudo ober config --non-interactive` or
`sudo ober apply` (see [Operations](operations.md)). The wizard and the YAML file are described
in [Configuration](configuration.md).

## 5. Verify and start

```bash
ober doctor        # prerequisites and configuration
sudo ober test     # BGP neighbors or keepalived peers, backends, certificate
sudo ober start    # ober-http first, then ober-bgp or ober-ha
ober status        # service state, versions, VIPs, backends (--check for a one-line summary)
```

Check the health endpoint directly with:

```bash
curl http://127.0.0.1:8404/health
```

## Example: three-node keepalived cluster

For a three-node keepalived cluster without BGP, on node 1:

```bash
sudo ober bootstrap
sudo ober config
# Select: Keepalived/VRRP mode
# Peers: 10.0.0.2,10.0.0.3 (IP addresses, not hostnames)
# VIPs: 192.168.1.100,192.168.1.101,192.168.1.102 (one per node)
sudo ober start
```

Repeat the same steps on nodes 2 and 3 with the matching peer IPs and the same VIPs, or keep one
`ober.yaml` for all nodes and use `ober push` (see
[One ober.yaml for the whole cluster](operations.md#one-oberyaml-for-the-whole-cluster)).
Each VIP gets an owner node: by default the md5 of the VIP picks it, or set `vips[].owner`
(see [Configuration](configuration.md#vips)). Then publish all VIPs under one name with DNS
round-robin:

```text
s3.example.com  IN  A  192.168.1.100
s3.example.com  IN  A  192.168.1.101
s3.example.com  IN  A  192.168.1.102
```

## Example: BGP/ECMP cluster

Every node announces the same VIP(s). Run `sudo ober bootstrap` and `sudo ober config` on each
node, select BGP/ECMP mode and enter the local and peer AS numbers, the BGP neighbor IP(s), the
router ID and the local address. Then run `sudo ober test`, which checks that TCP port 179 is
reachable on every neighbor, and `sudo ober start`. On the router, configure the nodes as BGP
neighbors with ECMP. A link failure is detected by the BGP hold time (3 s by default). For
0.9 s, set `bgp.bfd_enabled: true` (FRR `bfdd` next to ExaBGP) and enable BFD for the BGP
neighbors on the router (bird2: `protocol bfd { }` and `bfd on;`).
