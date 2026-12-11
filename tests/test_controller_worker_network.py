"""The guest firewall admits fleet workers/builders, never private peers."""

import json
import runpy
import subprocess
from pathlib import Path

import pytest


def test_worker_egress_includes_builders_and_rejects_private_or_untrusted_peers():
    targets = runpy.run_path(str(Path(__file__).parents[1] / "scripts/controller-vm/worker-network.py"))["targets"]
    peers = {
        "worker": {
            "HostName": "spot-123",
            "UserID": 0,
            "Tags": ["tag:cassini-fleet"],
            "TailscaleIPs": ["100.64.1.1"],
        },
        "builder": {
            "HostName": "bake-burst-456",
            "UserID": 0,
            "Tags": ["tag:cassini-fleet"],
            "TailscaleIPs": ["100.64.1.2"],
        },
        "tagged": {
            "HostName": "ondemand-789",
            "UserID": 0,
            "Tags": ["tag:cassini-fleet"],
            "TailscaleIPs": ["fd7a:115c:a1e0::1234"],
        },
        "private": {"HostName": "beads-dolt", "UserID": 1, "TailscaleIPs": ["100.64.1.3"]},
        "spoofed": {"HostName": "spot-999", "UserID": 2, "TailscaleIPs": ["100.64.1.4"]},
        "other-pool": {
            "HostName": "unknown-123",
            "Tags": ["tag:cassini-fleet"],
            "TailscaleIPs": ["100.64.1.5"],
        },
        "prefix": {
            "HostName": "spot-123-admin",
            "Tags": ["tag:cassini-fleet"],
            "TailscaleIPs": ["100.64.1.6"],
        },
    }
    assert targets({"Self": {"UserID": 1}, "Peer": peers}, ["spot", "ondemand", "burst"]) == {
        4: {"100.64.1.1", "100.64.1.2"},
        6: {"fd7a:115c:a1e0::1234"},
    }
    assert targets(
        {"Self": {}, "Peer": {"bad": {"HostName": "spot-123", "Tags": None, "TailscaleIPs": ["100.64.1.9"]}}}, ["spot"]
    ) == {4: set(), 6: set()}


@pytest.mark.parametrize("owner", [0, 1217760969453157])
@pytest.mark.parametrize("tags", [None, [], ["tag:unrelated-service"]])
def test_same_user_id_and_matching_hostname_do_not_authorize_worker_egress(owner, tags):
    targets = runpy.run_path(str(Path(__file__).parents[1] / "scripts/controller-vm/worker-network.py"))["targets"]
    status = {
        "Self": {"UserID": owner},
        "Peer": {"other": {"UserID": owner, "HostName": "spot-123", "Tags": tags, "TailscaleIPs": ["100.64.10.12"]}},
    }
    assert targets(status, ["spot"]) == {4: set(), 6: set()}


def test_configured_permanent_requires_exact_hostname_and_fleet_role():
    targets = runpy.run_path(str(Path(__file__).parents[1] / "scripts/controller-vm/worker-network.py"))["targets"]
    peers = {
        "permanent": {
            "HostName": "permanent",
            "Tags": ["tag:cassini-fleet"],
            "TailscaleIPs": ["100.64.1.1", "fd7a:115c:a1e0::1"],
        },
        "prefix": {"HostName": "permanent-admin", "Tags": ["tag:cassini-fleet"], "TailscaleIPs": ["100.64.1.2"]},
        "unconfigured": {"HostName": "another-worker", "Tags": ["tag:cassini-fleet"], "TailscaleIPs": ["100.64.1.3"]},
        "private": {"HostName": "private-host", "UserID": 1, "TailscaleIPs": ["100.64.10.12"]},
        "untagged": {"HostName": "permanent", "UserID": 1, "TailscaleIPs": ["100.64.1.4"]},
        "other-role": {"HostName": "permanent", "Tags": ["tag:cassini-controller"], "TailscaleIPs": ["100.64.1.5"]},
        "malformed-role": {"HostName": "permanent", "Tags": "tag:cassini-fleet", "TailscaleIPs": ["100.64.1.6"]},
    }
    assert targets({"Self": {"UserID": 1}, "Peer": peers}, [], ["permanent"]) == {
        4: {"100.64.1.1"},
        6: {"fd7a:115c:a1e0::1"},
    }


@pytest.mark.parametrize(
    "address",
    [
        "192.168.50.102",
        "127.0.0.1",
        "198.51.100.10",
        "169.254.1.1",
        "2001:4860::1",
        "fc00::1",
        "not-an-ip",
        "fd7a:115c:a1e0::1%eth0",
        1681916161,
        None,
    ],
)
def test_private_or_malformed_addresses_never_enter_worker_sets(address):
    targets = runpy.run_path(str(Path(__file__).parents[1] / "scripts/controller-vm/worker-network.py"))["targets"]
    status = {"Peer": {"worker": {"HostName": "spot-123", "Tags": ["tag:cassini-fleet"], "TailscaleIPs": [address]}}}
    assert targets(status, ["spot"]) == {4: set(), 6: set()}


def test_missing_or_malformed_peer_identity_is_not_admitted():
    targets = runpy.run_path(str(Path(__file__).parents[1] / "scripts/controller-vm/worker-network.py"))["targets"]
    assert targets({"Peer": None}, [], ["permanent"]) == {4: set(), 6: set()}
    assert targets(
        {"Peer": {"absent": None, "name": {"HostName": None, "Tags": ["tag:cassini-fleet"]}}}, [], ["permanent"]
    ) == {4: set(), 6: set()}


def test_main_admits_configured_permanent_host_with_no_pools(monkeypatch):
    module = runpy.run_path(str(Path(__file__).parents[1] / "scripts/controller-vm/worker-network.py"))
    monkeypatch.setattr(Path, "read_text", lambda _path: '[[machine]]\nname = "permanent"\nmax_runs = 1\n')
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        status = {
            "Peer": {
                "worker": {
                    "HostName": "permanent",
                    "Tags": ["tag:cassini-fleet"],
                    "TailscaleIPs": ["100.64.1.1", "fd7a:115c:a1e0::1"],
                }
            }
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(status) if argv[0] == "tailscale" else "", "")

    monkeypatch.setattr(module["subprocess"], "run", run)
    module["main"]()
    assert calls[0][0] == ["tailscale", "status", "--json"]
    assert calls[1][0] == ["nft", "-f", "-"]
    assert calls[1][1]["input"] == (
        "flush set inet cassini_controller workers4\n"
        "add element inet cassini_controller workers4 { 100.64.1.1 }\n"
        "flush set inet cassini_controller workers6\n"
        "add element inet cassini_controller workers6 { fd7a:115c:a1e0::1 }\n"
    )
