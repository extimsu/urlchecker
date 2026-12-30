# Monitor virtual machines on Hetzner Cloud

This guide sets up one Linux server that pings all your VMs every second and tells Prometheus which ones it cannot reach. The VM list comes from the Hetzner Cloud API, so new VMs are added and deleted ones are dropped without any manual work.

```mermaid
flowchart LR
    api["Hetzner Cloud API"]
    subgraph host [Monitoring server]
        script["hetzner-targets.py<br/>every 5 minutes"]
        file["targets.txt"]
        uc["urlchecker<br/>systemd service"]
    end
    vms[("Your VMs")]
    prom["Prometheus"]
    am["Alertmanager"]

    api -->|server list| script --> file --> uc
    uc -->|"ping every second,<br/>TCP port every 30 s"| vms
    prom -->|scrapes port 9090| uc
    prom -->|alerts| am
```

You need:

- a Linux server with systemd, Python 3.9 or later, and glibc 2.34 or later (Ubuntu 22.04, Debian 12 or newer);
- a read-only API token for each Hetzner Cloud project (**Security → API tokens** in the console);
- Prometheus.

All files are in [`contrib/vm`](../contrib/vm). There is also an Ansible role: do step 1, then go to [Install with Ansible](#install-with-ansible) instead of steps 2 to 4.

## 1. Choose the address to check

| | Public address (default) | Private address (`--private`) |
|---|---|---|
| Checks | The path over the internet or Hetzner's public network | The Hetzner private network |
| The monitoring server | Can be anywhere | Must be in the same private network |
| Hetzner firewall | Must let the checks in | Doesn't filter private networks |

For public addresses, add two inbound rules to the VMs' Hetzner firewall, with the monitoring server's IP as the only source: ICMP, and TCP port 22. A firewall inside the VM must allow the same in both cases.

## 2. Install the files

On the monitoring server, as root:

```bash
arch=amd64   # or arm64
curl -fsSLO https://github.com/extimsu/urlchecker/releases/download/v0.4.0/urlchecker_0.4.0_linux_$arch.tar.gz
tar xzf urlchecker_0.4.0_linux_$arch.tar.gz urlchecker
git clone --depth 1 https://github.com/extimsu/urlchecker src

install -m 755 urlchecker src/contrib/vm/hetzner-targets.py /usr/local/bin/
install -m 644 src/contrib/vm/urlchecker*.service src/contrib/vm/urlchecker*.timer /etc/systemd/system/
install -d /etc/urlchecker
install -m 600 /dev/null /etc/urlchecker/hcloud.env
```

## 3. Add the API token

Put the token in `/etc/urlchecker/hcloud.env`. For several projects, separate the tokens with spaces:

```ini
HCLOUD_TOKEN="token-of-project-1 token-of-project-2"
```

To change the options, run `systemctl edit --full urlchecker-targets.service` and edit `ExecStart`:

| Option | Meaning |
|--------|---------|
| `--private` | Check the private address instead of the public one |
| `--tcp 22` | Also connect to this port on every VM; repeat it for more ports |
| `--selector 'env=prod'` | Only VMs that match this [label selector](https://docs.hetzner.cloud/) |

## 4. Start it

```bash
systemctl daemon-reload
systemctl start urlchecker-targets.service      # writes the first target list
systemctl enable --now urlchecker-targets.timer urlchecker.service
```

Check that VMs answer:

```bash
journalctl -u urlchecker-targets -n 5           # "120 servers, 240 targets"
curl -s localhost:9090/metrics | grep icmp_requests_total | head
```

`/metrics` has no login or encryption. Let only Prometheus reach port 9090.

## 5. Connect Prometheus

Copy [`alerts.yaml`](../contrib/vm/alerts.yaml) to the Prometheus server and add:

```yaml
rule_files:
  - alerts.yaml
scrape_configs:
  - job_name: urlchecker          # the alert rules expect this name
    static_configs:
      - targets: ["monitoring-server:9090"]
```

| Alert | Fires when |
|-------|-----------|
| `VMUnreachable` | A VM has answered no ping for about 4 minutes |
| `VMPacketLoss` | More than 5% of pings, but not all, are lost for 10 minutes |
| `VMPortDown` | A TCP port check fails for 5 minutes |
| `VMNotChecked` | A VM is on the list but cannot be pinged, for example because there is no route to it |
| `UrlcheckerDown` | Prometheus cannot reach urlchecker, so nothing is being checked |
| `UrlcheckerReloadFailed` | The target file has an error |

For graphs, import the [Grafana dashboard](../README.md#graph-the-metrics-in-grafana).

## Install with Ansible

The role [`contrib/ansible/roles/urlchecker`](../contrib/ansible/roles/urlchecker) does steps 2 to 4. It needs ansible-core 2.15 or later on your machine, and a server with internet access to download urlchecker.

1. Clone the repository and go to the Ansible folder. The role uses files from `contrib/vm`, so keep the clone together:

   ```bash
   git clone https://github.com/extimsu/urlchecker
   cd urlchecker/contrib/ansible
   ```

2. Encrypt each API token:

   ```bash
   ansible-vault encrypt_string --stdin-name project1_token
   ```

3. Add the result and your settings to `playbook.yml`:

   ```yaml
   - hosts: all
     become: true
     vars:
       project1_token: !vault |
         ...
     roles:
       - role: urlchecker
         vars:
           urlchecker_hcloud_tokens: ["{{ project1_token }}"]
           urlchecker_hcloud_args: --private --tcp 22
   ```

4. Run it. The comma after the host name is needed:

   ```bash
   ansible-playbook -i monitoring-server, playbook.yml --ask-vault-pass
   ```

| Variable | Default | Meaning |
|----------|---------|---------|
| `urlchecker_version` | `0.4.0` | Release to install |
| `urlchecker_hcloud_tokens` | `[]` | API tokens, one per project |
| `urlchecker_hcloud_args` | `--tcp 22` | Options of the target script, from step 3 |
| `urlchecker_config` | `{workers: 50}` | Any [config file](../README.md#config-file) keys, such as `urls` for targets outside Hetzner Cloud |

Run the playbook again to change a setting or upgrade. Then continue with step 5.

## Good to know

- **Powered-off VMs raise an alert.** The list has every VM, whatever its state. To leave one out, give it a Hetzner label with the key `no-monitoring` and add `--selector '!no-monitoring'`. Don't use a selector like `monitoring!=off`: Hetzner matches it only to VMs that have the label, so all others would be dropped.
- **An API failure doesn't stop the monitoring.** The script keeps the old list if a project can't be read or no VM is found. The failure is only in the log and in `systemctl --failed`, so watch the unit if you have a tool for that.
- **Skipped VMs are in the log.** A VM is skipped when it has no address of the chosen kind, or when its address is already on the list. Private addresses can repeat between projects.
- **IPv6-only VMs** are checked at the first address of their network, which Hetzner's images use. The monitoring server needs IPv6 for that.
- **Dedicated servers** are not in the Cloud API. List them, and anything else, under `urls` in a [config file](../README.md#use-a-config-file) and add `--config /etc/urlchecker/config.yaml` to `ExecStart` in `urlchecker.service`.
- **One server is one point of view.** If it loses its own network, every VM looks down at once. A second monitoring server in another location tells the two cases apart.
- **Size.** In a test with local addresses, one instance pinged 3000 targets every second without loss, using half a CPU core and 30 MB of memory. Each target needs an open file, so the service raises the limit to 65536.
