#!/usr/bin/env python3
"""Refresh controller SSH egress from configured fleet names and Tailscale peers.

Run as root every 15 seconds for newly booted workers and image builders.
Only fleet-tagged peers matching a pool pattern or exact permanent name are permitted.
"""

import ipaddress
import json
import pathlib
import re
import subprocess

import tomllib


def targets(status, pools, permanent=()):
    patterns = [re.compile(r"(?:bake-)?" + re.escape(pool) + r"-[0-9]+\Z") for pool in pools]
    permanent = frozenset(permanent)
    networks = {4: ipaddress.ip_network("100.64.0.0/10"), 6: ipaddress.ip_network("fd7a:115c:a1e0::/48")}
    addresses = {4: set(), 6: set()}
    peers = status.get("Peer") or {}
    if not isinstance(peers, dict):
        return addresses
    for peer in peers.values():
        if not isinstance(peer, dict) or not isinstance(peer.get("HostName"), str):
            continue
        name, tags = peer["HostName"], peer.get("Tags")
        trusted = isinstance(tags, list) and "tag:cassini-fleet" in tags
        if trusted and (name in permanent or any(pattern.fullmatch(name) for pattern in patterns)):
            values = peer.get("TailscaleIPs") or []
            if not isinstance(values, list):
                continue
            for value in values:
                if not isinstance(value, str) or "%" in value:
                    continue
                try:
                    address = ipaddress.ip_address(value)
                except (ValueError, TypeError):
                    continue
                if address in networks[address.version]:
                    addresses[address.version].add(str(address))
    return addresses


def main():
    config = pathlib.Path("/home/cassini/.config/cassini/fleet.toml")
    data = tomllib.loads(config.read_text())
    status = json.loads(
        subprocess.run(["tailscale", "status", "--json"], check=True, capture_output=True, text=True).stdout
    )
    addresses = targets(
        status,
        [pool["name"] for pool in data.get("pool", [])],
        [machine["name"] for machine in data.get("machine", [])],
    )
    commands = []
    for version in (4, 6):
        name = f"workers{version}"
        commands.append(f"flush set inet cassini_controller {name}")
        if addresses[version]:
            commands.append(f"add element inet cassini_controller {name} {{ {', '.join(sorted(addresses[version]))} }}")
    subprocess.run(["nft", "-f", "-"], input="\n".join(commands) + "\n", text=True, check=True)
    print(f"allowed fleet SSH targets: {len(addresses[4])} IPv4, {len(addresses[6])} IPv6")


if __name__ == "__main__":
    main()
