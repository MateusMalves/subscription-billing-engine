from __future__ import annotations

START = "2026-01-01T00:00:00+00:00"


def _setup_active(client, headers, plan_id):
    sub = client.post(
        "/subscriptions",
        headers=headers,
        json={"plan_id": plan_id, "start_at": START},
    ).json()
    invoice = client.post(
        f"/subscriptions/{sub['id']}/invoices/generate",
        headers=headers,
        params={"period_start": START},
    ).json()
    return sub, invoice


def test_billing_run_generates_next_period_invoice(client, customer_and_key, plans):
    _, headers = customer_and_key
    basic, _pro = plans
    sub, invoice = _setup_active(client, headers, basic["id"])
    client.post(
        f"/invoices/{invoice['id']}/payment-attempts",
        headers=headers,
        json={"success": True},
    )

    run = client.post(
        "/billing/run", headers=headers, params={"now": "2026-02-02T00:00:00+00:00"}
    )
    assert run.status_code == 200, run.text
    assert run.json()["invoices_generated"] == 1

    sub_after = client.get(f"/subscriptions/{sub['id']}", headers=headers).json()
    assert sub_after["current_period_start"].startswith("2026-02-01T00:00:00")
    invoices = client.get("/invoices", headers=headers).json()
    assert len(invoices) == 2


def test_billing_run_marks_overdue_and_cancels_after_grace(
    client, customer_and_key, plans
):
    _, headers = customer_and_key
    basic, _pro = plans
    sub, invoice = _setup_active(client, headers, basic["id"])
    # Fail payment on Jan 1; grace is 14 days by default.
    client.post(
        f"/invoices/{invoice['id']}/payment-attempts",
        headers=headers,
        json={"success": False, "attempted_at": START},
    )

    run = client.post(
        "/billing/run", headers=headers, params={"now": "2026-01-20T00:00:00+00:00"}
    )
    assert run.status_code == 200, run.text
    summary = run.json()
    assert summary["invoices_overdue"] == 1
    assert summary["subscriptions_canceled"] == 1

    sub_after = client.get(f"/subscriptions/{sub['id']}", headers=headers).json()
    assert sub_after["status"] == "canceled"
    invoice_after = client.get(f"/invoices/{invoice['id']}", headers=headers).json()
    assert invoice_after["status"] == "uncollectible"


def test_cancel_at_period_end_applies_on_billing_run(client, customer_and_key, plans):
    _, headers = customer_and_key
    basic, _pro = plans
    sub, _invoice = _setup_active(client, headers, basic["id"])

    canceled = client.post(f"/subscriptions/{sub['id']}/cancel", headers=headers).json()
    assert canceled["cancel_at_period_end"] is True
    assert canceled["status"] == "active"

    run = client.post(
        "/billing/run", headers=headers, params={"now": "2026-02-05T00:00:00+00:00"}
    )
    assert run.json()["subscriptions_canceled"] == 1
    sub_after = client.get(f"/subscriptions/{sub['id']}", headers=headers).json()
    assert sub_after["status"] == "canceled"


def test_resume_clears_cancel_at_period_end(client, customer_and_key, plans):
    _, headers = customer_and_key
    basic, _pro = plans
    sub, _invoice = _setup_active(client, headers, basic["id"])
    client.post(f"/subscriptions/{sub['id']}/cancel", headers=headers)
    resumed = client.post(f"/subscriptions/{sub['id']}/resume", headers=headers).json()
    assert resumed["cancel_at_period_end"] is False


def test_billing_cycle_preserves_anchor_day_31(client, customer_and_key, plans):
    _, headers = customer_and_key
    basic, _pro = plans
    sub = client.post(
        "/subscriptions",
        headers=headers,
        json={"plan_id": basic["id"], "start_at": "2026-01-31T00:00:00+00:00"},
    ).json()
    assert sub["billing_anchor_day"] == 31
    assert sub["current_period_end"].startswith("2026-02-28T00:00:00")

    # Advance past February and March in one run: 28 Feb -> 31 Mar ->
    # 30 Apr, never drifting to the 28th.
    run = client.post(
        "/billing/run", headers=headers, params={"now": "2026-04-01T00:00:00+00:00"}
    )
    assert run.status_code == 200, run.text
    assert run.json()["invoices_generated"] == 2

    sub_after = client.get(f"/subscriptions/{sub['id']}", headers=headers).json()
    assert sub_after["current_period_start"].startswith("2026-03-31T00:00:00")
    assert sub_after["current_period_end"].startswith("2026-04-30T00:00:00")

    invoices = client.get("/invoices", headers=headers).json()
    periods = sorted(
        (inv["period_start"][:10], inv["period_end"][:10]) for inv in invoices
    )
    assert periods == [
        ("2026-02-28", "2026-03-31"),
        ("2026-03-31", "2026-04-30"),
    ]
