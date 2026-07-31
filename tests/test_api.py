"""API tests for ExpenseFlow, driven through FastAPI's ``TestClient``.

Each test runs against a **fresh temporary SQLite database**: the ``client``
fixture builds a throwaway engine on a ``tmp_path`` file, creates the schema,
and overrides the ``get_db`` dependency so no test ever touches the real
``expenseflow.db``. FX is not exercised here (see module note at the bottom).

Covered (all behaviour is specified in ``docs/ARCHITECTURE.md`` §2 / §4):

* submit returns 201 ``pending`` with an ``id``
* listing filters by ``status``
* GET on an unknown id is 404
* approve flips ``pending -> approved`` and stamps ``decided_at``
* approving an already-approved expense is 409 (§4B, terminal state machine)
* FX unavailable at submit is 503 and writes no row (§A, monkeypatched)
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app import routes
from app.db import Base, get_db
from app.fx import FXUnavailable
from app.main import app


@pytest.fixture(autouse=True)
def stub_fx(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make FX succeed deterministically so create-path tests never hit the network.

    Replaces ``app.routes.get_rate`` with a fixed 1.0 rate (base amount equals the
    submitted amount). The FX-failure test overrides this within its own body.
    """
    monkeypatch.setattr(
        routes, "get_rate", lambda currency: (1_000_000, "2026-01-01T00:00:00+00:00")
    )


@pytest.fixture
def client(tmp_path) -> Iterator[TestClient]:
    """Yield a ``TestClient`` bound to a fresh, isolated SQLite file DB.

    A new engine is created per test on ``tmp_path`` (so tests never share
    state), the schema is created explicitly, and ``get_db`` is overridden to
    hand out sessions on that engine. The override is removed and the engine
    disposed on teardown. ``TestClient(app)`` is used *without* the context
    manager on purpose: that skips the app lifespan (which would create tables
    in the real ``expenseflow.db``) — we own table creation here.
    """
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}",
        connect_args={"check_same_thread": False},
        future=True,
    )
    # Importing models registers the mapped classes on Base.metadata before
    # create_all runs (same pattern as app.db.init_db).
    from app import models  # noqa: F401

    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False, future=True
    )

    def override_get_db() -> Iterator[Session]:
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def _payload(**overrides: object) -> dict[str, object]:
    """A valid ``POST /expenses`` body, with per-test field overrides."""
    body: dict[str, object] = {
        "description": "Taxi to airport",
        "amount_minor": 4500,
        "currency": "USD",
    }
    body.update(overrides)
    return body


def test_create_returns_pending_with_id(client: TestClient) -> None:
    """Submitting a valid expense returns 201 with an int id and status pending."""
    resp = client.post("/expenses", json=_payload())

    assert resp.status_code == 201
    body = resp.json()
    assert isinstance(body["id"], int)
    assert body["status"] == "pending"
    assert body["decided_at"] is None


def test_list_filters_by_status(client: TestClient) -> None:
    """``GET /expenses?status=`` returns only expenses in that status."""
    pending = client.post("/expenses", json=_payload(description="stays pending")).json()
    approved = client.post("/expenses", json=_payload(description="gets approved")).json()
    assert client.post(f"/expenses/{approved['id']}/approve").status_code == 200

    only_pending = client.get("/expenses", params={"status": "pending"}).json()
    only_approved = client.get("/expenses", params={"status": "approved"}).json()

    assert [e["id"] for e in only_pending] == [pending["id"]]
    assert [e["id"] for e in only_approved] == [approved["id"]]


def test_get_missing_id_is_404(client: TestClient) -> None:
    """Fetching an id that does not exist yields 404."""
    resp = client.get("/expenses/999999")

    assert resp.status_code == 404


def test_approve_flips_status(client: TestClient) -> None:
    """Approving a pending expense returns 200, status approved, decided_at set."""
    created = client.post("/expenses", json=_payload()).json()

    resp = client.post(f"/expenses/{created['id']}/approve")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "approved"
    assert body["decided_at"] is not None


def test_approving_already_approved_is_conflict(client: TestClient) -> None:
    """A second approve on a terminal expense is 409 (ARCHITECTURE.md §4B)."""
    created = client.post("/expenses", json=_payload()).json()
    assert client.post(f"/expenses/{created['id']}/approve").status_code == 200

    second = client.post(f"/expenses/{created['id']}/approve")

    assert second.status_code == 409


def test_fx_unavailable_returns_503_and_writes_no_row(client: TestClient) -> None:
    """When FX cannot be fetched, submit is 503 and no row is persisted (§A).

    ARCHITECTURE.md §A: conversion is part of the write and ``amount_base_minor``
    is NOT NULL, so an FX failure must fail the whole request rather than store a
    half-converted row. We monkeypatch ``get_rate`` to raise ``FXUnavailable``.
    """
    def _boom(currency: str) -> tuple[int, str]:
        raise FXUnavailable("rate API unreachable")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(routes, "get_rate", _boom)
        resp = client.post("/expenses", json=_payload(currency="USD"))

    assert resp.status_code == 503
    assert client.get("/expenses").json() == []  # nothing was written


# ---------------------------------------------------------------------------
# NOT COVERED — "write without X-API-Key -> 401": there is no API-key auth in
# app/ or in docs/ARCHITECTURE.md, so it cannot be tested without adding an auth
# layer that isn't in the brief. Omitted by decision (see chat).
# ---------------------------------------------------------------------------
