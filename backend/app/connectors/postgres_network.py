"""Destination validation and connection-local TCP pinning for PostgreSQL."""

from __future__ import annotations

import asyncio
import re
import socket
from collections.abc import Callable
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address, ip_network
from typing import Any, cast

from app.net.egress import is_blocked_ip

type IPAddress = IPv4Address | IPv6Address
type IPNetwork = IPv4Network | IPv6Network

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PRIVATE = tuple(map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")))
_PLATFORM = tuple(map(ip_network, ("168.63.129.16/32", "fd00:ec2::254/128")))
_MAX_ADDRESSES = 32


class PostgresEgressDenied(Exception):
    """A PostgreSQL endpoint could not be safely verified."""


def _denied() -> PostgresEgressDenied:
    return PostgresEgressDenied("Database destination unavailable.")


def approved_hostname(value: str) -> str:
    hostname = value.lower().removesuffix(".")
    labels = hostname.split(".")
    if (
        len(hostname) > 253
        or len(labels) < 2
        or not labels[-1][0:1].isalpha()
        or any(_LABEL.fullmatch(label) is None for label in labels)
    ):
        raise ValueError("A fully qualified database hostname is required.")
    return hostname


def _normalized(address: IPAddress) -> IPAddress:
    if isinstance(address, IPv6Address):
        if address.scope_id is not None:
            raise ValueError("Scoped database address.")
        if address.ipv4_mapped is not None:
            return address.ipv4_mapped
    return address


def _inside(address: IPAddress, networks: tuple[IPNetwork, ...]) -> bool:
    return any(address in network for network in networks)


async def _addresses(hostname: str, port: int) -> tuple[str, ...]:
    info = await asyncio.get_running_loop().getaddrinfo(
        hostname + ".",
        port,
        family=socket.AF_UNSPEC,
        type=socket.SOCK_STREAM,
        proto=socket.IPPROTO_TCP,
    )
    if any(item[0] not in {socket.AF_INET, socket.AF_INET6} for item in info):
        raise _denied()
    return tuple(str(item[4][0]) for item in info)


@dataclass(frozen=True, slots=True)
class PinnedDestination:
    hostname: str
    port: int
    address: IPAddress


@dataclass(frozen=True, slots=True)
class PostgresNetwork:
    hostname: str
    port: int
    address: IPAddress
    allow: tuple[IPNetwork, ...]
    deny: tuple[IPNetwork, ...]
    allow_private: bool = False

    async def pin(self) -> PinnedDestination:
        try:
            host = approved_hostname(self.hostname)
            proposed = await _addresses(host, self.port)
            if not 1 <= len(proposed) <= _MAX_ADDRESSES:
                raise _denied()
            addresses = {_normalized(ip_address(item)) for item in proposed}
            selected = _normalized(self.address)
        except (OSError, ValueError):
            raise _denied() from None
        if selected not in addresses or any(not self._permits(address) for address in addresses):
            raise _denied()
        return PinnedDestination(host, self.port, selected)

    def _permits(self, address: IPAddress) -> bool:
        private = self.allow_private and _inside(address, _PRIVATE)
        return (
            _inside(address, self.allow)
            and not _inside(address, (*self.deny, *_PLATFORM))
            and (private or not is_blocked_ip(address))
        )


class PinnedPostgresLoop:
    """Delegate asyncpg's event-loop operations and pin each socket it opens.

    asyncpg's SSL upgrade keeps its original hostname as server_hostname.
    A cancellation connection uses the same pinned endpoint as its owning read.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, destination: PinnedDestination) -> None:
        self._loop = loop
        self._destination = destination

    def __getattr__(self, name: str) -> Any:
        return getattr(self._loop, name)

    async def create_connection(
        self,
        factory: Callable[[], asyncio.BaseProtocol],
        host: str,
        port: int,
        **options: Any,
    ) -> tuple[asyncio.BaseTransport, asyncio.BaseProtocol]:
        approved = self._destination
        if (host, port) != (approved.hostname, approved.port) or options.get("sock") is not None:
            raise _denied()
        if options.get("ssl"):
            options["server_hostname"] = approved.hostname
        return await self._loop.create_connection(factory, str(approved.address), port, **options)

    def as_event_loop(self) -> asyncio.AbstractEventLoop:
        return cast(asyncio.AbstractEventLoop, self)
