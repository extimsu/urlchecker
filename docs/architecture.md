# Architecture

This page explains how urlchecker works inside, and why. It is for contributors, and for operators who want to know what happens behind a metric. To use urlchecker, start with the [README](../README.md).

- [Overview](#overview)
- [Source map](#source-map)
- [Startup and the three modes](#startup-and-the-three-modes)
- [The exporter](#the-exporter)
- [Life of a check](#life-of-a-check)
- [The ICMP loop](#the-icmp-loop)
- [Reload and node discovery](#reload-and-node-discovery)
- [Kubernetes deployment](#kubernetes-deployment)
- [Design rules](#design-rules)
- [Known limits](#known-limits)

## Overview

urlchecker is one binary with no database and no other services. It reads a list of targets, checks them, and reports the results as text, JSON or Prometheus metrics.

```mermaid
flowchart LR
    subgraph in [Where targets come from]
        flags["Flags<br/>--url"]
        config["Config file<br/>urls, groups"]
        file["Target file<br/>one per line"]
        k8s["Kubernetes API<br/>node list"]
    end

    uc(["urlchecker"])

    subgraph out [Where results go]
        term["stdout<br/>text or JSON"]
        code["Exit code<br/>0, 1 or 2"]
        prom["/metrics<br/>for Prometheus"]
        log["stderr<br/>log"]
    end

    flags --> uc
    config --> uc
    file --> uc
    k8s -->|exporter only| uc
    uc <-->|"TCP, UDP, ICMP, HTTP(S), DNS"| targets[("Targets")]
    uc --> term
    uc --> code
    uc --> prom
    uc --> log
```

All state is in memory. After a restart, counters start again from zero, which Prometheus `rate()` handles.

## Source map

The program is in [`src/`](../src), with one small C file in [`native/`](../native). This diagram shows the main dependencies. An arrow means "uses".

```mermaid
flowchart TD
    main["main<br/>startup, modes"]

    subgraph settings [Settings]
        flags
        config
        target["target, line<br/>target syntax"]
    end

    subgraph running [Running the checks]
        cli["cli<br/>one-shot, metrics mode"]
        exporter["exporter<br/>schedule, shared state"]
        reload
        discovery
        web["web<br/>HTTP endpoints"]
    end

    subgraph checks [Checks]
        probe["probe<br/>one check"]
        icmp
        dns
        net["net<br/>sockets, deadlines"]
        native["native<br/>TLS, ICMP socket"]
        c["native.c<br/>AWS-LC"]
    end

    store[("store<br/>metrics")]

    main --> settings
    main --> cli & exporter & reload & discovery & web
    reload --> exporter
    discovery --> exporter
    web --> exporter
    discovery --> probe
    cli --> probe & store
    exporter --> probe & icmp & store
    probe --> dns & icmp & net & native
    icmp --> net & native
    dns <--> net
    native --> c
```

| File | Job |
|------|-----|
| [`main.blood`](../src/main.blood) | Entry point: loads the settings, picks the mode, handles shutdown and exit codes |
| [`flags.blood`](../src/flags.blood) | Command line: the flag table, parsing, and applying flags over the config file |
| [`config.blood`](../src/config.blood) | Config file: YAML or JSON, defaults and validation |
| [`target.blood`](../src/target.blood), [`line.blood`](../src/line.blood) | Target syntax: protocols, options, labels, groups and duplicates |
| [`cli.blood`](../src/cli.blood) | One-shot and metrics modes: retries, text and JSON output |
| [`exporter.blood`](../src/exporter.blood) | Exporter mode: shared state, worker pool, schedule and ping loop |
| [`reload.blood`](../src/reload.blood) | Signals, and reloading targets when a file changes |
| [`discovery.blood`](../src/discovery.blood) | Finds Kubernetes nodes through the API |
| [`web.blood`](../src/web.blood) | Serves `/metrics`, `/healthz`, `/readyz` and `/` |
| [`probe.blood`](../src/probe.blood) | Runs one check of any protocol; holds the HTTP client |
| [`dns.blood`](../src/dns.blood) | DNS client: UDP with TCP fallback |
| [`icmp.blood`](../src/icmp.blood) | Builds echo requests and matches replies |
| [`net.blood`](../src/net.blood) | Name resolution, connecting, sending and receiving, all with a deadline |
| [`native.blood`](../src/native.blood), [`native.c`](../native/native.c) | The only bridge to C: TLS through AWS-LC, and opening an ICMP socket |
| [`store.blood`](../src/store.blood) | Metric families and the Prometheus and OpenMetrics output |
| [`log.blood`](../src/log.blood), [`duration.blood`](../src/duration.blood), [`error.blood`](../src/error.blood), [`version.blood`](../src/version.blood) | Helpers: log lines, durations such as `1m30s`, the error type, build information |

Unit tests sit next to the code in `*_tests.blood`. [`tests/e2e.py`](../tests/e2e.py) tests the built binary against local servers.

## Startup and the three modes

Settings are layered: built-in defaults, then the config file, then the flags given on the command line. All targets are parsed before anything runs, so a typo stops the program instead of showing up later as a failing check.

```mermaid
flowchart TD
    start([Start]) --> args{"Flags valid?"}
    args -->|no| e2(["Exit 2"])
    args -->|"--help, --version"| e0(["Print, exit 0"])
    args -->|yes| load["Defaults, then config file, then flags<br/>Parse all targets"]
    load --> ok{"Valid, and something<br/>to check?"}
    ok -->|no| e2
    ok -->|yes| roots["Load trusted root certificates"]
    roots --> mode{"Mode?"}
    mode -->|none| once["One-shot:<br/>check each target once, with retries"]
    once --> print["Print the results"]
    print --> up{"All passed?"}
    up -->|yes| z(["Exit 0"])
    up -->|no| one(["Exit 1"])
    mode -->|"--metrics or --exporter"| port["Open the metrics port"]
    port -->|fails| e2
    port --> run["Check and serve<br/>until SIGINT or SIGTERM"]
    run --> z
```

| | One-shot | Metrics | Exporter |
|---|---|---|---|
| Checks | Once | Every `--check-interval` | Every `--check-interval`; ICMP every `--ping-interval` |
| At the same time | Up to 32 | Up to 32 | `--workers`, plus one loop for all pings |
| Retries | Yes | Yes | No |
| Prints results | Yes | Yes, every round | No, logs changes only |
| Serves metrics | No | Yes | Yes |
| Reload and discovery | No | No | Yes |

With both `--metrics` and `--exporter`, the exporter wins.

In metrics mode the next round starts only after the slowest target of the last one has finished. The exporter has no rounds, so a slow target doesn't delay the others while a worker is free.

## The exporter

The exporter is a set of tasks around one shared state. The state holds the target list, whether each target is up, and every metric.

```mermaid
flowchart LR
    subgraph writers [Change the target list]
        reload["Main task<br/>signals, file changes"]
        disc["Discovery<br/>polls Kubernetes"]
    end

    state[("Shared state<br/>targets, up or down, metrics<br/>one lock")]

    sched["Scheduler"]
    jobs[["Check queue"]]
    workers["Workers<br/>--workers"]
    ping["Ping loop<br/>one task"]
    names[["Name queue"]]
    res["Resolvers<br/>4 tasks"]
    web["Web server"]
    prom["Prometheus"]

    reload --> state
    disc --> state
    state -->|idle targets| sched
    sched --> jobs --> workers
    workers -->|results| state
    state <-->|"ICMP targets, results"| ping
    ping --> names --> res
    res -->|addresses| state
    state --> web
    prom -->|GET /metrics| web
```

**Scheduler.** Every `--check-interval` it queues each TCP, UDP, HTTP and DNS target. It skips a target whose last check is still queued or running, so a slow target can't pile up checks. New targets are queued within about 100 ms, without waiting for the next interval.

**Workers.** Each worker takes a target from the queue, checks it without holding the lock, and then records the result. If the target was removed during the check, the result is dropped, so its series don't come back.

**Too few workers.** When every worker is busy, checks wait in the queue and run less often than `--check-interval`. In the worst case, all targets time out: a round then takes about `targets × timeout ÷ workers`. With 100 targets, a 5 s timeout and 5 workers that is 100 seconds. If `rate(urlchecker_total_checks[5m])` is lower than expected, raise `--workers`.

**State changes.** The log has a line when a target goes down and when it comes back, not one per check. A target's group is updated at the same moment. A target that hasn't been checked yet counts as unhealthy in its group.

**Shutdown.** SIGINT or SIGTERM stops the web server, which gets up to 5 seconds to finish open requests. Then all tasks are cancelled. Checks cut short by the shutdown are not recorded, because the failure is not the target's.

## Life of a check

Each check has one deadline: its start plus the target's `timeout`, or `--timeout`. Name resolution, connecting, TLS and reading all share it.

| Protocol | Steps | Passes when |
|----------|-------|-------------|
| TCP | Resolve, connect, close | The connection opens |
| UDP | Resolve, open a socket, send nothing | The name resolves and a route exists |
| ICMP | Resolve, send one echo request | The matching reply arrives |
| HTTP(S) | Resolve, connect, TLS, request, read up to 1 MiB of the body, follow redirects | The status and body match |
| DNS | Ask for one record type | There is an answer, and one matches `expect` if set |

An HTTPS check has the most steps. Each step up to the end of the body is timed as a `phase` of `urlchecker_http_phase_duration_seconds`:

```mermaid
sequenceDiagram
    participant U as urlchecker
    participant D as Name server
    participant S as HTTPS server

    U->>D: Look up the host
    D-->>U: Addresses
    Note over U,D: phase: dns
    U->>S: TCP connect
    S-->>U: Connected
    Note over U,S: phase: connect
    U->>S: TLS handshake, offering HTTP/2 and HTTP/1.1
    S-->>U: Certificate chain
    Note over U,S: phase: tls
    U->>U: Record the certificate expiry
    U->>U: Verify the chain and the host name
    U->>S: Request
    S-->>U: First byte
    Note over U,S: phase: processing
    S-->>U: Rest of the response
    Note over U,S: phase: transfer
    alt Redirect
        U->>U: Start again with the new URL
    else Final response
        U->>U: Compare the status and body
    end
```

- **Expiry comes before verification.** That is why an expired or untrusted certificate still reports its expiry date. Verification comes before the request, so nothing is sent to a server that isn't trusted.
- **Every check uses a new connection.** Otherwise the DNS, connect and TLS times would be missing from most checks.
- **Redirects add up.** The phases are summed over all requests of the check. A check makes at most 10 requests.

### Choosing an address

A name can have several addresses. TCP and HTTP checks try them in order and start the next one after 300 ms without an answer, or at once after an error. The first to connect wins. On Linux, names from DNS give IPv6 addresses first, then IPv4. ICMP uses a single address and prefers IPv4. The target option `ip=4` or `ip=6` limits either to one family.

On Linux, urlchecker reads `/etc/hosts` and asks the servers in `/etc/resolv.conf` itself, because the system resolver can't be interrupted at the deadline. macOS uses the system resolver after `/etc/hosts`.

## The ICMP loop

One task pings all ICMP targets. Each target has its own socket, and the task waits on all of them together, so a silent target doesn't hold up the others. This is the cycle of one target:

```mermaid
stateDiagram-v2
    [*] --> Resolving
    Resolving --> Idle: address found, socket open
    Resolving --> Down: no address or no socket
    Down --> Resolving: next ping interval
    Idle --> Waiting: send, requests_total + 1
    Waiting --> Idle: reply, record round trip, target up
    Waiting --> Reopen: no reply in time, target down
    Reopen --> Idle: socket reopened
```

- **Loss is a difference between two counters.** `urlchecker_icmp_requests_total` counts requests, and the `_count` of `urlchecker_icmp_response_duration_seconds` counts replies. The reply series is created at zero with the socket, so a host that never answers shows 100% loss instead of no data.
- **One request at a time.** The wait for a reply is the timeout or `--ping-interval`, whichever is shorter. A later reply counts as lost.
- **Requests are spread out.** New targets start at different points of the interval, and the loop sends at most one request before it looks for replies. A burst of sends would distort the round-trip times.
- **The socket is reopened after a loss.** A connected socket keeps the source address it started with, so it would stay silent for good if the host's own address changed.
- **Names are resolved again** every `--resolve-interval`, by separate tasks and without stopping the pings. A new address replaces the old one and its series. If the lookup fails, the last address stays in use.

## Reload and node discovery

The exporter keeps two target lists: one from the flags and files, and one from node discovery. Either can change at any time. If the same target is in both, the one from the files wins.

```mermaid
sequenceDiagram
    participant F as Config and target files
    participant R as Reload
    participant K as Kubernetes API
    participant D as Discovery
    participant S as Shared state

    loop Every --reload-interval, or on SIGHUP
        R->>F: Hash the content
        opt Content changed, or SIGHUP
            R->>F: Load and check everything
            alt Valid
                R->>S: Replace the listed targets
            else Error
                R->>S: reload_successful = 0, keep the targets
            end
        end
    end

    loop Every --discovery-interval
        D->>K: List nodes, 500 per page
        alt Success
            D->>S: Replace the discovered targets, if changed
        else Error
            D->>S: discovery_errors_total + 1, keep the targets
        end
    end

    Note over S: Compare with the running targets:<br/>keep unchanged, drop removed, start new
```

**Only targets are reloaded.** Intervals, workers, the timeout, thresholds, logging and discovery settings keep the values from the start of the process. The files to watch are fixed at the start too: if a reload brings a new `file:` path, its targets are loaded, but later changes to that file go unnoticed until the config changes or a SIGHUP arrives.

**A changed target is a new target.** If its options, labels or group change, the old one is removed with its series and the new one starts from zero.

**A failure keeps the last good list.** This holds for a broken file and for an API server that doesn't answer, so neither can silently stop the monitoring. Both have a metric to alert on.

## Kubernetes deployment

The [Helm chart](../charts/urlchecker/README.md) has two main setups. A Deployment checks endpoints from inside the cluster:

```mermaid
flowchart LR
    cm["ConfigMap<br/>targets"] -->|mounted file| pod
    subgraph dep [Deployment, pod network]
        pod["urlchecker<br/>non-root"]
    end
    pod -->|checks| svc["Services and<br/>external endpoints"]
    sm["ServiceMonitor"] -.->|configures| prom["Prometheus"]
    prom -->|scrapes /metrics| pod
    rule["PrometheusRule"] -.->|alert rules| prom
```

A DaemonSet with node discovery measures packet loss between every pair of nodes. Each pod uses its node's network, so the result covers the node network, not the CNI overlay:

```mermaid
flowchart LR
    p1["Node 1<br/>urlchecker"]
    p2["Node 2<br/>urlchecker"]
    p3["Node 3<br/>urlchecker"]
    api["Kubernetes API"]
    p1 <-->|ping| p2
    p2 <-->|ping| p3
    p1 <-->|ping| p3
    p1 & p2 & p3 -.->|list nodes| api
```

Every node pings every other node, so `n` nodes make `n × (n − 1)` ICMP targets across the cluster, and `n − 1` in each pod.

## Design rules

- **Every wait in a check has a deadline.** Waits on sockets go through `net.blood`, in slices of at most 100 ms, so checks also notice a shutdown quickly.
- **The exporter never retries.** A retry would hide the loss it is there to measure. See [Why the exporter doesn't retry](../README.md#why-the-exporter-doesnt-retry).
- **Removed targets leave nothing behind.** Their series are deleted, so an alert can't fire on a target that no longer exists.
- **C stays small.** `native.c` does TLS on memory buffers and opens ICMP sockets. It does no network I/O for TLS: Blood moves the bytes. Only `native.blood` calls it.
- **Handles can't leak by accident.** Sockets and TLS connections have linear owners, so the compiler rejects code that forgets to close one or closes it twice.
- **Input is bounded.** HTTP bodies, headers, config files and API pages have size limits, and regular expressions run in linear time.

## Known limits

The [README](../README.md#limits) lists the limits that users meet. These are internal, and each is marked with a `ponytail:` comment in the source:

- **One lock for all state.** It is held while `/metrics` is rendered, so a scrape with many thousands of targets could delay recording results.
- **A thread per worker.** This is why `--workers` has a ceiling. Asynchronous probes would remove it.
- **Fixed one-shot parallelism.** 32 checks run at once, with no flag to change it.
- **Root certificates are never freed.** When the cluster CA changes, discovery leaves the old set in memory, a few KB each time.
