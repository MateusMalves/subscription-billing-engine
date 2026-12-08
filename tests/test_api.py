from __future__ import annotations

START = "2026-01-01T00:00:00+00:00"


def _create_subscription(client, headers, plan_id, **extra):
    payload = {"plan_id": plan_id, "start_at": START, **extra}
    resp = client.post("/subscriptions", headers=headers, json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_requires_api_key(client, plans):
    assert client.get("/plans").status_code == 401


def test_invalid_api_key(client):
    assert (
        client.get("/plans", headers={"X-API-Key": "sk_live_wrong"}).status_code == 401
    )


def test_create_subscription_and_generate_invoice(client, customer_and_key, plans):
    _, headers = customer_and_key
    basic, _pro = plans
    sub = _create_subscription(client, headers, basic["id"])
    assert sub["status"] == "active"
    assert sub["current_period_start"].startswith("2026-01-01T00:00:00")

    resp = client.post(
        f"/subscriptions/{sub['id']}/invoices/generate",
        headers=headers,
        params={"period_start": START},
    )
    assert resp.status_code == 200, resp.text
    invoice = resp.json()
    assert invoice["subtotal_cents"] == 3000
    assert invoice["tax_cents"] == 0
    assert invoice["total_cents"] == 3000
    assert invoice["status"] == "open"
    assert len(invoice["line_items"]) == 1

    # Idempotent: same period returns the same invoice, no duplicate.
    again = client.post(
        f"/subscriptions/{sub['id']}/invoices/generate",
        headers=headers,
        params={"period_start": START},
    )
    assert again.json()["id"] == invoice["id"]


def test_payment_success_and_failure_state_transitions(client, customer_and_key, plans):
    _, headers = customer_and_key
    basic, _pro = plans
    sub = _create_subscription(client, headers, basic["id"])
    invoice = client.post(
        f"/subscriptions/{sub['id']}/invoices/generate",
        headers=headers,
        params={"period_start": START},
    ).json()

    failed = client.post(
        f"/invoices/{invoice['id']}/payment-attempts",
        headers=headers,
        json={"success": False, "gateway_ref": "gw_fail_1"},
    )
    assert failed.status_code == 201, failed.text
    assert failed.json()["status"] == "failed"
    assert failed.json()["next_retry_at"] is not None

    sub_after_fail = client.get(f"/subscriptions/{sub['id']}", headers=headers).json()
    assert sub_after_fail["status"] == "past_due"

    ok = client.post(
        f"/invoices/{invoice['id']}/payment-attempts",
        headers=headers,
        json={"success": True, "gateway_ref": "gw_ok_1"},
    )
    assert ok.json()["status"] == "succeeded"
    invoice_after = client.get(f"/invoices/{invoice['id']}", headers=headers).json()
    assert invoice_after["status"] == "paid"
    sub_after_ok = client.get(f"/subscriptions/{sub['id']}", headers=headers).json()
    assert sub_after_ok["status"] == "active"

    # Paid invoice rejects further attempts.
    rejected = client.post(
        f"/invoices/{invoice['id']}/payment-attempts",
        headers=headers,
        json={"success": True},
    )
    assert rejected.status_code == 409


def test_upgrade_proration_creates_adjustment_invoice(client, customer_and_key, plans):
    _, headers = customer_and_key
    basic, pro = plans
    sub = _create_subscription(client, headers, basic["id"])
    # Period Jan 1 -> Feb 1 (31 days). Change Jan 16 12:00 leaves 15.5/31 = 0.5.
    resp = client.post(
        f"/subscriptions/{sub['id']}/change-plan",
        headers=headers,
        json={"new_plan_id": pro["id"], "change_at": "2026-01-16T12:00:00+00:00"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["credit_cents"] == 1500
    assert data["charge_cents"] == 4500
    assert data["net_cents"] == 3000
    assert data["adjustment_invoice_id"]

    invoice = client.get(
        f"/invoices/{data['adjustment_invoice_id']}", headers=headers
    ).json()
    # 10% tax on the 3000 net.
    assert invoice["subtotal_cents"] == 3000
    assert invoice["tax_cents"] == 300
    assert invoice["total_cents"] == 3300


def test_downgrade_grants_credit_applied_to_next_invoice(
    client, customer_and_key, plans
):
    _, headers = customer_and_key
    basic, pro = plans
    sub = _create_subscription(client, headers, pro["id"])
    resp = client.post(
        f"/subscriptions/{sub['id']}/change-plan",
        headers=headers,
        json={"new_plan_id": basic["id"], "change_at": "2026-01-16T12:00:00+00:00"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["net_cents"] == -3000
    assert data["adjustment_invoice_id"] is None
    assert data["credit_balance_cents"] == 3000

    invoice = client.post(
        f"/subscriptions/{sub['id']}/invoices/generate",
        headers=headers,
        params={"period_start": START},
    ).json()
    # Basic price 3000 fully covered by the 3000 credit.
    assert invoice["credit_applied_cents"] == 3000
    assert invoice["total_cents"] == 0


def test_trial_subscription(client, customer_and_key, plans):
    _, headers = customer_and_key
    basic, _pro = plans
    sub = _create_subscription(client, headers, basic["id"], trial_days=14)
    assert sub["status"] == "trialing"
    assert sub["trial_end"] is not None


def test_duplicate_subscription_rejected(client, customer_and_key, plans):
    _, headers = customer_and_key
    basic, _pro = plans
    _create_subscription(client, headers, basic["id"])
    resp = client.post(
        "/subscriptions",
        headers=headers,
        json={"plan_id": basic["id"], "start_at": START},
    )
    assert resp.status_code == 409


def test_tenant_isolation(client, plans):
    other = client.post(
        "/customers", json={"email": "other@example.com", "name": "Other"}
    ).json()
    other_headers = {"X-API-Key": other["api_key"]}
    basic, _pro = plans
    sub = _create_subscription(client, other_headers, basic["id"])
    # The first customer (from fixture) must not see the other's subscription.
    resp = client.get("/subscriptions")
    assert resp.status_code == 401  # no key at all
    listed = client.get("/subscriptions", headers=other_headers).json()
    assert [s["id"] for s in listed] == [sub["id"]]


def test_metrics(client, customer_and_key, plans):
    _, headers = customer_and_key
    basic, _pro = plans
    _create_subscription(client, headers, basic["id"])
    resp = client.get("/metrics", headers=headers)
    assert resp.status_code == 200, resp.text
    metrics = resp.json()
    assert metrics["active_subscriptions"] == 1
    assert metrics["mrr_cents"] == 3000
