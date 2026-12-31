"""Virtualization Host Cabling Generator.

Triggered whenever a VirtualizationPhysicalHost is created
(see the `virtualization_hosts` group in .infrahub.yml). Two things
happen per host, both scoped to the host's own metro so that loading a
second DC design in another city can never pull a host's rack or cables
across sites:

1. Placement: if a LocationRack exists in the host's metro (from
   whichever DC design has been generated there, if any), the host is
   moved out of its building-level default location into a rack and
   given a rack unit. A no-op if no racks exist yet. Which rack and
   which unit are derived from the host's own name rather than from how
   full the racks currently are - see _assign_rack for why. The position
   matters beyond tidiness: the rack_elevation transform skips any
   device without one, so a host placed in a rack but given no rack unit
   never appears in the rack drawing.
2. Cabling: dual-homes the host to two leaf switches in the same metro,
   picking whichever leafs currently have the most free "customer"-role
   interfaces available - so cabling naturally load-balances across
   leafs and adapts to whatever ports earlier hosts have already
   consumed. The port on each leaf comes from a number pool rather than
   from what this branch can see - see _claim_port for why.
3. Addressing: gives the host a management address from the fabric's
   hypervisor-management segment, once it is attached to the fabric. The
   address belongs here rather than in a generator of its own because it
   is a property of the connection: the prefix is the one the leaf pair
   renders an anycast gateway for, so the address is only reachable
   through the ports cabled above.

   Two conditions gate it, and both are about reachability rather than
   tidiness. The host must have at least one cabled NIC, and the
   deployment its leafs belong to must carry a segment over the address
   pool's prefix. Checking the pool alone is not enough: the pool is
   bootstrap data on the default branch, so it is visible from every
   branch, while the segment is loaded per DC design. Without the segment
   check a branch with no segment would hand out addresses for a subnet
   no leaf routes.

The host's eth0/eth1 NICs come from whichever sized
VIRTUALIZATION_HOST_* object template it was created from
(objects/bootstrap/10_physical_device_templates.yml), not from this
generator. A larger template carries further NICs; only eth0/eth1 are
cabled here.

Idempotent, in the specific sense Infrahub means: a host already placed
in a rack keeps its rack unit, an already-cabled NIC keeps its cable and
its port allocation, and a leaf port is never handed out to more than one
host - in this branch or in any other live branch.

That is not the same as "skip the write". A generator run is the desired
state for its target - Infrahub deletes anything the previous run saved
that this run does not - so every object this generator owns (the host,
its cabled NICs, their port allocations, and the cables to the leafs) is
re-saved on every run
even when nothing about it changed. Skipping those writes is what deleted
host NICs, and then the hosts themselves, from a stack this generator had
cabled on an earlier run. The leaf ports are the mirror image: they belong
to the DC generator, so they are never written or saved here - claiming
them is what once let a recable delete a leaf's physical interface as an
unclaimed member.
"""

from dataclasses import dataclass
from typing import Any

from infrahub_sdk.exceptions import GraphQLError  # type: ignore[import-not-found]
from infrahub_sdk.generator import InfrahubGenerator  # type: ignore[import-not-found]
from infrahub_sdk.protocols import CoreIPAddressPool  # type: ignore[import-not-found]

from .common import extract_single_node, safe_sort_interface_list
from .schema_protocols import (
    DcimCable,
    DcimDevice,
    DcimPortAllocation,
    InterfacePhysical,
    ServiceNetworkSegment,
    VirtualizationPhysicalHost,
)

HOST_INTERFACE_NAMES = ["eth0", "eth1"]

# Declared in objects/bootstrap/21_ip_address_pools.yml over the same prefix the
# hypervisor-management segment uses, so an allocated address sits behind the
# gateway the leaf pair renders. The pool is the starting point for finding that
# segment: its prefix is what the segment must be carrying.
HOST_IP_POOL_NAME = "virtualization_host_pool"

# Segment types that render a gateway for their prefix (see the leaf templates).
# A host address in an l2_only segment would have nothing to route it.
ROUTED_SEGMENT_TYPES = ("l3_gateway", "l3_vrf")

METRO_RACKS_QUERY = """
query MetroRacks($metro_ids: [ID]) {
  LocationMetro(ids: $metro_ids) {
    edges {
      node {
        descendants {
          edges {
            node {
              id
              __typename
            }
          }
        }
      }
    }
  }
}
"""


# Mirrors queries/visualization/rack_elevation.gql: position and device_type
# sit on the relationship peer, only name/status need the generic fragment.
RACK_OCCUPANCY_QUERY = """
query RackOccupancy($rack_ids: [ID]) {
  LocationRack(ids: $rack_ids) {
    edges {
      node {
        id
        name {
          value
        }
        height {
          value
        }
        devices {
          edges {
            node {
              position {
                value
              }
              device_type {
                node {
                  height {
                    value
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

# Port allocations are written with plain mutations where they must stay out of
# the tracking group - see _port_allocation.
CREATE_PORT_ALLOCATION = """
mutation CreatePortAllocation($device: String!, $host_interface: String!) {
  DcimPortAllocationCreate(data: {device: {id: $device}, host_interface: {id: $host_interface}}) {
    ok
    object {
      id
    }
  }
}
"""

REASSIGN_PORT_ALLOCATION = """
mutation ReassignPortAllocation($id: String!, $host_interface: String!) {
  DcimPortAllocationUpdate(data: {id: $id, host_interface: {id: $host_interface}}) {
    ok
  }
}
"""

DELETE_PORT_ALLOCATION = """
mutation DeletePortAllocation($id: String!) {
  DcimPortAllocationDelete(data: {id: $id}) {
    ok
  }
}
"""

PORT_FAR_END_QUERY = """
query PortFarEnd($ids: [ID]) {
  InterfacePhysical(ids: $ids) {
    edges {
      node {
        connector {
          node {
            ... on DcimCable {
              connected_endpoints {
                edges {
                  node {
                    id
                    __typename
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

DEFAULT_RACK_HEIGHT = 42

# Hosts are placed on a fixed grid counted up from the bottom of the rack: the
# first host of a rack takes U1, the next U3, and so on. The stride has to be at
# least as tall as the tallest host, or a 2U host at U1 would overlap the next
# host at U2; _assign_rack warns if it meets a taller one. Counting up from the
# bottom keeps hosts clear of the fabric, which the DC generator stacks
# downwards from U42 in TopologyCreator.assign_devices_to_racks.
RACK_UNIT_STRIDE = 2


@dataclass
class PortClaim:
    """A leaf port _claim_port picked for a host NIC, and the allocation that holds its number.

    Attributes:
        port: The leaf port to cable to.
        allocation: The DcimPortAllocation holding the port's number.
        fresh: Whether the allocation was drawn in this claim, outside any
            tracking group, rather than reused from an earlier run.
        already_cabled: The port is already cabled to this NIC, so there is
            nothing to cable - only the allocation to keep.
    """

    port: Any
    allocation: Any
    fresh: bool
    already_cabled: bool = False


class VirtualizationHostCablingGenerator(InfrahubGenerator):
    """Cable a single VirtualizationPhysicalHost to available leaf switches."""

    async def generate(self, data: dict) -> None:
        """Cable the host in `data` to free customer ports on the least-loaded leafs.

        Args:
            data: GraphQL query result containing one VirtualizationPhysicalHost
        """
        host = extract_single_node(data, "VirtualizationPhysicalHost")
        if host is None:
            self.logger.warning("No VirtualizationPhysicalHost data found in query result")
            return

        host_name = host.get("name", "unknown")
        # Fetched once and re-saved in the `finally` below whatever else
        # happens: the host is the generator's own target, so dropping it out of
        # the tracking group means Infrahub deletes it - together with its
        # interfaces and its VMs, which are components of it - on the next run.
        # A single save on the way out is what makes that unconditional; the
        # steps in between only set fields on host_node. One fetch also saves
        # the placement and addressing steps a round trip each.
        host_node = await self.client.get(kind=VirtualizationPhysicalHost, branch=self.branch, id=host["id"])
        try:
            await self._place_and_cable(host, host_name, host_node)
        finally:
            await host_node.save(allow_upsert=True)

    async def _place_and_cable(self, host: dict[str, Any], host_name: str, host_node: Any) -> None:
        """Rack, cable and address the host, setting fields on `host_node`.

        Never saves `host_node` - generate() does that on every exit path,
        including an exception, so no early return here can drop the host out of
        the tracking group.

        Args:
            host: The cleaned host node from the query.
            host_name: Host name, for logging.
            host_node: The host, fetched by generate().
        """
        # clean_data() collapses an empty relationship's {edges: []} to None
        # rather than [] (it checks truthiness), so `or []` covers both a
        # missing key and a present-but-None one - a brand new host with no
        # interfaces yet hits this every time.
        existing_interfaces = {interface["name"]: interface for interface in host.get("interfaces") or []}

        current_location = host.get("location") or {}
        metro_id = self._resolve_metro_id(current_location)
        if metro_id is None:
            self.logger.warning(f"{host_name} has no metro in its location hierarchy, skipping placement and cabling")
            return

        # Every rack and leaf candidate below is restricted to this set, so a
        # host declared in Frankfurt can never end up racked or cabled in
        # another city's DC.
        rack_ids = await self._get_metro_rack_ids(metro_id)
        if not rack_ids:
            self.logger.info(
                f"No racks exist in {host_name}'s metro yet, leaving it at its "
                "building-level location and skipping cabling"
            )
            return

        host_height = (host.get("device_type") or {}).get("height") or 1
        await self._assign_rack(host_name, host_node, current_location.get("typename"), rack_ids, host_height)

        leafs = await self.client.filters(
            kind=DcimDevice,
            role__value="leaf",
            location__ids=rack_ids,
            branch=self.branch,
        )
        if not leafs:
            self.logger.info(f"No leaf switches exist in {host_name}'s metro yet, skipping cabling")
            return

        # Rank leafs by how many free "customer" ports each currently has,
        # most-available first, so hosts spread out across the fabric instead
        # of piling onto whichever leaf happens to be first.
        #
        # "Free" means no cable attached (connector unset), not status=free:
        # this repo's DC generator marks every interface "active" at device
        # creation time regardless of whether anything is actually plugged
        # in, so status can't be used as an occupancy signal here.
        #
        # One filters() call for all leafs at once - a per-leaf loop here is
        # an N+1 round-trip per host creation.
        # No prefetch_relationships: only the connector's and device's ids are
        # needed, and a cardinality-one relationship always carries its peer id
        # in the response. Prefetching would splice the whole peer device and
        # cable into the selection set once per interface, for two ids.
        interfaces = await self.client.filters(
            kind=InterfacePhysical,
            branch=self.branch,
            device__ids=[leaf.id for leaf in leafs],
            role__value="customer",
        )
        by_name: dict[str, dict[str, Any]] = {leaf.id: {} for leaf in leafs}
        for interface in interfaces:
            # connector.id is None when nothing is cabled to the port.
            if interface.connector.id:
                continue
            device_id = interface.device.id
            if device_id in by_name:
                by_name[device_id][interface.name.value] = interface

        # Keyed by leaf id, not name: two leafs in different DCs of the same
        # metro can share a name, and merging their ports would hand one leaf's
        # port out as the other's.
        free_ports: dict[str, list[Any]] = {
            leaf_id: [ports[name] for name in safe_sort_interface_list(list(ports))]
            for leaf_id, ports in by_name.items()
        }

        ranked_leafs = sorted(
            (leaf for leaf in leafs if free_ports[leaf.id]),
            key=lambda leaf: len(free_ports[leaf.id]),
            reverse=True,
        )
        if not ranked_leafs:
            # Not a return: a host cabled by an earlier run is still attached to
            # the fabric and still needs its address, and the loop below reports
            # each NIC it could not cable.
            self.logger.warning(f"No free customer ports on any leaf switch, cannot cable {host_name}")
        elif len(ranked_leafs) == 1 and len(HOST_INTERFACE_NAMES) > 1:
            # `index % len(ranked_leafs)` still cables every NIC, but with one
            # leaf to choose from they all land on it. The host comes up, so
            # nothing below reports it - say so here, because a single-homed
            # host loses the leaf redundancy this generator exists to provide.
            self.logger.warning(
                f"Only one leaf switch has free customer ports, so {host_name} will be "
                f"single-homed to {ranked_leafs[0].name.value} instead of dual-homed"
            )

        # Only the leafs this host is actually cabled to. _deployment_ids over
        # every leaf in the metro let a host's management address come from a
        # sibling DC's segment when one metro holds two deployments.
        cabled_leafs: dict[str, Any] = {}
        leafs_by_id = {leaf.id: leaf for leaf in leafs}

        attached_nics = 0
        for index, nic_name in enumerate(HOST_INTERFACE_NAMES):
            existing = existing_interfaces.get(nic_name)
            if existing is None:
                # NICs are cloned from the host's sized object template at
                # creation - a missing one means the host was created without
                # a VIRTUALIZATION_HOST_* template.
                self.logger.warning(
                    f"- {host_name} has no {nic_name} interface (expected from its "
                    f"VIRTUALIZATION_HOST_* object template), skipping"
                )
                continue
            if existing.get("connector"):
                self.logger.info(f"- {host_name}:{nic_name} already cabled, keeping it")
                far_device_id = await self._retain_cabling(existing["id"], (existing["connector"] or {}).get("id"))
                await self._retain_port_allocation(existing["id"])
                if far_device_id and far_device_id in leafs_by_id:
                    cabled_leafs[far_device_id] = leafs_by_id[far_device_id]
                attached_nics += 1
                continue

            host_iface = await self.client.get(
                kind=InterfacePhysical,
                branch=self.branch,
                id=existing["id"],
            )

            attached, cabled_leaf = await self._cable_nic(
                host_name, nic_name, index, host_iface, ranked_leafs, free_ports
            )
            if attached:
                attached_nics += 1
                if cabled_leaf is not None:
                    cabled_leafs[cabled_leaf.id] = cabled_leaf
            else:
                self.logger.warning(f"No leaf switches with free ports left for {host_name}:{nic_name}")

        if not attached_nics:
            self.logger.info(
                f"{host_name} is not attached to the fabric, so it gets no management address "
                "(an address it cannot reach is worse than none)"
            )
            return

        await self._assign_management_address(
            host_name=host_name,
            host_node=host_node,
            primary_address=host.get("primary_address"),
            deployment_ids=self._deployment_ids(list(cabled_leafs.values())),
        )

    async def _cable_nic(
        self,
        host_name: str,
        nic_name: str,
        index: int,
        host_iface: Any,
        ranked_leafs: list[Any],
        free_ports: dict[str, list[Any]],
    ) -> tuple[bool, Any | None]:
        """Cable one host NIC to a leaf port the number pool hands it.

        Concurrent runs for other hosts receive different numbers from the
        pool, but a port cabled without an allocation can still be taken
        between the scan in _place_and_cable and the cable write - Infrahub
        rejects the second cable with a "maximum of 1 peer" error. The claim is
        then released and _claim_port asked again, instead of failing the host.

        Args:
            host_name: Host name, for logging.
            nic_name: Host NIC name.
            index: Position of the NIC in HOST_INTERFACE_NAMES, which picks the
                leaf so consecutive NICs land on different leafs.
            host_iface: The host NIC, fetched for writing.
            ranked_leafs: Leafs with free ports, most free first. A leaf whose
                ports run out is removed in place.
            free_ports: Each leaf's customer ports with no cable, by leaf id.
                Ports are removed in place as they are tried.

        Returns:
            Whether the NIC is attached to the fabric, and the leaf it is
            cabled to when this run knows it.
        """
        passed_over: set[str] = set()
        while ranked_leafs:
            leaf = ranked_leafs[index % len(ranked_leafs)]
            pool = free_ports[leaf.id]
            claim = await self._claim_port(leaf, pool, host_name, nic_name, host_iface.id, passed_over)
            if not pool:
                # Dropping an exhausted leaf here is what keeps every leaf left
                # in ranked_leafs backed by at least one free port.
                ranked_leafs[:] = [item for item in ranked_leafs if item.id != leaf.id]
            if claim is None:
                continue
            if claim.already_cabled:
                self.logger.info(f"- {host_name}:{nic_name} is already cabled to {leaf.name.value}, keeping it")
                await self._keep_tracked(claim.allocation)
                await self._retain_cabling(host_iface.id, await self._cable_id(host_iface.id))
                return True, leaf
            leaf_iface = claim.port

            host_iface.status.value = "active"
            host_iface.description.value = f"Uplink to {leaf.name.value} {leaf_iface.name.value}"

            try:
                cable = await self.client.create(
                    kind=DcimCable,
                    branch=self.branch,
                    data={
                        "status": "connected",
                        "cable_type": "cat6",
                        "connected_endpoints": [host_iface.id, leaf_iface.id],
                    },
                )
                await cable.save(allow_upsert=True)
            except GraphQLError as exc:
                cable_id = await self._cable_id(host_iface.id)
                if cable_id:
                    # An overlapping run for this same host cabled the NIC
                    # first. Both runs share the host's tracking group, so the
                    # cable, the NIC and the port allocation are saved again
                    # here, or whichever run finishes last would delete them.
                    # When that run cabled the very port claimed here, it did so
                    # with this same allocation, so the claim is kept, not
                    # released.
                    _, port_owner = await self._far_end_interface(leaf_iface.id)
                    if port_owner != host_iface.id:
                        await self._release_claim(claim)
                    self.logger.info(f"- {host_name}:{nic_name} was cabled by an overlapping run, keeping it")
                    far_device_id = await self._retain_cabling(host_iface.id, cable_id)
                    await self._retain_port_allocation(host_iface.id)
                    if port_owner == host_iface.id:
                        return True, leaf
                    return True, next((item for item in ranked_leafs if item.id == far_device_id), None)
                await self._release_claim(claim)
                self.logger.warning(
                    f"- {leaf.name.value}:{leaf_iface.name.value} was claimed by a concurrent "
                    f"run ({exc}), trying another port for {host_name}:{nic_name}"
                )
                continue

            # Only now that the cable exists does the allocation join this
            # host's tracking group, like the cable and the NIC.
            await self._keep_tracked(claim.allocation)

            # The leaf port is never written or saved here. The cable's
            # connected_endpoints already joins both sides, and the port belongs
            # to the DC generator: saving it would enrol it in this generator's
            # tracking group, and a later run that picks a different port (after
            # a recable) would then delete the leaf's physical interface as an
            # unclaimed member.
            host_iface.connector = cable.id  # type: ignore[assignment]
            await host_iface.save(allow_upsert=True)

            self.logger.info(f"- Cabled {host_name}:{nic_name} -> {leaf.name.value}:{leaf_iface.name.value}")
            return True, leaf
        return False, None

    async def _claim_port(
        self,
        leaf: Any,
        candidates: list[Any],
        host_name: str,
        nic_name: str,
        host_interface_id: str,
        passed_over: set[str],
    ) -> PortClaim | None:
        """Pick the leaf port the number pool hands this host NIC.

        Picking the first port with no cable only sees this branch: a host
        cabled on another branch that is not merged yet leaves its port looking
        free, so two branches that each add a host pick the same port and the
        second one hits a conflict on the port's connector at merge time. A
        DcimPortAllocation draws its port_index from a number pool that counts
        the numbers held on every live branch, scoped to the leaf, so each
        branch receives a different port - and a number held only by a deleted
        branch is handed out again. The index is the position of the port in
        the leaf's customer ports, sorted by name.

        A port the pool hands out can already have a cable: one made before
        port allocations existed, or by hand. The pool cannot know about it, so
        the allocation is handed to the NIC on the far end of that cable - or
        to the port itself when the far end is not a physical interface - which
        records the cable, and the next number is drawn.

        Nothing here joins the tracking group: the caller keeps the allocation
        once the cable exists. An allocation from an earlier run whose port is
        not free is only passed over, never deleted or handed on - it is a
        member of the previous run's group, so Infrahub removes it at the end of
        this run when it is not saved again.

        Each pass returns, records one existing cable, passes over one earlier
        allocation, or gives up on the leaf, so the loop ends. Every call that
        returns None empties `candidates` or leaves it shorter, so the cabling
        loop always moves on.

        Args:
            leaf: The leaf switch to cable to.
            candidates: The leaf's customer ports with no cable in this branch,
                sorted by name.
            host_name: Host name, for logging.
            nic_name: Host NIC name, for logging.
            host_interface_id: The host NIC that will be cabled.
            passed_over: Allocations from earlier runs already passed over
                for this NIC. Updated in place.

        Returns:
            The claim, or None when this leaf cannot give a port.
        """
        ports = await self.client.filters(
            kind=InterfacePhysical,
            branch=self.branch,
            device__ids=[leaf.id],
            role__value="customer",
        )
        by_name = {port.name.value: port for port in ports}
        ordered = [by_name[name] for name in safe_sort_interface_list(list(by_name))]

        while candidates:
            try:
                allocation, fresh = await self._port_allocation(leaf.id, host_interface_id, passed_over)
            except GraphQLError as exc:
                self.logger.warning(
                    f"- No port number drawn on {leaf.name.value} for {host_name}:{nic_name} ({exc}), "
                    "skipping this leaf"
                )
                candidates.clear()
                return None
            index = allocation.port_index.value
            if index is None or not 1 <= index <= len(ordered):
                self.logger.warning(
                    f"- {leaf.name.value} has no customer port #{index} for {host_name}:{nic_name}, skipping this leaf"
                )
                await self._release_claim(PortClaim(port=None, allocation=allocation, fresh=fresh))
                candidates.clear()
                return None

            port = ordered[index - 1]
            for position, candidate in enumerate(candidates):
                if candidate.id == port.id:
                    return PortClaim(port=candidates.pop(position), allocation=allocation, fresh=fresh)

            if not fresh:
                passed_over.add(allocation.id)
                continue

            has_cable, owner_id = await self._far_end_interface(port.id)
            if not has_cable:
                # Free, but no longer a candidate: an earlier attempt in this
                # run already tried it. Drawing again would hand back the same
                # number, so give it back and leave this leaf.
                await self._delete_port_allocation(allocation.id)
                candidates.clear()
                return None
            if owner_id == host_interface_id:
                return PortClaim(port=port, allocation=allocation, fresh=fresh, already_cabled=True)
            await self.client.execute_graphql(
                query=REASSIGN_PORT_ALLOCATION,
                variables={"id": allocation.id, "host_interface": owner_id or port.id},
                branch_name=self.branch,
            )
            self.logger.info(
                f"- Recorded the existing cable on {leaf.name.value}:{port.name.value} (#{index}), "
                f"drawing another port for {host_name}:{nic_name}"
            )
        return None

    async def _port_allocation(self, leaf_id: str, host_interface_id: str, passed_over: set[str]) -> tuple[Any, bool]:
        """Return the NIC's allocation on the leaf, drawing a number when it has none.

        A new allocation is created with a plain mutation, outside the tracking
        group: one that ends up recording another NIC's cable must not belong to
        this host's run, or a later run of this host would delete it.

        Args:
            leaf_id: The leaf switch.
            host_interface_id: The host NIC.
            passed_over: Allocations from earlier runs not to return again.

        Returns:
            The allocation, with the number Infrahub drew in port_index, and
            whether it was drawn now rather than held from an earlier run.

        Raises:
            GraphQLError: When no number can be drawn, for example because the
                leaf's pool has none left.
        """
        allocations = await self.client.filters(
            kind=DcimPortAllocation,
            branch=self.branch,
            host_interface__ids=[host_interface_id],
            device__ids=[leaf_id],
        )
        for allocation in allocations:
            if allocation.id not in passed_over:
                return allocation, False
        result = await self.client.execute_graphql(
            query=CREATE_PORT_ALLOCATION,
            variables={"device": leaf_id, "host_interface": host_interface_id},
            branch_name=self.branch,
        )
        allocation_id = result["DcimPortAllocationCreate"]["object"]["id"]
        return await self.client.get(kind=DcimPortAllocation, branch=self.branch, id=allocation_id), True

    async def _release_claim(self, claim: PortClaim) -> None:
        """Give back the number of a claim that will not be cabled.

        Only an allocation drawn in this claim is deleted. One from an earlier
        run is a member of the previous run's tracking group, so Infrahub
        removes it at the end of this run as long as it is not saved again.

        Args:
            claim: The claim to release.
        """
        if claim.fresh:
            await self._delete_port_allocation(claim.allocation.id)

    async def _cable_id(self, interface_id: str) -> str | None:
        """Return the cable attached to an interface now, read fresh.

        Args:
            interface_id: The interface.

        Returns:
            The cable's id, or None when no cable is attached.
        """
        interface = await self.client.get(kind=InterfacePhysical, branch=self.branch, id=interface_id)
        return interface.connector.id or None

    async def _delete_port_allocation(self, allocation_id: str) -> None:
        """Delete an allocation this run drew but cannot use, so its number is free again.

        Args:
            allocation_id: The allocation to delete.
        """
        await self.client.execute_graphql(
            query=DELETE_PORT_ALLOCATION,
            variables={"id": allocation_id},
            branch_name=self.branch,
        )

    async def _far_end_interface(self, port_id: str) -> tuple[bool, str | None]:
        """Return the physical interface on the far end of the port's cable.

        Read fresh rather than from the scan in _place_and_cable, so a cable a
        concurrent run made since then is found too.

        Args:
            port_id: The leaf port.

        Returns:
            Whether the port has a cable, and the id of the physical interface
            on its far end - None when there is no cable or the far end is not
            a physical interface.
        """
        result = await self.client.execute_graphql(
            query=PORT_FAR_END_QUERY,
            variables={"ids": [port_id]},
            branch_name=self.branch,
        )
        for port_edge in result.get("InterfacePhysical", {}).get("edges", []):
            connector = (port_edge["node"].get("connector") or {}).get("node")
            if not connector:
                continue
            for edge in (connector.get("connected_endpoints") or {}).get("edges", []):
                endpoint = edge["node"]
                if endpoint["id"] != port_id and endpoint["__typename"] == "InterfacePhysical":
                    return True, endpoint["id"]
            return True, None
        return False, None

    async def _retain_port_allocation(self, host_interface_id: str) -> None:
        """Keep the port allocation of an already-cabled host NIC in the tracking group.

        The allocation was saved by the run that did the cabling. Without this,
        a later run hands Infrahub a desired state with no allocation in it,
        Infrahub deletes it, and the number pool hands the port, which still
        has its cable, to the next host.

        Args:
            host_interface_id: The host NIC that is already cabled.
        """
        allocations = await self.client.filters(
            kind=DcimPortAllocation,
            branch=self.branch,
            host_interface__ids=[host_interface_id],
        )
        for allocation in allocations:
            await self._keep_tracked(allocation)

    @staticmethod
    async def _keep_tracked(node: Any) -> None:
        """Re-save an object this generator already owns, so Infrahub keeps it.

        A generator run is the desired state for its target: Infrahub deletes
        whatever the previous run saved and this run does not. "Nothing changed,
        skip the write" is therefore not a no-op, it is a delete one run later.

        Args:
            node: Node to re-save. A save with no changed attribute is a cheap
                way to say "still mine".
        """
        await node.save(allow_upsert=True)

    async def _retain_cabling(self, host_interface_id: str, cable_id: str | None) -> str | None:
        """Keep an existing cable and the host NIC it joins in the tracking group.

        The cable and the host NIC were saved by the run that did the cabling,
        so they are this generator's to keep alive. Without this, the run that
        finds a host already cabled hands Infrahub a desired state with no
        cable in it, and the fabric loses the connection. The leaf port on the
        far end is deliberately not re-saved: it belongs to the DC generator,
        and claiming it here is what once let a recable delete a leaf's
        physical interface.

        Args:
            host_interface_id: The host NIC that is already cabled.
            cable_id: The cable attached to it, from the query payload.

        Returns:
            The id of the device on the far end of the cable (the leaf), or
            None when it cannot be resolved.
        """
        if cable_id is None:
            host_interface = await self.client.get(kind=InterfacePhysical, branch=self.branch, id=host_interface_id)
            await self._keep_tracked(host_interface)
            return None

        # The cable's endpoints are both ports it joins - the host NIC and the
        # leaf port - so fetching it prefetched covers the NIC too, with no
        # separate read for it.
        cable = await self.client.get(
            kind=DcimCable,
            branch=self.branch,
            id=cable_id,
            prefetch_relationships=True,
            include=["connected_endpoints"],
        )
        await self._keep_tracked(cable)
        far_device_id = None
        for endpoint in cable.connected_endpoints.peers:
            if endpoint.peer.id == host_interface_id:
                await self._keep_tracked(endpoint.peer)
            else:
                # The endpoint protocol is the DcimEndpoint generic; the peer
                # here is always an InterfacePhysical, which carries `device`.
                try:
                    far_device_id = endpoint.peer.device.id  # type: ignore[attr-defined]
                except (AttributeError, ValueError):
                    far_device_id = None
        return far_device_id

    @staticmethod
    def _deployment_ids(leafs: list[Any]) -> list[str]:
        """Collect the deployments the host's cabled leaf switches belong to.

        The DC generator stamps `topology` on every switch it creates, which is
        what ties a leaf to its deployment - and a segment names exactly one
        deployment. Going host -> cabled leafs -> deployment is what lets the
        segment be found without the generator knowing any DC design by name,
        and scoping it to the cabled leafs (not every leaf in the metro) is
        what guarantees the address comes from the prefix those leafs actually
        render a gateway for.

        Args:
            leafs: Leaf switches the host is cabled to.

        Returns:
            Unique deployment IDs, empty when no leaf carries one.
        """
        ids = []
        for leaf in leafs:
            try:
                deployment_id = leaf.topology.id
            except (AttributeError, ValueError):
                continue
            if deployment_id and deployment_id not in ids:
                ids.append(deployment_id)
        return ids

    async def _find_management_segment(self, deployment_ids: list[str], prefix_ids: list[str]) -> Any | None:
        """Find the routed segment that carries one of the pool's prefixes.

        Args:
            deployment_ids: Deployments the host's leafs belong to.
            prefix_ids: Prefix IDs backing the host address pool.

        Returns:
            The matching segment, or None when this fabric has none.
        """
        if not deployment_ids or not prefix_ids:
            return None

        segments = await self.client.filters(
            kind=ServiceNetworkSegment,
            branch=self.branch,
            deployment__ids=deployment_ids,
            prefix__ids=prefix_ids,
        )
        return next(
            (segment for segment in segments if segment.segment_type.value in ROUTED_SEGMENT_TYPES),
            None,
        )

    async def _assign_management_address(
        self,
        host_name: str,
        host_node: Any,
        primary_address: dict[str, Any] | None,
        deployment_ids: list[str],
    ) -> None:
        """Give the host an address from its fabric's hypervisor-management segment.

        Idempotent: a host that already has a primary address keeps it, so
        re-running the generator never reallocates.

        Neither a missing pool nor a missing segment is an error. Both mean the
        same thing - this fabric has nowhere to put a hypervisor address - and
        leaving the host unaddressed beats inventing a subnet no leaf routes.
        The segment is what makes the address reachable, so it is the condition
        that matters: the pool is bootstrap data visible from every branch,
        while the segment is loaded per DC design.

        Args:
            host_name: Host name, for logging
            host_node: The host node. Only mutated here; generate() saves it.
            primary_address: The host's existing primary address from the query,
                or None when it has none.
            deployment_ids: Deployments the host's leaf switches belong to, used
                to find the segment that serves this fabric.
        """
        if primary_address:
            self.logger.info(f"- {host_name} already has management address {primary_address.get('address')}")
            return

        pool = await self.client.get(
            kind=CoreIPAddressPool,
            branch=self.branch,
            name__value=HOST_IP_POOL_NAME,
            raise_when_missing=False,
            prefetch_relationships=True,
            include=["resources"],
        )
        if pool is None:
            self.logger.info(
                f"- No {HOST_IP_POOL_NAME} in this branch, leaving {host_name} without a management address"
            )
            return

        prefix_ids = [resource.id for resource in pool.resources.peers if resource.id]
        segment = await self._find_management_segment(deployment_ids, prefix_ids)
        if segment is None:
            self.logger.info(
                f"- No routed segment over the {HOST_IP_POOL_NAME} prefix in {host_name}'s deployment, "
                "leaving it without a management address - load a hypervisor-management segment "
                "(objects/segments/) for this DC design to have one allocated"
            )
            return
        self.logger.info(f"- {host_name} is served by segment {segment.name.value} (VLAN {segment.vlan_id.value})")

        address: Any = await self.client.allocate_next_ip_address(
            resource_pool=pool,
            identifier=f"{host_name}-mgmt",
            data={"description": f"{host_name} hypervisor management address"},
            branch=self.branch,
        )
        if address is None:
            self.logger.warning(f"- {HOST_IP_POOL_NAME} had no free address for {host_name}")
            return

        host_node.primary_address = address.id  # type: ignore[assignment]
        self.logger.info(f"- Allocated {address.address.value} to {host_name} from {HOST_IP_POOL_NAME}")

    @staticmethod
    def _resolve_metro_id(location: dict) -> str | None:
        """Find the LocationMetro in the host's location hierarchy.

        Args:
            location: The cleaned location dict from the query (id, typename,
                and ancestors when the location is a building or rack).

        Returns:
            The metro ID, or None if the hierarchy has no metro.
        """
        if location.get("typename") == "LocationMetro":
            return location.get("id")
        for ancestor in location.get("ancestors") or []:
            if ancestor.get("typename") == "LocationMetro":
                return ancestor.get("id")
        return None

    async def _get_metro_rack_ids(self, metro_id: str) -> list[str]:
        """Return the IDs of every LocationRack under the given metro.

        Args:
            metro_id: ID of the LocationMetro to scope to.

        Returns:
            Rack IDs under the metro (empty when no DC design exists there yet).
        """
        result = await self.client.execute_graphql(
            query=METRO_RACKS_QUERY,
            variables={"metro_ids": [metro_id]},
            branch_name=self.branch,
        )
        rack_ids = []
        for metro_edge in result.get("LocationMetro", {}).get("edges", []):
            for edge in metro_edge["node"].get("descendants", {}).get("edges", []):
                if edge["node"]["__typename"] == "LocationRack":
                    rack_ids.append(edge["node"]["id"])
        return rack_ids

    async def _assign_rack(
        self,
        host_name: str,
        host_node: Any,
        current_location_typename: str | None,
        rack_ids: list[str],
        host_height: int,
    ) -> None:
        """Place the host in a rack of its own metro, if any exist.

        A host already in a rack keeps its place. Nothing is saved here -
        generate() saves the host on every exit path.

        Rack and rack unit are a function of the host's own name, not of how
        full the racks are when this runs. One generator instance runs per host,
        and loading a file of hosts fires all of them at once across the task
        workers, so an occupancy-derived choice makes every host read the racks
        before any sibling has saved: all of them then pick the same "emptiest"
        rack and the same free unit, and the elevation draws six hosts stacked
        on one another. Sorting the metro's hosts by name and taking this host's
        own index gives each concurrent run a different answer from the same
        input, which is how the DC generator places the fabric too - there
        `leaf-01` owns Rack-1 by its name rather than by what it finds.

        Args:
            host_name: Host name, for logging
            host_node: The host node to place
            current_location_typename: __typename of the host's current location
            rack_ids: IDs of the racks in the host's metro (never empty)
            host_height: Height of the host in rack units, from its device type
        """
        if current_location_typename == "LocationRack":
            self.logger.info(f"- {host_name} already placed in a rack, keeping it there")
            return

        racks = await self._rack_occupancy(rack_ids)
        if not racks:
            self.logger.warning(f"- No rack occupancy returned for {host_name}, leaving it where it is")
            return

        slot = await self._placement_slot(host_name)
        if slot is None:
            self.logger.warning(f"- {host_name} not found among the hosts to place, leaving it where it is")
            return

        # Ordered by name so every concurrent run indexes the same list. Racks
        # spread across slots and units stack within them, so consecutive hosts
        # fill rack 1 U1, rack 2 U1, ... and only come back to rack 1 at U3 once
        # every rack holds one.
        racks.sort(key=lambda rack: rack["name"])
        target = racks[slot % len(racks)]
        position = 1 + (slot // len(racks)) * RACK_UNIT_STRIDE

        if host_height > RACK_UNIT_STRIDE:
            self.logger.warning(
                f"- {host_name} is {host_height}U, taller than the {RACK_UNIT_STRIDE}U placement grid"
                " - it may overlap the host above it"
            )

        # The slot keeps hosts off each other, but not off the fabric the DC
        # generator already racked, nor off a host placed by an earlier run
        # whose name sorts later than this one's. Step up the grid until the
        # host's whole footprint is clear.
        while position + host_height - 1 <= target["rack_height"] and not target["occupied_units"].isdisjoint(
            range(position, position + host_height)
        ):
            position += RACK_UNIT_STRIDE

        host_node.location = target["id"]  # type: ignore[assignment]
        if position + host_height - 1 > target["rack_height"]:
            self.logger.warning(
                f"- Placed {host_name} in rack {target['name']} without a position "
                f"({host_height}U does not fit) - it will not show in the rack elevation"
            )
        else:
            host_node.position = position  # type: ignore[assignment]
            self.logger.info(f"- Placed {host_name} in rack {target['name']} at U{position}")

    async def _placement_slot(self, host_name: str) -> int | None:
        """Return this host's index among all hosts, ordered by name.

        The index is what makes placement deterministic: it depends on the set
        of hosts, which every concurrent run of this generator sees identically,
        rather than on how far those runs have progressed.

        Hosts of other metros are counted too. They cost nothing but a wider
        spread, since the slot is only ever resolved against the racks of the
        host's own metro, and leaving them in keeps the index independent of
        which location each host has reached.

        Args:
            host_name: Name of the host being placed

        Returns:
            The host's 0-based index, or None if it is not found.
        """
        hosts = await self.client.filters(
            kind=VirtualizationPhysicalHost,
            branch=self.branch,
            include=["name"],
        )
        names = sorted(host.name.value for host in hosts)
        return names.index(host_name) if host_name in names else None

    async def _rack_occupancy(self, rack_ids: list[str]) -> list[dict[str, Any]]:
        """Summarise how full each candidate rack is, in one round trip.

        A rack's devices are read through GraphQL rather than
        `LocationRack.devices.peers`: `filters(prefetch_relationships=True)`
        leaves a many-relationship empty, so a peer count is always zero and
        every host would pile into whichever rack happened to be first.

        Args:
            rack_ids: IDs of the racks in the host's metro

        Returns:
            One dict per rack with its id, name, rack_height, and the set of
            rack units its devices already occupy - a device's whole footprint,
            not just the unit it is anchored at, so a 2U device at U41 reports
            both U41 and U42.
        """
        result = await self.client.execute_graphql(
            query=RACK_OCCUPANCY_QUERY,
            variables={"rack_ids": rack_ids},
            branch_name=self.branch,
        )

        racks = []
        for edge in result.get("LocationRack", {}).get("edges", []):
            node = edge["node"]
            rack_height = (node.get("height") or {}).get("value") or DEFAULT_RACK_HEIGHT
            occupied_units: set[int] = set()
            for device_edge in node.get("devices", {}).get("edges", []):
                device = device_edge["node"]
                device_height = (((device.get("device_type") or {}).get("node") or {}).get("height") or {}).get(
                    "value"
                ) or 1
                position = (device.get("position") or {}).get("value")
                # A device with no position is not drawn in the elevation, so it
                # holds no unit anything could collide with.
                if position is not None:
                    occupied_units.update(range(position, position + device_height))
            racks.append(
                {
                    "id": node["id"],
                    "name": node["name"]["value"],
                    "rack_height": rack_height,
                    "occupied_units": occupied_units,
                }
            )
        return racks
