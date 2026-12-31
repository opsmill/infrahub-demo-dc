"""Unit tests for how the virtualization cabling generator claims leaf ports.

The port comes from a DcimPortAllocation whose port_index Infrahub draws from a
number pool scoped to the leaf. These tests cover the generator's side of that:
turning the index into a port, reusing a NIC's allocation, recording cables the
pool does not know about, and giving numbers back when a leaf cannot be used.
Whether the pool itself hands out different numbers on different branches is
Infrahub's behaviour, covered by the integration suite.
"""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from infrahub_sdk.exceptions import GraphQLError

from generators.generate_virtualization_cabling import (
    CREATE_PORT_ALLOCATION,
    DELETE_PORT_ALLOCATION,
    PORT_FAR_END_QUERY,
    REASSIGN_PORT_ALLOCATION,
    PortClaim,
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
        draws: list[int | None | Exception] | None = None,
        existing: list[SimpleNamespace] | None = None,
        far_ends: dict[str, dict[str, Any]] | None = None,
        cable_saves: list[Exception | None] | None = None,
        nic_cabled: bool = False,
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
        self.client.create = AsyncMock(side_effect=self.create)
        self.cable_saves = list(cable_saves or [])
        self.nic_cabled = nic_cabled
        self.cables: list[SimpleNamespace] = []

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
            drawn = self.draws.pop(0)
            if isinstance(drawn, Exception):
                raise drawn
            allocation = _allocation(f"allocation-{len(self.created) + 1}", drawn)
            self.created.append(allocation)
            return {"DcimPortAllocationCreate": {"object": {"id": allocation.id}}}
        if name == "far_end":
            port_id = variables["ids"][0]
            # A port not listed has no cable.
            return self.far_ends.get(port_id, {"InterfacePhysical": {"edges": [{"node": {"connector": None}}]}})
        return {}

    async def get(self, kind: Any, id: str, **_: Any) -> SimpleNamespace:
        """Return an allocation created earlier in the test, or the host NIC as read fresh."""
        if kind is InterfacePhysical:
            return SimpleNamespace(
                id=id, connector=SimpleNamespace(id="cable-by-other-run" if self.nic_cabled else None)
            )
        assert kind is DcimPortAllocation
        return next(allocation for allocation in self.created if allocation.id == id)

    async def create(self, kind: Any, data: dict[str, Any], **_: Any) -> SimpleNamespace:
        """Build a cable whose save succeeds or raises, in the order given by `cable_saves`."""
        outcome = self.cable_saves.pop(0) if self.cable_saves else None
        cable = SimpleNamespace(id=f"cable-{len(self.cables) + 1}", data=data, save=AsyncMock(side_effect=outcome))
        self.cables.append(cable)
        return cable

    def called(self, name: str) -> list[dict[str, Any]]:
        """Variables of every raw call named `name`."""
        return [variables for call, variables in self.calls if call == name]


def _generator(fake: FakeInfrahub) -> VirtualizationHostCablingGenerator:
    """Build the generator around the fake client, skipping InfrahubGenerator's constructor.

    _retain_cabling is replaced with a recorder: it re-saves a cable through the SDK's relationship
    managers, which the fake client does not model, and these tests only need to know it was asked.
    """
    generator = VirtualizationHostCablingGenerator.__new__(VirtualizationHostCablingGenerator)
    generator.client = fake.client
    generator.branch = "add-host"
    generator.logger = MagicMock()
    generator._retain_cabling = AsyncMock(return_value=None)  # type: ignore[method-assign]
    return generator


async def _claim(fake: FakeInfrahub, candidates: list[SimpleNamespace], passed_over: set[str] | None = None) -> Any:
    """Run _claim_port for NIC_ID on LEAF."""
    return await _generator(fake)._claim_port(
        LEAF, candidates, "host-1", "eth0", NIC_ID, passed_over if passed_over is not None else set()
    )


async def test_index_is_position_in_ports_sorted_by_name() -> None:
    """Index 3 is the third port in interface order; nothing joins the tracking group before the cable."""
    ports = [_port("Ethernet10"), _port("Ethernet2"), _port("Ethernet1"), _port("Ethernet3")]
    fake = FakeInfrahub(ports, draws=[3])
    candidates = [_port("Ethernet1"), _port("Ethernet2"), _port("Ethernet3"), _port("Ethernet10")]

    claim = await _claim(fake, candidates)

    assert claim.port.name.value == "Ethernet3"
    assert claim.fresh
    assert [candidate.name.value for candidate in candidates] == ["Ethernet1", "Ethernet2", "Ethernet10"]
    assert fake.called("create") == [{"device": "leaf-1", "host_interface": NIC_ID}]
    fake.created[0].save.assert_not_awaited()


async def test_existing_allocation_is_reused() -> None:
    """A NIC that already holds a number on the leaf keeps it instead of drawing another."""
    allocation = _allocation("allocation-earlier", 2)
    fake = FakeInfrahub([_port("Ethernet1"), _port("Ethernet2")], existing=[allocation])
    candidates = [_port("Ethernet1"), _port("Ethernet2")]

    claim = await _claim(fake, candidates)

    assert claim.port.name.value == "Ethernet2"
    assert claim.allocation is allocation
    assert not claim.fresh
    assert fake.called("create") == []


async def test_existing_cable_is_recorded_and_next_port_taken() -> None:
    """A drawn port that already has a cable goes to the NIC on its far end; the next number is used."""
    fake = FakeInfrahub(
        [_port("Ethernet1"), _port("Ethernet2"), _port("Ethernet3")],
        draws=[1, 2],
        far_ends={"port-Ethernet1": _far_end("port-Ethernet1", "nic-of-older-host")},
    )
    candidates = [_port("Ethernet2"), _port("Ethernet3")]

    claim = await _claim(fake, candidates)

    assert claim.port.name.value == "Ethernet2"
    assert claim.allocation.id == "allocation-2"
    assert fake.called("reassign") == [{"id": "allocation-1", "host_interface": "nic-of-older-host"}]
    assert fake.called("delete") == []


async def test_port_taken_by_something_else_is_recorded_against_itself() -> None:
    """A drawn port cabled to something other than a host NIC keeps its number, and the next port is used."""
    fake = FakeInfrahub(
        [_port("Ethernet1"), _port("Ethernet2")],
        draws=[1, 2],
        far_ends={"port-Ethernet1": _far_end("port-Ethernet1", "console-1", typename="DcimConsoleInterface")},
    )
    candidates = [_port("Ethernet2")]

    claim = await _claim(fake, candidates)

    assert claim.port.name.value == "Ethernet2"
    assert fake.called("reassign") == [{"id": "allocation-1", "host_interface": "port-Ethernet1"}]


async def test_free_port_already_tried_gives_the_number_back() -> None:
    """A drawn port with no cable that is no longer a candidate is not recorded against itself."""
    fake = FakeInfrahub([_port("Ethernet1"), _port("Ethernet2")], draws=[1])
    candidates = [_port("Ethernet2")]

    claim = await _claim(fake, candidates)

    assert claim is None
    assert candidates == []
    assert fake.called("delete") == [{"id": "allocation-1"}]
    assert fake.called("reassign") == []


async def test_earlier_allocation_for_a_taken_port_is_passed_over() -> None:
    """An allocation from an earlier run is never deleted or handed on; a fresh number is drawn instead."""
    earlier = _allocation("allocation-earlier", 1)
    fake = FakeInfrahub([_port("Ethernet1"), _port("Ethernet2")], draws=[2], existing=[earlier])
    candidates = [_port("Ethernet2")]
    passed_over: set[str] = set()

    claim = await _claim(fake, candidates, passed_over)

    assert claim.port.name.value == "Ethernet2"
    assert claim.fresh
    assert passed_over == {"allocation-earlier"}
    assert fake.called("delete") == []
    assert fake.called("reassign") == []


async def test_port_already_cabled_to_this_nic_is_reported() -> None:
    """A drawn port whose cable ends on this NIC is reported as already cabled, instead of looping."""
    fake = FakeInfrahub(
        [_port("Ethernet1"), _port("Ethernet2")],
        draws=[1],
        far_ends={"port-Ethernet1": _far_end("port-Ethernet1", NIC_ID)},
    )
    candidates = [_port("Ethernet2")]

    claim = await _claim(fake, candidates)

    assert claim.already_cabled
    assert claim.port.name.value == "Ethernet1"
    assert fake.called("reassign") == []


async def test_exhausted_pool_skips_the_leaf() -> None:
    """When no number can be drawn on the leaf, the leaf is skipped instead of failing the host's run."""
    fake = FakeInfrahub(
        [_port("Ethernet1"), _port("Ethernet2")],
        draws=[GraphQLError(errors=[{"message": "pool exhausted"}])],
    )
    candidates = [_port("Ethernet2")]

    assert await _claim(fake, candidates) is None
    assert candidates == []


async def test_index_past_the_last_port_gives_a_fresh_number_back() -> None:
    """A leaf with fewer customer ports than the drawn number is skipped and the fresh number freed."""
    fake = FakeInfrahub([_port("Ethernet1"), _port("Ethernet2")], draws=[3])
    candidates = [_port("Ethernet1"), _port("Ethernet2")]

    assert await _claim(fake, candidates) is None
    assert candidates == []
    assert fake.called("delete") == [{"id": "allocation-1"}]


async def test_release_deletes_only_a_fresh_allocation() -> None:
    """Releasing a claim deletes an allocation drawn in it, never one from an earlier run."""
    fake = FakeInfrahub([])
    generator = _generator(fake)

    await generator._release_claim(PortClaim(port=None, allocation=_allocation("fresh-1", 1), fresh=True))
    await generator._release_claim(PortClaim(port=None, allocation=_allocation("earlier-1", 2), fresh=False))

    assert fake.called("delete") == [{"id": "fresh-1"}]


async def test_retained_allocation_is_saved_again() -> None:
    """An already-cabled NIC's allocation is re-saved, so Infrahub keeps it and the number stays held."""
    allocation = _allocation("allocation-earlier", 1)
    fake = FakeInfrahub([], existing=[allocation])

    await _generator(fake)._retain_port_allocation(NIC_ID)

    allocation.save.assert_awaited_once_with(allow_upsert=True)


LEAF_2 = SimpleNamespace(id="leaf-2", name=SimpleNamespace(value="leaf-02"))


def _host_nic() -> SimpleNamespace:
    """Build the host NIC _cable_nic writes to."""
    return SimpleNamespace(
        id=NIC_ID,
        status=SimpleNamespace(value="free"),
        description=SimpleNamespace(value=None),
        connector=None,
        save=AsyncMock(),
    )


async def test_failed_cable_releases_the_claim_and_tries_again() -> None:
    """A rejected cable gives its fresh number back; the allocation is kept only for the cable that is saved."""
    fake = FakeInfrahub(
        [_port("Ethernet1"), _port("Ethernet2")],
        draws=[1, 1, 1],
        cable_saves=[GraphQLError(errors=[{"message": "maximum of 1 peer"}]), None],
    )
    nic = _host_nic()
    ranked = [LEAF, LEAF_2]
    free = {LEAF.id: [_port("Ethernet1"), _port("Ethernet2")], LEAF_2.id: [_port("Ethernet1"), _port("Ethernet2")]}

    attached, leaf = await _generator(fake)._cable_nic("host-1", "eth0", 0, nic, ranked, free)

    assert attached
    assert leaf is LEAF_2
    # The first number went back after the rejected cable, the second because its port was already tried.
    assert fake.called("delete") == [{"id": "allocation-1"}, {"id": "allocation-2"}]
    fake.created[0].save.assert_not_awaited()
    fake.created[2].save.assert_awaited_once_with(allow_upsert=True)
    assert nic.connector == "cable-2"
    assert ranked == [LEAF_2]


async def test_nic_cabled_by_an_overlapping_run_stops() -> None:
    """When the cable is rejected because this NIC already has one, the claim is released and the NIC kept."""
    fake = FakeInfrahub(
        [_port("Ethernet1")],
        draws=[1],
        cable_saves=[GraphQLError(errors=[{"message": "maximum of 1 peer"}])],
        nic_cabled=True,
    )
    nic = _host_nic()
    free = {LEAF.id: [_port("Ethernet1")]}
    generator = _generator(fake)

    attached, _ = await generator._cable_nic("host-1", "eth0", 0, nic, [LEAF], free)

    assert attached
    assert fake.called("delete") == [{"id": "allocation-1"}]
    fake.created[0].save.assert_not_awaited()
    assert len(fake.cables) == 1
    # The other run's cable and NIC are saved again, so this run does not delete them.
    generator._retain_cabling.assert_awaited_once_with(NIC_ID, "cable-by-other-run")  # type: ignore[attr-defined]


async def test_nic_already_cabled_to_the_drawn_port_keeps_its_allocation() -> None:
    """A drawn port already cabled to this NIC is kept without cabling again."""
    fake = FakeInfrahub(
        [_port("Ethernet1"), _port("Ethernet2")],
        draws=[1],
        far_ends={"port-Ethernet1": _far_end("port-Ethernet1", NIC_ID)},
    )
    nic = _host_nic()
    free = {LEAF.id: [_port("Ethernet2")]}
    fake.nic_cabled = True
    generator = _generator(fake)

    attached, leaf = await generator._cable_nic("host-1", "eth0", 0, nic, [LEAF], free)

    assert attached
    assert leaf is LEAF
    assert fake.cables == []
    fake.created[0].save.assert_awaited_once_with(allow_upsert=True)
    generator._retain_cabling.assert_awaited_once_with(NIC_ID, "cable-by-other-run")  # type: ignore[attr-defined]


async def test_overlapping_run_on_the_same_port_keeps_the_shared_allocation() -> None:
    """When the overlapping run cabled the claimed port itself, the shared allocation is not deleted."""
    fake = FakeInfrahub(
        [_port("Ethernet1")],
        draws=[1],
        cable_saves=[GraphQLError(errors=[{"message": "maximum of 1 peer"}])],
        nic_cabled=True,
        far_ends={"port-Ethernet1": _far_end("port-Ethernet1", NIC_ID)},
    )
    nic = _host_nic()
    free = {LEAF.id: [_port("Ethernet1")]}
    generator = _generator(fake)

    attached, leaf = await generator._cable_nic("host-1", "eth0", 0, nic, [LEAF], free)

    assert attached
    assert leaf is LEAF
    assert fake.called("delete") == []
    generator._retain_cabling.assert_awaited_once_with(NIC_ID, "cable-by-other-run")  # type: ignore[attr-defined]
