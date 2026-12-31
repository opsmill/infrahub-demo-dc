"""Unit tests for how the virtualization cabling generator claims leaf ports.

The port comes from a DcimPortAllocation whose port_index Infrahub draws from a
number pool scoped to the leaf. These tests cover the generator's side of that:
turning the index into a port, reusing a NIC's existing allocation, and what
happens when the pool and the cabling disagree.
"""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from generators.generate_virtualization_cabling import VirtualizationHostCablingGenerator
from generators.schema_protocols import DcimPortAllocation, InterfacePhysical

LEAF_ID = "leaf-1"
NIC_ID = "nic-eth0"


def _port(name: str) -> SimpleNamespace:
    """Build a leaf port with the fields the generator reads."""
    return SimpleNamespace(id=f"port-{name}", name=SimpleNamespace(value=name))


def _allocation(index: int | None) -> SimpleNamespace:
    """Build a saved DcimPortAllocation holding `index`."""
    return SimpleNamespace(id="allocation-1", port_index=SimpleNamespace(value=index), save=AsyncMock())


def _generator(
    ports: list[SimpleNamespace],
    drawn_index: int | None = 1,
    existing: list[SimpleNamespace] | None = None,
) -> tuple[VirtualizationHostCablingGenerator, MagicMock]:
    """Build the generator with a mocked client, skipping InfrahubGenerator's constructor.

    Args:
        ports: The leaf's customer ports, as the client returns them.
        drawn_index: The number the pool hands a new allocation.
        existing: Allocations the NIC already holds on the leaf.

    Returns:
        The generator, and its mocked client for assertions.
    """

    async def filters(kind: Any, **_: Any) -> list[Any]:
        if kind is DcimPortAllocation:
            return existing or []
        if kind is InterfacePhysical:
            return ports
        raise AssertionError(f"unexpected filters() kind {kind}")

    client = MagicMock()
    client.filters = AsyncMock(side_effect=filters)
    client.create = AsyncMock(return_value=SimpleNamespace(id="allocation-1", save=AsyncMock()))
    client.get = AsyncMock(return_value=_allocation(drawn_index))

    generator = VirtualizationHostCablingGenerator.__new__(VirtualizationHostCablingGenerator)
    generator.client = client
    generator.branch = "add-host"
    generator.logger = MagicMock()
    return generator, client


LEAF = SimpleNamespace(id=LEAF_ID, name=SimpleNamespace(value="leaf-01"))


async def test_index_is_position_in_ports_sorted_by_name() -> None:
    """Index 3 is the third port in interface order, not in the order the client returned them."""
    ports = [_port("Ethernet10"), _port("Ethernet2"), _port("Ethernet1"), _port("Ethernet3")]
    generator, client = _generator(ports, drawn_index=3)
    candidates = [_port("Ethernet1"), _port("Ethernet2"), _port("Ethernet3"), _port("Ethernet10")]

    port = await generator._claim_port(LEAF, candidates, "host-1", "eth0", NIC_ID)

    assert port is not None
    assert port.name.value == "Ethernet3"
    assert [candidate.name.value for candidate in candidates] == ["Ethernet1", "Ethernet2", "Ethernet10"]
    client.create.assert_awaited_once_with(
        kind=DcimPortAllocation,
        branch="add-host",
        data={"device": LEAF_ID, "host_interface": NIC_ID},
    )


async def test_existing_allocation_is_reused() -> None:
    """A NIC that already holds a number on the leaf does not draw another one."""
    ports = [_port("Ethernet1"), _port("Ethernet2")]
    generator, client = _generator(ports, existing=[_allocation(2)])
    candidates = [_port("Ethernet1"), _port("Ethernet2")]

    port = await generator._claim_port(LEAF, candidates, "host-1", "eth0", NIC_ID)

    assert port is not None
    assert port.name.value == "Ethernet2"
    client.create.assert_not_awaited()


async def test_port_cabled_without_allocation_skips_the_leaf() -> None:
    """A drawn port that already has a cable empties the leaf's candidates instead of drawing again."""
    ports = [_port("Ethernet1"), _port("Ethernet2")]
    generator, client = _generator(ports, drawn_index=1)
    candidates = [_port("Ethernet2")]

    port = await generator._claim_port(LEAF, candidates, "host-1", "eth0", NIC_ID)

    assert port is None
    assert candidates == []
    client.create.assert_awaited_once()


async def test_index_past_the_last_port_skips_the_leaf() -> None:
    """A leaf with fewer customer ports than the pool's range cannot give the higher numbers."""
    ports = [_port("Ethernet1"), _port("Ethernet2")]
    generator, client = _generator(ports, drawn_index=3)
    candidates = [_port("Ethernet1"), _port("Ethernet2")]

    port = await generator._claim_port(LEAF, candidates, "host-1", "eth0", NIC_ID)

    assert port is None
    assert candidates == []


async def test_retained_allocation_is_saved_again() -> None:
    """An already-cabled NIC's allocation is re-saved, so Infrahub keeps it and the number stays held."""
    allocation = _allocation(1)
    generator, _ = _generator([], existing=[allocation])

    await generator._retain_port_allocation(NIC_ID)

    allocation.save.assert_awaited_once_with(allow_upsert=True)
