"""ADR-0037 destination checks using synthetic addresses only."""

from ipaddress import ip_address, ip_network
from types import SimpleNamespace

import pytest


def network_policy():
    from app.connectors.postgres_network import PostgresNetwork

    return PostgresNetwork(
        hostname="warehouse.example.test",
        port=5432,
        address=ip_address("93.184.216.34"),
        allow=(ip_network("93.184.216.0/24"),),
        deny=(ip_network("93.184.216.7/32"),),
    )


@pytest.mark.parametrize(
    "answers",
    [
        (),
        ("93.184.216.19",),
        ("93.184.216.34", "::ffff:127.0.0.1"),
        ("93.184.216.34", "93.184.216.7"),
        ("93.184.216.34", "168.63.129.16"),
        ("93.184.216.34", "not-an-address"),
    ],
)
async def test_mixed_or_unverified_dns_is_denied(monkeypatch, answers):
    from app.connectors import postgres_network

    async def resolve(hostname, port):
        assert hostname == "warehouse.example.test" and port == 5432
        return answers

    monkeypatch.setattr(postgres_network, "_addresses", resolve)
    with pytest.raises(postgres_network.PostgresEgressDenied):
        await network_policy().pin()


async def test_pins_an_approved_address_without_changing_tls_name(monkeypatch):
    from app.connectors import postgres_network

    async def resolve(hostname, port):
        return ("93.184.216.19", "::ffff:93.184.216.34")

    monkeypatch.setattr(postgres_network, "_addresses", resolve)
    approved = await network_policy().pin()
    captured = []

    async def dial(factory, host, port, **options):
        captured.append((host, port, options))
        return "transport", "protocol"

    shim = postgres_network.PinnedPostgresLoop(SimpleNamespace(create_connection=dial), approved)
    assert await shim.create_connection(object, "warehouse.example.test", 5432) == (
        "transport",
        "protocol",
    )
    await shim.create_connection(object, "warehouse.example.test", 5432, ssl=True)
    assert captured == [
        ("93.184.216.34", 5432, {}),
        ("93.184.216.34", 5432, {"ssl": True, "server_hostname": "warehouse.example.test"}),
    ]
    with pytest.raises(postgres_network.PostgresEgressDenied):
        await shim.create_connection(object, "unapproved.example.test", 5432)
    assert len(captured) == 2
