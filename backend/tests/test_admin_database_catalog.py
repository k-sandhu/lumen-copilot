"""Service integration for the revisioned and tenant-scoped catalog."""

from dataclasses import replace
from decimal import Decimal
from uuid import uuid4

import pytest

from app.auth.principal import Principal
from app.connectors.postgres_sql import compile_query
from app.core.config import get_settings
from app.core.errors import AppError
from app.db.database_catalog import DatabaseCatalogRepository
from app.db.repositories import (
    AuditEventRepository,
    GroupRepository,
    TenantRepository,
    UserRepository,
)
from app.domain.direct_query import QueryRejected, parse_query
from app.domain.entities import Role, SecretKind
from app.services.audit import AuditSink
from app.services.secrets_service import build_secrets_service
from tests import test_saved_searches_api as fixtures
from tests._audit_helpers import denial_context
from tests.test_direct_postgres_service import target

sessionmaker = fixtures.sessionmaker
CONNECTION = {
    "host": "warehouse.example.test",
    "port": 5432,
    "database": "reporting",
    "tls_mode": "verify-full",
}
FIELDS = {
    "discoverable": True,
    "selectable": True,
    "filterable": False,
    "groupable": False,
    "sortable": False,
    "model_visible": False,
    "export_policy": "deny",
}


def test_catalog_projection_and_explicit_order_respect_independent_field_operations():
    prototype = target().views[0].view()
    original = prototype.columns[0]
    view = replace(
        prototype,
        columns=(
            replace(original, selectable=False, filterable=True, groupable=False, orderable=False),
        ),
    )
    bindings = {
        "allowed_columns": frozenset({original.alias}),
        "parameters": {},
        "tenant_value": "tenant",
        "principal_value": "reader",
        "limit": 5,
        "offset": 0,
    }
    with pytest.raises(QueryRejected) as denied:
        compile_query(parse_query(f"SELECT {original.alias} FROM {view.alias}"), view, **bindings)
    assert denied.value.reason == "column_scope"
    field = replace(view.columns[0], selectable=True, groupable=True)
    view = replace(view, columns=(field,))
    grouped = f"SELECT {original.alias} FROM {view.alias} GROUP BY {original.alias}"
    assert "GROUP BY" in compile_query(parse_query(grouped), view, **bindings).sql
    with pytest.raises(QueryRejected):
        compile_query(parse_query(grouped + f" ORDER BY {original.alias}"), view, **bindings)


@pytest.mark.parametrize("policy_changed", (False, True), ids=("runtime", "policy-revalidation"))
async def test_catalog_uses_fresh_actor_and_exact_credential_then_curates(
    sessionmaker, monkeypatch, durable_audit_ledger, policy_changed
):
    from app.connectors.postgres import PostgresConnector, RowPage
    from app.core.database_catalog_settings import DatabaseCatalogPolicy
    from app.services.admin_catalog import AdminCatalog, build_admin_catalog
    from app.services.database_catalog_policy import CatalogContents
    from app.services.database_catalog_runtime import CatalogRuntime
    from app.services.database_workspace import DatabaseWorkspace

    settings = get_settings()
    async with sessionmaker() as db:
        tenant = (await TenantRepository(db).create(name="Catalog test")).id
        other = (await TenantRepository(db).create(name="Other catalog")).id
        owner = await UserRepository(db, tenant).create(
            email="catalog-admin@example.test", password_hash="unused", roles=[Role.ADMIN]
        )
        reader = await UserRepository(db, tenant).create(
            email="catalog-reader@example.test", password_hash="unused", roles=[Role.MEMBER]
        )
        foreign = await UserRepository(db, other).create(
            email="outside@example.test", password_hash="unused", roles=[Role.ADMIN]
        )
        groups = GroupRepository(db, tenant)
        group = await groups.create(name="Catalog readers", created_by=owner.id)
        await groups.add_member(group_id=group.id, user_id=reader.id, added_by=owner.id)
        audit = AuditSink(AuditEventRepository(db, tenant))
        vault = build_secrets_service(
            db,
            settings=settings,
            tenant_id=tenant,
            owner_id=owner.id,
            roles=(Role.ADMIN,),
            audit=audit,
            request_id="fixture",
            source_ip="127.0.0.1",
        )
        password = "synthetic-postgres-fixture-password"
        secret = await vault.store_secret(
            name="Fixture credential",
            kind=SecretKind.POSTGRES_READ,
            plaintext=password,
            include_hint=False,
        )
        view = target().views[0]
        configured = DatabaseCatalogPolicy.model_validate(
            {
                "policy_alias": "warehouse",
                "label": "Warehouse",
                "tenant_id": tenant,
                "generation": 1,
                "host": CONNECTION["host"],
                "port": 5432,
                "database": "reporting",
                "role": "catalog_reader",
                "secret_ref": secret.id,
                "pinned_ip": "93.184.216.34",
                "allow_networks": ["93.184.216.0/24"],
                "deny_networks": ["10.0.0.0/8"],
                "source_principals": {reader.id: "reader-fixture"},
                "views": [
                    {
                        **view.model_dump(by_alias=True, exclude={"grants"}),
                        "columns": [
                            {
                                **view.columns[0].model_dump(exclude_none=True),
                                "physical": "private_amount_column",
                                "filterable": True,
                            }
                        ],
                    }
                ],
            }
        )
        settings = settings.model_copy(update={"database_catalog_policies": (configured,)})
        await db.commit()

        captured = []

        async def probe(self, policy, plaintext):
            captured.append(policy.policy_alias)
            assert plaintext == password
            return "a" * 64

        monkeypatch.setattr(AdminCatalog, "_probe", probe)

        def service(user, roles=None):
            return build_admin_catalog(
                principal=Principal(
                    user_id=user.id, tenant_id=user.tenant_id, roles=roles or tuple(user.roles)
                ),
                settings=settings,
                session=db,
                audit=AuditSink(AuditEventRepository(db, user.tenant_id)),
                denials=denial_context(
                    durable_audit_ledger,
                    db,
                    user.tenant_id,
                    user.id,
                    request_id="fixture",
                    source_ip="127.0.0.1",
                ),
            )

        admin = service(owner)
        forged = service(reader, (Role.ADMIN,))
        with pytest.raises(AppError) as refused:
            await forged.list_policies()
        assert refused.value.status == 403
        with pytest.raises(AppError) as unknown:
            await admin.create_source(
                name="Synthetic",
                policy_alias="warehouse",
                connection=CONNECTION,
                secret_ref=uuid4(),
            )
        assert unknown.value.status == 404 and captured == []
        new = await admin.create_source(
            name="Synthetic",
            policy_alias="warehouse",
            connection=CONNECTION,
            secret_ref=secret.id,
        )
        row = new["source"]
        source = row["id"]
        assert row["state"] == "ready" and not row["query_available"]
        with pytest.raises(AppError) as crossed:
            await service(foreign).get_source(source)
        assert crossed.value.status == 404

        checked = await admin.validate_source(source, row["revision"])
        assert checked["source"]["state"] == "validated"
        assert not checked["source"]["query_available"]
        assert captured == ["warehouse"]
        [approved] = checked["views"]
        [column] = approved["columns"]
        alias = column["alias"]
        revision = checked["source"]["revision"]
        with pytest.raises(AppError) as stale:
            await admin.disable_source(source, row["revision"])
        assert stale.value.status == 409
        with pytest.raises(AppError) as expansion:
            await admin.curate_view(
                source,
                approved["alias"],
                revision,
                "Excess privilege",
                [
                    {
                        "alias": alias,
                        "description": "Forbidden",
                        "policy": {
                            **FIELDS,
                            "export_policy": "allow",
                        },
                    }
                ],
                [],
            )
        assert expansion.value.status == 422
        curated = await admin.curate_view(
            source,
            approved["alias"],
            revision,
            "Synthetic approved view",
            [
                {
                    "alias": alias,
                    "description": "Approved field",
                    "unit": None,
                    "currency": None,
                    "policy": {**FIELDS, "filterable": True},
                }
            ],
            [{"kind": "group", "subject_id": group.id, "columns": [alias]}],
        )
        statement = (
            f"SELECT {alias} FROM {approved['alias']} "
            f"WHERE {alias} >= :private_input AND {alias} != :private_input"
        )
        example = await admin.verify_example(
            source,
            approved["alias"],
            curated["source"]["revision"],
            "Show the first field",
            statement,
            {"private_input": "28765.1439"},
        )
        [receipt] = example["views"][0]["examples"]
        assert set(receipt) == {"id", "question", "verified_at", "status"}
        assert receipt["status"] == "verified"
        catalog = DatabaseCatalogRepository(db, tenant)
        stored = await catalog.get(source)
        assert stored is not None
        contents = CatalogContents.model_validate(stored.catalog)
        [saved_example] = contents.views[approved["alias"]].examples
        assert saved_example.template.parameter_types == {"p1": ("decimal",)}
        assert [item.parameter for item in saved_example.template.query.predicates] == ["p1", "p1"]
        compiled = compile_query(
            saved_example.template.query,
            configured.views[0].view(),
            allowed_columns=frozenset({alias}),
            parameters={"p1": "11.00"},
            tenant_value="fixture-tenant",
            principal_value="fixture-reader",
            limit=1,
            offset=0,
        )
        assert compiled.values[2:4] == (Decimal("11.00"), Decimal("11.00"))
        for private in (statement, "private_amount_column", "private_input", "28765.1439"):
            assert private not in repr(stored.catalog)

        if policy_changed:

            async def reserve_after_cooldown(self, source_id, revision):
                return True

            monkeypatch.setattr(DatabaseCatalogRepository, "reserve_probe", reserve_after_cooldown)
            settings = settings.model_copy(
                update={
                    "database_catalog_policies": (configured.model_copy(update={"generation": 2}),)
                }
            )
            next_admin = service(owner)
            drifted = await next_admin.get_source(source)
            assert drifted["source"]["state"] == "drifted"
            revalidated = await next_admin.validate_source(source, example["source"]["revision"])
            assert revalidated["source"]["state"] == "validated"
            assert revalidated["views"][0]["examples"][0]["status"] == "stale"
            reverified = await next_admin.verify_example(
                source,
                approved["alias"],
                revalidated["source"]["revision"],
                "Show the first field",
                statement,
                {"private_input": "12.0001"},
            )
            assert [item["status"] for item in reverified["views"][0]["examples"]] == [
                "stale",
                "verified",
            ]
            return

        reader_principal = Principal(user_id=reader.id, tenant_id=tenant, roles=(Role.MEMBER,))
        disabled_reader = CatalogRuntime(
            principal=reader_principal,
            settings=settings,
            session=db,
            audit=audit,
            request_id="fixture",
            source_ip="127.0.0.1",
        )
        assert await disabled_reader.find("warehouse") is None
        active_settings = settings.model_copy(
            update={
                "database_catalog_policies": (
                    configured.model_copy(update={"activate_queries": True}),
                )
            }
        )
        active_reader = CatalogRuntime(
            principal=reader_principal,
            settings=active_settings,
            session=db,
            audit=audit,
            request_id="fixture",
            source_ip="127.0.0.1",
        )
        snapshot = await active_reader.find("warehouse")
        assert snapshot is not None and password not in repr(snapshot)
        assert snapshot.password.get_secret_value() != password
        runtime = await active_reader.read_target(snapshot)
        assert runtime.password.get_secret_value() == password
        workspace = DatabaseWorkspace(
            principal=reader_principal,
            session=db,
            settings=active_settings,
            audit=audit,
            request_id="fixture",
            source_ip="127.0.0.1",
        )
        sources = await workspace.catalog()
        assert [item.alias for item in sources] == ["warehouse"]
        assert [column.alias for column in sources[0].views[0].columns] == [alias]

        async def read(self, **payload):
            assert payload["target"].password.get_secret_value() == password
            assert payload["target"].managed_catalog is not None
            return RowPage((("approved fixture row",),), has_more=True)

        monkeypatch.setattr(PostgresConnector, "rows", read)
        request = {
            "connection": "warehouse",
            "view": approved["alias"],
            "statement": f"SELECT {alias} FROM {approved['alias']}",
            "parameters": {},
            "limit": 1,
        }
        page = await workspace.query(**request, cursor=None)
        assert page.rows == (("approved fixture row",),) and page.next_cursor is not None
        changed = await admin.update_source(
            source, example["source"]["revision"], name="Healthy source"
        )
        with pytest.raises(AppError) as prior_page:
            await workspace.query(**request, cursor=page.next_cursor)
        assert prior_page.value.code == "direct_query_invalid_cursor"
        assert await groups.remove_member(group_id=group.id, user_id=reader.id)
        await db.commit()
        assert await workspace.catalog() == ()
        with pytest.raises(AppError) as revoked:
            await workspace.query(**request, cursor=None)
        assert revoked.value.status == 404
        await groups.add_member(group_id=group.id, user_id=reader.id, added_by=owner.id)
        await db.commit()
        assert await workspace.catalog()

        await vault.rotate_secret_value(secret.id, plaintext="synthetic-rotated-password")
        await db.commit()
        assert await active_reader.find("warehouse") is None
        drift = await admin.get_source(source)
        assert drift["source"]["state"] == "drifted"
        assert drift["views"][0]["examples"][0]["status"] == "stale"

        assert await workspace.catalog() == ()
        disabled = await admin.disable_source(source, changed["source"]["revision"])
        assert disabled["source"]["state"] == "disabled"
        assert not disabled["source"]["query_available"]
        for value in (CONNECTION["host"], configured.role, str(secret.id), password):
            assert value not in str(disabled)
