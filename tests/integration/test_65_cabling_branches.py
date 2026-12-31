"""Hosts added on two branches at once are cabled to different leaf ports.

``cable_virtualization_host`` used to pick the first leaf port with no cable in its own branch. A cable
made on another branch that is not merged yet is invisible there, so two branches that each added a
host cabled both to the same port, and the second branch could not be merged: Infrahub refused it
with a conflict on the port's ``connector``.

The generator now takes the port from a ``DcimPortAllocation`` whose ``port_index`` comes from a number
pool scoped to the leaf, and the pool counts the numbers held on every live branch. This module loads
one host on each of two branches back to back, so both generators run while neither branch is merged,
then checks that the hosts received different ports and that both branches merge.

It depends on the Arista fabric having merged to ``main``, because its leafs are what the hosts are
cabled to.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from infrahub_sdk import InfrahubClient
from pytest_dependency import depends

from . import constants as c
from . import helpers as h

pytestmark = pytest.mark.core

log = logging.getLogger(__name__)

HOST_NICS = ("eth0", "eth1")
"""The NICs the generator cables to the fabric."""

LEAF_PORTS_QUERY = """
query HostLeafPorts($host: String!) {
  InterfacePhysical(device__name__value: $host) {
    edges {
      node {
        id
        name {
          value
        }
        connector {
          node {
            ... on DcimCable {
              connected_endpoints {
                edges {
                  node {
                    id
                    display_label
                    ... on InterfacePhysical {
                      device {
                        node {
                          display_label
                        }
                      }
                    }
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""


async def _leaf_ports(client: InfrahubClient, host: str, branch: str) -> dict[str, str]:
    """Read the leaf port each fabric NIC of a host is cabled to.

    Args:
        client: Client pointed at the default branch.
        host: Host name.
        branch: Branch to read on.

    Returns:
        ``{nic name: "leaf:port"}`` for every fabric NIC that has a cable.
    """
    result = await client.execute_graphql(query=LEAF_PORTS_QUERY, variables={"host": host}, branch_name=branch)
    ports: dict[str, str] = {}
    for edge in result["InterfacePhysical"]["edges"]:
        nic = edge["node"]
        name = nic["name"]["value"]
        cable = (nic.get("connector") or {}).get("node")
        if name not in HOST_NICS or not cable:
            continue
        for endpoint_edge in cable["connected_endpoints"]["edges"]:
            endpoint = endpoint_edge["node"]
            # The far end is whichever endpoint is not this NIC. Compared by id: a device's display
            # label carries more than its name (a host's adds its hypervisor type).
            if endpoint["id"] == nic["id"]:
                continue
            device = ((endpoint.get("device") or {}).get("node") or {}).get("display_label")
            ports[name] = f"{device}:{endpoint['display_label']}"
    return ports


@pytest.mark.dependency(name="cabling_branches_loaded")
async def test_01_load_one_host_per_branch(
    request: pytest.FixtureRequest,
    async_client_main: InfrahubClient,
    infrahub_address: str,
) -> None:
    """Create both branches from the same ``main``, then load a host on each."""
    depends(request, ["dc_merged"], scope="session")

    for branch in c.CABLING_BRANCHES:
        await h.ensure_branch(async_client_main, branch)
    for branch, path in zip(c.CABLING_BRANCHES, c.CABLING_HOST_OBJECTS, strict=True):
        h.load_objects(path, address=infrahub_address, branch=branch)


@pytest.mark.dependency(name="cabling_branches_cabled", depends=["cabling_branches_loaded"])
async def test_02_hosts_get_different_leaf_ports(
    async_client_main: InfrahubClient,
    module_state: dict[str, Any],
) -> None:
    """Each branch's generator cables its host, and no leaf port is used by both."""
    client = async_client_main

    async def check() -> tuple[bool, Any]:
        ports = {
            host: await _leaf_ports(client, host=host, branch=branch)
            for host, branch in zip(c.CABLING_HOSTS, c.CABLING_BRANCHES, strict=True)
        }
        return all(len(nic_ports) == len(HOST_NICS) for nic_ports in ports.values()), ports

    ports = await h.wait_for(
        check,
        "cable_virtualization_host to cable a host on each branch",
        timeout=c.GENERATOR_TIMEOUT,
        interval=c.SLOW_POLL_INTERVAL,
    )
    log.info("Leaf ports per host: %s", ports)

    first, second = (set(ports[host].values()) for host in c.CABLING_HOSTS)
    for host in c.CABLING_HOSTS:
        assert all(port.startswith(f"{c.DC_ARISTA_NAME}-leaf") for port in ports[host].values()), (
            f"{host} is not cabled to {c.DC_ARISTA_NAME} leafs: {ports[host]}"
        )
    assert not first & second, f"Both branches cabled a host to {sorted(first & second)}. Ports per host: {ports}"
    module_state["ports"] = ports


@pytest.mark.dependency(name="cabling_branches_merged", depends=["cabling_branches_cabled"])
async def test_03_both_branches_merge(
    async_client_main: InfrahubClient,
    module_state: dict[str, Any],
) -> None:
    """Both branches merge into ``main``, and each host keeps the ports it was given."""
    client = async_client_main

    for branch in c.CABLING_BRANCHES:
        await h.wait_for_quiescence(client, branch=branch, kinds=["DcimCable", "DcimPortAllocation", "IpamIPAddress"])
        assert await client.branch.merge(branch_name=branch), f"Merging {branch} into main failed."
        await h.wait_for_post_merge_flow(client, source_branch=branch)

    for host in c.CABLING_HOSTS:
        on_main = await _leaf_ports(client, host=host, branch="main")
        assert on_main == module_state["ports"][host], (
            f"{host} on main is cabled to {on_main}, expected {module_state['ports'][host]} from its branch."
        )
