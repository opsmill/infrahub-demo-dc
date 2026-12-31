"""Unit tests for how the virtualization cabling generator claims leaf ports.

The port comes from a DcimPortAllocation whose port_index Infrahub draws from a
number pool scoped to the leaf. These tests cover the generator's side of that:
turning the index into a port, keeping a NIC's allocation in the tracking group,
recording cables the pool does not know about, and giving numbers back when a
leaf cannot be used. Whether the pool itself hands out different numbers on
different branches is Infrahub's behaviour, covered by the integration suite.
"""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from generators.generate_virtualization_cabling import (
    CREATE_PORT_ALLOCATION,
    DELETE_PORT_ALLOCATION,
    PORT_FAR_END_QUERY,
    REASSIGN_PORT_ALLOCATION,
    VirtualizationHostCablingGenerator,
)
from generators.schema_protocols import DcimPortAllocation, InterfacePhysical

LEAF = SimpleNamespace(id="leaf-1", name=SimpleNamespace(value="leaf-01"))
NIC_ID = "nic-eth0"


def _port(name: str) -> SimpleNamespace:
    """Build a leaf port with the fields the generator reads."""
    return SimpleNamespace(id=f"port-{name}", name=SimpleNamespace(value=name))


def _allocation(allocation_id: str, index: int | None) -> SimpleNamespace:
    """Build a DcimPortAllocation holding `index`."""
    return SimpleNamespace(id=allocation_id, port_index=SimpleNamespace(value=index), save=AsyncMock())


def _far_end(port_id: str, endpoint_id: str | None, typename: str = "InterfacePhysical") -> dict[str, Any]:
    """Build the PORT_FAR_END_QUERY result for a port cabled to `endpoint_id`."""
    endpoints = [{"node": {"id": port_id, "__typename": "InterfacePhysical"}}]
    if endpoint_id is not None:
        endpoints.append({"node": {"id": endpoint_id, "__typename": typename}})
    connector = {"node": {"connected_endpoints": {"edges": endpoints}}}
    return {"InterfacePhysical": {"edges": [{"node": {"connector": connector}}]}}


class FakeInfrahub:
    """Mocked client: ports and existing allocations as given, new numbers drawn in order."""

    def __init__(
        self,
        ports: list[SimpleNamespace],
        draws: list[int | None] | None = None,
        existing: list[SimpleNamespace] | None = None,
        far_ends: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.ports = ports
        self.draws = list(draws or [])
        self.existing = existing or []
        self.far_ends = far_ends or {}
        self.created: list[SimpleNamespace] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.client = MagicMock()
        self.client.filters = AsyncMock(side_effect=self.filters)
        self.client.execute_graphql = AsyncMock(side_effect=self.execute_graphql)
        self.client.get = AsyncMock(side_effect=self.get)

    async def filters(self, kind: Any, **_: Any) -> list[Any]:
        """Answer the generator's filters() calls."""
        if kind is DcimPortAllocation:
            return self.existing
        if kind is InterfacePhysical:
            return self.ports
        raise AssertionError(f"unexpected filters() kind {kind}")

    async def execute_graphql(self, query: str, variables: dict[str, Any], **_: Any) -> dict[str, Any]:
        """Answer the generator's raw mutations and queries."""
        name = {
            CREATE_PORT_ALLOCATION: "create",
            REASSIGN_PORT_ALLOCATION: "reassign",
            DELETE_PORT_ALLOCATION: "delete",
            PORT_FAR_END_QUERY: "far_end",
        }[query]
        self.calls.append((name, variables))
        if name == "create":
            allocation = _allocation(f"allocation-{len(self.created) + 1}", self.draws.pop(0))
            self.created.append(allocation)
            return {"DcimPortAllocationCreate": {"object": {"id": allocation.id}}}
        if name == "far_end":
            port_id = variables["ids"][0]
            return self.far_ends.get(port_id, _far_end(port_id, None))
        return {}

    async def get(self, kind: Any, id: str, **_: Any) -> SimpleNamespace:
        """Return an allocation created earlier in the test."""
        assert kind is DcimPortAllocation
        return next(allocation for allocation in self.created if allocation.id == id)

    def called(self, name: str) -> list[dict[str, Any]]:
        """Variables of every raw call named `name`."""
        return [variables for call, variables in self.calls if call == name]


def _generator(fake: FakeInfrahub) -> VirtualizationHostCablingGenerator:
    """Build the generator around the fake client, skipping InfrahubGenerator's constructor."""
    generator = VirtualizationHostCablingGenerator.__new__(VirtualizationHostCablingGenerator)
    generator.client = fake.client
    generator.branch = "add-host"
    generator.logger = MagicMock()
    return generator


async def test_index_is_position_in_ports_sorted_by_name() -> None:
    """Index 3 is the third port in interface order, and the allocation joins the tracking group."""
    ports = [_port("Ethernet10"), _port("Ethernet2"), _port("Ethernet1"), _port("Ethernet3")]
    fake = FakeInfrahub(ports, draws=[3])
    candidates = [_port("Ethernet1"), _port("Ethernet2"), _port("Ethernet3"), _port("Ethernet10")]

    port = await _generator(fake)._claim_port(LEAF, candidates, "host-1", "eth0", NIC_ID)

    assert port is not None
    assert port.name.value == "Ethernet3"
    assert [candidate.name.value for candidate in candidates] == ["Ethernet1", "Ethernet2", "Ethernet10"]
    assert fake.called("create") == [{"device": "leaf-1", "host_interface": NIC_ID}]
    fake.created[0].save.assert_awaited_once_with(allow_upsert=True)


async def test_existing_allocation_is_reused_and_saved_again() -> None:
    """A NIC that already holds a number keeps it, and saves it so a later run does not delete it."""
    allocation = _allocation("allocation-earlier", 2)
    fake = FakeInfrahub([_port("Ethernet1"), _port("Ethernet2")], existing=[allocation])
    candidates = [_port("Ethernet1"), _port("Ethernet2")]

    port = await _generator(fake)._claim_port(LEAF, candidates, "host-1", "eth0", NIC_ID)

    assert port is not None
    assert port.name.value == "Ethernet2"
    assert fake.called("create") == []
    allocation.save.assert_awaited_once_with(allow_upsert=True)


async def test_existing_cable_is_recorded_and_next_port_taken() -> None:
    """A drawn port that already has a cable goes to the NIC on its far end; the next number is used."""
    ports = [_port("Ethernet1"), _port("Ethernet2"), _port("Ethernet3")]
    fake = FakeInfrahub(
        ports,
        draws=[1, 2],
        far_ends={"port-Ethernet1": _far_end("port-Ethernet1", "nic-of-older-host")},
    )
    candidates = [_port("Ethernet2"), _port("Ethernet3")]

    port = await _generator(fake)._claim_port(LEAF, candidates, "host-1", "eth0", NIC_ID)

    assert port is not None
    assert port.name.value == "Ethernet2"
    assert fake.called("reassign") == [{"id": "allocation-1", "host_interface": "nic-of-older-host"}]
    # The recorded allocation belongs to the older host, not to this host's run.
    fake.created[0].save.assert_not_awaited()
    fake.created[1].save.assert_awaited_once_with(allow_upsert=True)
    assert fake.called("delete") == []


async def test_taken_port_with_no_host_nic_gives_the_number_back() -> None:
    """A drawn port taken by something other than a host NIC skips the leaf and frees the number."""
    fake = FakeInfrahub(
        [_port("Ethernet1"), _port("Ethernet2")],
        draws=[1],
        far_ends={"port-Ethernet1": _far_end("port-Ethernet1", "console-1", typename="DcimConsoleInterface")},
    )
    candidates = [_port("Ethernet2")]

    port = await _generator(fake)._claim_port(LEAF, candidates, "host-1", "eth0", NIC_ID)

    assert port is None
    assert candidates == []
    assert fake.called("delete") == [{"id": "allocation-1"}]
    assert fake.called("reassign") == []


async def test_index_past_the_last_port_gives_the_number_back() -> None:
    """A leaf with fewer customer ports than the drawn number is skipped and the number freed."""
    fake = FakeInfrahub([_port("Ethernet1"), _port("Ethernet2")], draws=[3])
    candidates = [_port("Ethernet1"), _port("Ethernet2")]

    port = await _generator(fake)._claim_port(LEAF, candidates, "host-1", "eth0", NIC_ID)

    assert port is None
    assert candidates == []
    assert fake.called("delete") == [{"id": "allocation-1"}]


async def test_retained_allocation_is_saved_again() -> None:
    """An already-cabled NIC's allocation is re-saved, so Infrahub keeps it and the number stays held."""
    allocation = _allocation("allocation-earlier", 1)
    fake = FakeInfrahub([], existing=[allocation])

    await _generator(fake)._retain_port_allocation(NIC_ID)

    allocation.save.assert_awaited_once_with(allow_upsert=True)
