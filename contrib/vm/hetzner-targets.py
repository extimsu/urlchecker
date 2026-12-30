#!/usr/bin/env python3
"""Writes a urlchecker target file with every server of your Hetzner Cloud projects.

    HCLOUD_TOKEN=... hetzner-targets.py [--private] [--tcp PORT]... [--selector SELECTOR] FILE

HCLOUD_TOKEN is a read-only API token. For several projects, separate their tokens with spaces.

The file is replaced only when every project was read and at least one server was found. Otherwise
the script exits 1 and the old file stays, so an API failure cannot stop the monitoring.
"""
import argparse
import json
import os
import sys
import tempfile
import urllib.parse
import urllib.request

API = os.environ.get("HCLOUD_ENDPOINT", "https://api.hetzner.cloud/v1")


def servers(token, selector):
    page = 1
    while page:
        query = {"per_page": 50, "page": page, **({"label_selector": selector} if selector else {})}
        req = urllib.request.Request(f"{API}/servers?{urllib.parse.urlencode(query)}", headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            reply = json.load(r)
        yield from reply["servers"]
        page = reply["meta"]["pagination"]["next_page"]


def address(server, private):
    """The address to check, or None."""
    if private:
        # ponytail: the first network only; add a --network option if servers have several.
        nets = server["private_net"]
        return nets[0]["ip"] if nets else None
    net = server["public_net"]
    if net["ipv4"]:
        return net["ipv4"]["ip"]
    # The API gives the /64 network; Hetzner's images use its first address.
    return net["ipv6"]["ip"].split("/")[0] + "1" if net["ipv6"] else None


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("file")
    p.add_argument("--private", action="store_true", help="check the private network address, not the public one")
    p.add_argument("--tcp", action="append", type=int, default=[], metavar="PORT", help="also connect to this port on every server")
    p.add_argument("--selector", default="", help="Hetzner label selector, ex: env=prod or !no-monitoring")
    a = p.parse_args()
    tokens = os.environ.get("HCLOUD_TOKEN", "").split()
    if not tokens:
        sys.exit("HCLOUD_TOKEN is not set")

    lines, seen = [], {}
    for token in tokens:
        for s in servers(token, a.selector):
            name, ip = s["name"], address(s, a.private)
            if not ip:
                print(f"skipped {name}: no {'private' if a.private else 'public'} address", file=sys.stderr)
                continue
            # Projects can reuse private addresses, and urlchecker refuses a file with duplicates.
            if ip in seen:
                print(f"skipped {name}: {ip} is already used by {seen[ip]}", file=sys.stderr)
                continue
            seen[ip] = name
            labels = f'{{vm="{name}", location="{s["location"]["name"]}"}}'
            host = f"[{ip}]" if ":" in ip else ip
            lines += [f"icmp://{ip} {labels}"] + [f"tcp://{host}:{port} {labels}" for port in a.tcp]
    if not lines:
        sys.exit("no servers found, keeping the old file")

    # Write next to the target and rename, so that urlchecker never reads half a file.
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(a.file)))
    try:
        with os.fdopen(fd, "w") as f:
            f.write("# Written by hetzner-targets.py. Changes here are overwritten.\n" + "\n".join(sorted(lines)) + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, a.file)
    except BaseException:
        os.unlink(tmp)
        raise
    print(f"{len(seen)} servers, {len(lines)} targets")


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, ValueError) as e:
        sys.exit(f"{type(e).__name__}: {e}; keeping the old file")
