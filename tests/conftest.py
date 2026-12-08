from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import create_app


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = factory()
    yield session
    session.close()
    Base.metadata.drop_all(engine)


@pytest.fixture()
def client(db_session):
    app = create_app()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def customer_and_key(client):
    resp = client.post(
        "/customers", json={"email": "mateus@example.com", "name": "Mateus"}
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    return data, {"X-API-Key": data["api_key"]}


@pytest.fixture()
def plans(client, customer_and_key):
    _, headers = customer_and_key
    basic = client.post(
        "/plans",
        headers=headers,
        json={
            "code": "basic",
            "name": "Basic",
            "price_cents": 3000,
            "interval_months": 1,
            "tax_rate_bps": 0,
        },
    )
    assert basic.status_code == 201, basic.text
    pro = client.post(
        "/plans",
        headers=headers,
        json={
            "code": "pro",
            "name": "Pro",
            "price_cents": 9000,
            "interval_months": 1,
            "tax_rate_bps": 1000,
        },
    )
    assert pro.status_code == 201, pro.text
    return basic.json(), pro.json()
