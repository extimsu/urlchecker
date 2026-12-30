# Changelog

All notable changes to urlchecker. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[semantic versioning](https://semver.org/). The Helm chart has its own version;
its changes are in `charts/urlchecker/Chart.yaml` (`artifacthub.io/changes`).

## [Unreleased]

### Added

- A setup for monitoring virtual machines in `contrib/vm`: systemd units, a
  script that lists the servers of Hetzner Cloud projects, and Prometheus alert
  rules. The guide is `docs/monitor-vms.md`.
- An Ansible role for the same setup, in `contrib/ansible`.

### Changed

- `workers` in the config file may be up to 1000, like `--workers`. The limit was 100.

### Fixed

- In metrics mode, `urlchecker_response_time_seconds` is the time of the last
  attempt. It included retries and the waits between them, the same as
  `urlchecker_check_duration_seconds`.

## [0.4.0] - 2026-12-30

Rewritten from Go to [Blood](https://github.com/anomalyco/blood). Flags, config
keys, target syntax, exit codes and the `urlchecker_*` metrics stay the same.
Blood is pre-alpha; read "Blood, and what it means for production" in the README
before you upgrade. The Go version lives on in the
[`go` branch](https://github.com/extimsu/urlchecker/tree/go).

### Changed

- **Breaking:** `urlchecker_build_info` has the label `bloodversion` instead of
  `goversion`.
- **Breaking:** binaries need glibc 2.34 or later on Linux, so they no longer run
  on Alpine. The image is built on `distroless/base-debian13:nonroot`.
- On Linux, names are resolved from `/etc/hosts` and `/etc/resolv.conf` directly,
  so a silent name server can't hold a check past its timeout. NSS modules such as
  mDNS are not consulted.
- An HTTP target with a port above 65535 is refused at startup.
- A negative duration in a flag is refused at startup, as in the config file.
- Log timestamps are in UTC.
- `--workers` is capped at 1000.
- Config files with YAML merge keys (`<<`) or more than one document are refused.
- Ports must be numbers: `host:ssh` no longer works.
- A PTR check asks the name server only, not `/etc/hosts`.
- A redirect to a URL with a user name or password fails the check.
- `SSL_CERT_FILE` and `SSL_CERT_DIR` work on macOS too.
- The release has one SBOM instead of one per archive.
- Error messages are worded differently.

### Removed

- **Breaking:** builds for Windows, Intel Macs and 32-bit ARM. Blood or the pinned
  AWS-LC archives don't cover them.
- **Breaking:** the `go_*` and `process_*` metrics.

## [0.3.0] - 2026-11-24

### Added

- HTTP and HTTPS checks. The options are `method`, `status`, `body`,
  `follow`, `insecure` and `host`. The new metrics are:
  - `urlchecker_http_status_code`, `urlchecker_http_version` and `urlchecker_http_redirects`;
  - `urlchecker_http_phase_duration_seconds` (DNS, connect, TLS, processing, transfer);
  - `urlchecker_tls_cert_expiry_timestamp_seconds`, which is reported even for an expired or untrusted certificate.
- DNS checks: `dns://[resolver[:port]]/name`, with `type` and `expect`, and
  `urlchecker_dns_answers`.
- Target options (`timeout`, `ip`, and `size` and `df` for ICMP) and a
  `{label="value"}` block per target, exported on `urlchecker_target_info`.
- IPv6 for every protocol, ICMP included. `ip=4` or `ip=6` picks the family.
- MTU checks: `size=` and `df=true` (don't-fragment, Linux).
- Hot reload in exporter mode, on SIGHUP or a file change every
  `--reload-interval`. The new metrics are `urlchecker_config_last_reload_successful`
  and `urlchecker_config_last_reload_success_timestamp_seconds`.
- ICMP host names are resolved again every `--resolve-interval`.
- Kubernetes node discovery: `--discover-nodes icmp,tcp:<port>`,
  `--discover-exclude-self` and `--discovery-interval`. Targets carry `target_node`.
- `/healthz`, `/readyz` and an index page next to `/metrics`, and
  `urlchecker_build_info`.
- Group metrics in exporter mode.
- `--log-level` and `--log-format` (text or json) with structured logs. The
  exporter logs only state changes.
- Signed multi-arch images on `ghcr.io/extimsu/urlchecker`, and binaries for
  Linux, macOS and Windows with checksums, SBOMs and cosign signatures, built
  by CI on every `v*` tag.
- Helm chart 0.3.0:
  - `discovery.nodes` with its RBAC;
  - a PrometheusRule (`prometheusRule.enabled`);
  - `/healthz` and `/readyz` probes;
  - HTTP, DNS and exporter panels on the dashboard;
  - install tests that run against an image built from the same commit.

### Changed

- **Breaking:** one-shot mode exits 1 when a target fails, and 2 on a usage
  or config error. It used to exit 0.
- **Breaking:** the image moved to `ghcr.io/extimsu/urlchecker`. It is built
  on `distroless/static-debian12:nonroot`, and the binary is now
  `/usr/local/bin/urlchecker`.
- **Breaking:** the chart no longer restarts pods when the targets change,
  because urlchecker reloads them.
- One-shot results print in the order of the targets.
- A target listed twice is an error.
- Go 1.26 or later is needed to build.

### Removed

- **Breaking:** the circuit breaker. It never ran in any mode. The
  `urlchecker_circuit_breaker_*` metrics are gone. `--circuit-threshold`,
  `--circuit-timeout`, the `circuit_breaker_*` keys and the per-group override
  keys still parse, log a deprecation warning and are ignored.

### Fixed

- One-shot and metrics modes could report a result for the wrong target: every
  check wrote to one shared struct.
- Flag defaults overrode the config file (for example `port:`). Only flags
  given on the command line override it now.
- A config file without `metrics_port` or `workers` failed validation.
- `--metrics` mode never started its metrics server.
- The exporter could queue a second check of a target whose last check was
  still running.

## [0.2.0] - 2026-11-23

### Added

- `icmp://` targets with smokeping_prober-style metrics
  (`urlchecker_icmp_requests_total`, `urlchecker_icmp_response_duration_seconds`).
- `--ping-interval`.
- The official Helm chart, published to `oci://ghcr.io/extimsu/charts/urlchecker`.

[Unreleased]: https://github.com/extimsu/urlchecker/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/extimsu/urlchecker/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/extimsu/urlchecker/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/extimsu/urlchecker/releases/tag/v0.2.0
