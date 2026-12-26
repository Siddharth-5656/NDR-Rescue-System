import importlib
import json

from fastapi.testclient import TestClient


def make_client(tmp_path, monkeypatch, eval_enabled="true"):
    import app.main as module
    monkeypatch.setattr(module, "DB_PATH", tmp_path / "test.sqlite3")
    monkeypatch.setattr(module, "EVAL_ENABLED", eval_enabled == "true")
    module.initialize()
    with module.connect() as db:
        fixtures = [
            ("TEST-AWB-001", "Test Customer", "[masked]", "Mumbai", "hinglish", "Customer unreachable", "ndr", 1200, "400001", "Sample Brand"),
            ("TEST-AWB-002", "Test Recipient", "[masked]", "Chennai", "tamil", "Address incomplete", "ndr", 1500, "600001", "Other Brand"),
        ]
        for item in fixtures:
            db.execute("INSERT OR IGNORE INTO shipments(awb,customer,phone,city,language,reason,status,cod_amount,pincode,brand,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (*item, module.now(), module.now()))
            module.timeline(db, item[0], "ndr", f"Test fixture NDR: {item[5]}")
    return TestClient(module.app), module


def test_demo_seed_uses_bundled_dataset(tmp_path, monkeypatch):
    import app.main as module
    monkeypatch.setattr(module, "DB_PATH", tmp_path / "demo.sqlite3")
    module.initialize()
    assert module.seed_demo_shipments() == 2000
    with module.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM shipments").fetchone()[0] == 2000
        assert db.execute("SELECT COUNT(*) FROM shipments WHERE awb LIKE 'DLVSAMPLE%'").fetchone()[0] == 2000
        assert db.execute("SELECT COUNT(*) FROM shipments WHERE instr(brand, '[DEMO]') = 1").fetchone()[0] == 2000
        assert db.execute(
            "SELECT COUNT(*) FROM timeline WHERE details LIKE '%dataset/ndr_events.jsonl%'"
        ).fetchone()[0] == 2000


def test_dashboard_lists_persisted_shipments(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    response = client.get("/api/shipments")
    assert response.status_code == 200
    assert len(response.json()["items"]) == 2
    assert response.json()["metrics"]["total"] == 2


def test_fresh_runtime_database_does_not_invent_shipments_or_cases(tmp_path, monkeypatch):
    import app.main as module
    monkeypatch.setattr(module, "DB_PATH", tmp_path / "empty.sqlite3")
    module.initialize()
    client = TestClient(module.app)
    assert client.get("/api/shipments").json()["metrics"]["total"] == 0
    assert client.get("/api/interventions").json() == {"items": [], "count": 0}


def test_slot_outcome_updates_status_and_timeline(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "TMS_MODE", "remote")
    monkeypatch.setenv("TMS_API_KEY", "test-key")
    monkeypatch.setattr(module.TMSClient, "write_outcome", lambda *args, **kwargs: {"accepted": True})
    start = client.post("/api/conversations", json={"awb": "TEST-AWB-001"})
    assert start.status_code == 200
    cid = start.json()["conversation_id"]
    reply = client.post(f"/api/conversations/{cid}/messages", json={"text": "Tomorrow evening please"})
    assert reply.status_code == 200
    assert "confirm" in reply.json()["messages"][0]["text"].lower()
    with module.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM write_ledger").fetchone()[0] == 0
    confirmed = client.post(f"/api/conversations/{cid}/messages", json={"text": "Yes"})
    assert confirmed.status_code == 200
    detail = client.get("/api/shipments/TEST-AWB-001").json()
    assert detail["status"] == "reattempt_scheduled"
    assert any(event["kind"] == "slot" for event in detail["timeline"])


def test_local_mode_never_claims_tms_action_succeeded(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    response = client.post(f"/api/conversations/{started['conversation_id']}/messages", json={"text": "Tomorrow evening"})
    assert "confirm" in response.json()["messages"][0]["text"].lower()
    response = client.post(f"/api/conversations/{started['conversation_id']}/messages", json={"text": "yes"})
    detail = client.get("/api/shipments/TEST-AWB-001").json()
    assert detail["status"] == "action_pending_tms"
    assert "confirmation" in response.json()["messages"][0]["text"].lower()
    assert client.get("/api/interventions").json()["count"] == 1


def test_serviceable_address_is_confirmed_before_remote_write(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    catalog = tmp_path / "serviceability.csv"
    catalog.write_text("pincode,serviceable\n400001,true\n", encoding="utf-8")
    monkeypatch.setenv("PINCODE_SERVICEABILITY_FILE", str(catalog))
    monkeypatch.setattr(module, "TMS_MODE", "remote")
    monkeypatch.setenv("TMS_API_KEY", "test-key")
    writes = {"count": 0}
    monkeypatch.setattr(module.TMSClient, "write_outcome", lambda *args, **kwargs: writes.__setitem__("count", writes["count"] + 1))
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    cid = started["conversation_id"]
    first = client.post(f"/api/conversations/{cid}/messages", json={"text": "Flat 1, Main Road, near SBI ATM, Mumbai 400001"})
    assert "confirm" in first.json()["messages"][0]["text"].lower()
    assert writes["count"] == 0
    client.post(f"/api/conversations/{cid}/messages", json={"text": "YES"})
    assert writes["count"] == 1
    assert client.get("/api/shipments/TEST-AWB-001").json()["status"] == "address_update_pending"


def test_stop_closes_and_blocks_more_automation(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    start = client.post("/api/conversations", json={"awb": "TEST-AWB-002"})
    cid = start.json()["conversation_id"]
    response = client.post(f"/api/conversations/{cid}/messages", json={"text": "STOP"})
    assert response.status_code == 200
    assert response.json()["messages"][0]["text"]
    assert client.get("/api/shipments/TEST-AWB-002").json()["opted_out"] is True
    assert client.post("/api/conversations", json={"awb": "TEST-AWB-002"}).status_code == 409


def test_tamil_action_is_confirmed_in_tamil_before_write(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "TMS_MODE", "remote")
    monkeypatch.setenv("TMS_API_KEY", "configured")
    calls = []
    monkeypatch.setattr(module.TMSClient, "write_outcome", lambda *args, **kwargs: calls.append(args))
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-002"}).json()
    cid = started["conversation_id"]
    proposed = client.post(f"/api/conversations/{cid}/messages", json={"text": "நாளை மாலை"}).json()["messages"][0]["text"]
    assert "உறுதிப்படுத்தவும்" in proposed
    assert calls == []
    confirmed = client.post(f"/api/conversations/{cid}/messages", json={"text": "ஆம்"}).json()["messages"][0]["text"]
    assert "நன்றி" in confirmed
    assert len(calls) == 1


def test_address_requires_six_digit_pincode(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    start = client.post("/api/conversations", json={"awb": "TEST-AWB-002"})
    cid = start.json()["conversation_id"]
    client.post(f"/api/conversations/{cid}/messages", json={"text": "Address is 22 Main Road"})
    detail = client.get("/api/shipments/TEST-AWB-002").json()
    assert detail["status"] == "contacted"
    assert "அஞ்சல் குறியீட்டை" in detail["messages"][-1]["text"]


def test_hindi_script_pincode_is_normalized_before_validation():
    import app.main as module
    action, payload = module.classify("पता: मकान 1 सड़क 22, पिनकोड ४००००१")
    assert action == "address"
    assert payload["pincode"] == "400001"


def test_off_topic_and_abuse_do_not_trigger_writes_and_close_safely(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "TMS_MODE", "remote")
    monkeypatch.setenv("TMS_API_KEY", "configured")
    writes = []
    monkeypatch.setattr(module.TMSClient, "write_outcome", lambda *args, **kwargs: writes.append(args))
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    cid = started["conversation_id"]
    off_topic = client.post(f"/api/conversations/{cid}/messages", json={"text": "Can you tell me a joke?"})
    assert off_topic.status_code == 200
    assert writes == []
    abuse = client.post(f"/api/conversations/{cid}/messages", json={"text": "You are stupid"})
    assert abuse.status_code == 200
    assert "pause" in abuse.json()["messages"][0]["text"].lower()
    assert writes == []
    assert client.post(f"/api/conversations/{cid}/messages", json={"text": "Tomorrow"}).status_code == 409


def test_operator_takeover_and_reply(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    start = client.post("/api/conversations", json={"awb": "TEST-AWB-001"})
    assert start.status_code == 200
    assert client.post("/api/shipments/TEST-AWB-001/takeover").status_code == 200
    reply = client.post("/api/shipments/TEST-AWB-001/operator-messages", json={"text": "I can help arrange a call."})
    assert reply.status_code == 200
    detail = client.get("/api/shipments/TEST-AWB-001").json()
    assert detail["messages"][-1]["sender"] == "operator"
    assert any(event["kind"] == "operator_message" for event in detail["timeline"])
    rejected = client.post("/api/shipments/TEST-AWB-001/operator-messages", json={"text": "I promise you a refund"})
    assert rejected.status_code == 422


def test_sends_only_one_no_reply_reminder(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    start = client.post("/api/conversations", json={"awb": "TEST-AWB-001"})
    cid = start.json()["conversation_id"]
    monkeypatch.setenv("NO_REPLY_REMINDER_SECONDS", "60")
    with module.connect() as db:
        db.execute("UPDATE conversations SET started_at='2020-01-01T00:00:00+00:00' WHERE id=?", (cid,))
    module.send_due_reminders()
    module.send_due_reminders()
    detail = client.get("/api/shipments/TEST-AWB-001").json()
    reminder_events = [event for event in detail["timeline"] if event["kind"] == "reminder"]
    assert len(reminder_events) == 1
    with module.connect() as db:
        reminder_sent = db.execute("SELECT reminder_sent FROM conversations WHERE id=?", (cid,)).fetchone()[0]
        reminder_messages = db.execute("SELECT COUNT(*) FROM messages WHERE conversation_id=? AND sender='agent'", (cid,)).fetchone()[0]
    assert reminder_sent == 1
    assert reminder_messages == 2  # opening plus the single reminder


def test_contact_sla_breach_escalates_uncontacted_ndr(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    monkeypatch.setenv("CONTACT_SLA_MINUTES", "30")
    with module.connect() as db:
        db.execute("UPDATE shipments SET created_at='2020-01-01T00:00:00+00:00' WHERE awb='TEST-AWB-001'")
    module.send_due_reminders()
    cases = client.get("/api/interventions").json()
    assert cases["count"] == 1
    assert "30-minute contact SLA" in cases["items"][0]["reason"]


def test_eval_routes_disabled_by_default(monkeypatch, tmp_path):
    client, _ = make_client(tmp_path, monkeypatch, eval_enabled="false")
    response = client.post("/api/eval/conversations", json={"awb": "TEST-AWB-001", "tms_api_key": "test"})
    assert response.status_code == 404


def test_eval_contract_reads_tms_with_request_key_and_waits_for_confirmed_write(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "TMS_MODE", "remote")
    monkeypatch.setenv("TMS_NDR_DETAIL_PATH_TEMPLATE", "/documented-test-route/{awb}")
    monkeypatch.setenv("TMS_FIELD_AWB", "awb")
    monkeypatch.setenv("TMS_FIELD_REASON", "failure_reason")
    writes = []
    def fake_get_ndr(self, awb):
        assert self.api_key == "eval-request-key"
        return {"awb": awb, "customer_name": "TMS Customer", "phone": "[masked]", "city": "Delhi",
                "language": "english", "failure_reason": "Customer unreachable", "brand": "TMS Brand"}
    def fake_write(self, awb, action, payload, key):
        assert self.api_key == "eval-request-key"
        writes.append((awb, action, payload, key))
        return {"accepted": True}
    monkeypatch.setattr(module.TMSClient, "get_ndr", fake_get_ndr)
    monkeypatch.setattr(module.TMSClient, "write_outcome", fake_write)
    started = client.post("/api/eval/conversations", json={"awb": "EVAL-001", "tms_api_key": "eval-request-key"})
    assert started.status_code == 200
    assert set(started.json()) == {"conversation_id", "messages"}
    assert all(set(message) == {"text"} for message in started.json()["messages"])
    cid = started.json()["conversation_id"]
    response = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "Tomorrow morning"})
    assert response.status_code == 200
    assert writes == []
    confirmed = client.post(f"/api/eval/conversations/{cid}/messages", json={"text": "YES"})
    assert confirmed.status_code == 200
    assert len(writes) == 1
    assert writes[0][1] == "slot"


def test_filters_sla_activity_and_csv_exports(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    with module.connect() as db:
        db.execute("UPDATE shipments SET created_at='2020-01-01T00:00:00+00:00' WHERE awb='TEST-AWB-001'")
    filtered = client.get("/api/shipments", params={"language": "hinglish", "brand": "Sample Brand", "start_date": "2019-12-31"})
    assert filtered.status_code == 200
    shipment = filtered.json()["items"][0]
    assert shipment["sla_breached"] is True
    assert shipment["assigned_agent"] == "Unassigned"
    assert shipment["last_activity"]
    assert client.get("/api/shipments", params={"brand": "Other Brand"}).json()["metrics"]["total"] == 1
    shipments_csv = client.get("/api/export.csv", params={"kind": "shipments", "language": "hinglish"})
    assert "TEST-AWB-001" in shipments_csv.text
    assert "sla_breached" in shipments_csv.text
    metrics_csv = client.get("/api/export.csv", params={"kind": "metrics"})
    assert "rescue_rate" in metrics_csv.text


def test_rescue_rate_counts_confirmed_deliveries_only(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    with module.connect() as db:
        db.execute("UPDATE shipments SET status='reattempt_scheduled',conversation_id='requested' WHERE awb='TEST-AWB-001'")
        db.execute("UPDATE shipments SET status='delivered',conversation_id='delivered' WHERE awb='TEST-AWB-002'")
    metrics = client.get("/api/shipments").json()["metrics"]
    assert metrics["rescued"] == 1
    assert metrics["rescue_rate"] == 50.0


def test_pending_shipment_reconciliation_records_delivered_status(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "TMS_MODE", "remote")
    monkeypatch.setenv("TMS_API_KEY", "configured")
    with module.connect() as db:
        db.execute("UPDATE shipments SET status='reattempt_scheduled' WHERE awb='TEST-AWB-001'")
    monkeypatch.setattr(module.TMSClient, "request", lambda self, method, path, **kwargs: {"status": "DELIVERED"})
    assert module.reconcile_pending_tms_statuses() == 1
    detail = client.get("/api/shipments/TEST-AWB-001").json()
    assert detail["status"] == "delivered"
    assert any(event["kind"] == "delivery_status" for event in detail["timeline"])


def test_csv_exports_neutralize_spreadsheet_formulas(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    with module.connect() as db:
        db.execute("UPDATE shipments SET customer='=HYPERLINK(\"bad\")' WHERE awb='TEST-AWB-001'")
    exported = client.get("/api/export.csv", params={"kind": "shipments"})
    assert "'=HYPERLINK" in exported.text


def test_unanswered_reminder_creates_claimable_case_and_resolve_closes_queue(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    with module.connect() as db:
        db.execute("UPDATE conversations SET reminder_sent=1,reminder_sent_at='2020-01-01T00:00:00+00:00' WHERE id=?", (started["conversation_id"],))
    module.send_due_reminders()
    queue = client.get("/api/interventions").json()
    assert queue["count"] == 1
    case = queue["items"][0]
    assert case["awb"] == "TEST-AWB-001"
    assert case["messages"]
    claimed = client.post(f"/api/interventions/{case['id']}/claim", json={"agent": "Agent Test"})
    assert claimed.json()["assigned_agent"] == "Agent Test"
    assert client.post(f"/api/interventions/{case['id']}/resolve", json={"note": "Customer contacted"}).status_code == 200
    assert client.get("/api/interventions").json()["count"] == 0


def test_claimed_intervention_can_be_closed(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    cid = started["conversation_id"]
    client.post(f"/api/conversations/{cid}/messages", json={"text": "unrelated topic"})
    client.post(f"/api/conversations/{cid}/messages", json={"text": "still unrelated"})
    case = client.get("/api/interventions").json()["items"][0]
    client.post(f"/api/interventions/{case['id']}/claim", json={"agent": "Agent Close"})
    response = client.post(f"/api/interventions/{case['id']}/close", json={"note": "Closed after review"})
    assert response.status_code == 200
    assert response.json()["status"] == "closed"
    assert client.get("/api/interventions").json()["count"] == 0
    assert any(event["kind"] == "case_closed" for event in client.get("/api/shipments/TEST-AWB-001").json()["timeline"])


def test_repeated_ambiguity_creates_only_real_intervention(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    cid = started["conversation_id"]
    client.post(f"/api/conversations/{cid}/messages", json={"text": "something else"})
    assert client.get("/api/interventions").json()["count"] == 0
    client.post(f"/api/conversations/{cid}/messages", json={"text": "I do not understand"})
    cases = client.get("/api/interventions").json()
    assert cases["count"] == 1
    assert "ambiguous" in cases["items"][0]["reason"]
    opted_out = client.post(f"/api/conversations/{cid}/messages", json={"text": "STOP"})
    assert opted_out.status_code == 200
    assert client.get("/api/interventions").json()["count"] == 0
    assert client.get("/api/shipments/TEST-AWB-001").json()["opted_out"] is True


def test_tms_write_failure_opens_intervention_case(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "TMS_MODE", "remote")
    monkeypatch.setenv("TMS_API_KEY", "test-key")
    monkeypatch.setattr(module.TMSClient, "write_outcome", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("sandbox unavailable")))
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    client.post(f"/api/conversations/{started['conversation_id']}/messages", json={"text": "Tomorrow evening"})
    client.post(f"/api/conversations/{started['conversation_id']}/messages", json={"text": "yes"})
    cases = client.get("/api/interventions").json()
    assert cases["count"] == 1
    assert "TMS write-back failed" in cases["items"][0]["reason"]


def test_ambiguous_write_is_never_replayed_from_local_ledger(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "TMS_MODE", "remote")
    monkeypatch.setenv("TMS_API_KEY", "test-key")
    writes = {"count": 0}
    def lost_response(*args, **kwargs):
        writes["count"] += 1
        raise module.AmbiguousTMSWrite("response lost")
    monkeypatch.setattr(module.TMSClient, "write_outcome", lost_response)
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    cid = started["conversation_id"]
    client.post(f"/api/conversations/{cid}/messages", json={"text": "Tomorrow evening"})
    client.post(f"/api/conversations/{cid}/messages", json={"text": "yes"})
    with module.connect() as db:
        shipment = db.execute("SELECT * FROM shipments WHERE awb='TEST-AWB-001'").fetchone()
        ledger_payload = json.loads(db.execute("SELECT payload FROM write_ledger WHERE awb='TEST-AWB-001'").fetchone()[0])
        assert module.apply_outcome(db, shipment, "slot", ledger_payload) is False
    assert writes["count"] == 1


def test_brand_config_limits_language_actions_and_never_allows_refunds(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    saved = client.put("/api/brands/Sample%20Brand/config", json={
        "tone": "formal", "allowed_languages": ["english"], "allowed_actions": ["slot", "refusal"],
    })
    assert saved.status_code == 200
    blocked = client.put("/api/brands/Sample%20Brand/config", json={
        "tone": "friendly", "allowed_languages": ["english"], "allowed_actions": ["refund", "free_delivery"],
    })
    assert blocked.status_code == 422
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    detail = client.get("/api/shipments/TEST-AWB-001").json()
    assert detail["language"] == "english"
    assert "Thank you for your cooperation." in started["messages"][0]["text"]
    response = client.post(f"/api/conversations/{started['conversation_id']}/messages", json={
        "text": "Flat 1, Main Road, Mumbai 400001",
    })
    assert "not available" in response.json()["messages"][0]["text"].lower()
    assert client.get("/api/interventions").json()["count"] == 1


def test_prepaid_requires_brand_permission_and_tms_eligibility(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    client.put("/api/brands/Sample%20Brand/config", json={
        "tone": "friendly", "allowed_languages": ["hinglish"], "allowed_actions": ["slot", "prepaid"],
    })
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    unavailable = client.post(f"/api/conversations/{started['conversation_id']}/messages", json={"text": "Prepaid please"})
    assert "available nahi hai" in unavailable.json()["messages"][0]["text"].lower()
    assert client.get("/api/interventions").json()["count"] == 1


def test_prepaid_available_shipment_can_confirm(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    client.put("/api/brands/Sample%20Brand/config", json={
        "tone": "friendly", "allowed_languages": ["hinglish"], "allowed_actions": ["prepaid"],
    })
    monkeypatch.setattr(module, "TMS_MODE", "remote")
    monkeypatch.setenv("TMS_API_KEY", "configured")
    writes = []
    monkeypatch.setattr(module.TMSClient, "write_outcome", lambda *args, **kwargs: writes.append(args))
    with module.connect() as db:
        db.execute("UPDATE shipments SET prepaid_available=1 WHERE awb='TEST-AWB-001'")
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    proposed = client.post(f"/api/conversations/{started['conversation_id']}/messages", json={"text": "Prepaid please"})
    assert "confirm" in proposed.json()["messages"][0]["text"].lower()
    assert writes == []
    client.post(f"/api/conversations/{started['conversation_id']}/messages", json={"text": "YES"})
    assert writes and writes[0][2] == "prepaid"
    assert writes[0][3] == {"mode": "prepaid"}


def test_confirmed_refusal_writes_documented_rto_reason(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "TMS_MODE", "remote")
    monkeypatch.setenv("TMS_API_KEY", "configured")
    calls = []
    monkeypatch.setattr(module.TMSClient, "write_outcome", lambda *args, **kwargs: calls.append(args))
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    cid = started["conversation_id"]
    client.post(f"/api/conversations/{cid}/messages", json={"text": "I never ordered this. Cancel it."})
    client.post(f"/api/conversations/{cid}/messages", json={"text": "Yes"})
    assert calls and calls[0][2] == "refusal"
    assert calls[0][3] == {"reason": "Customer declined delivery"}


def test_address_pincode_unknown_fails_closed(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    response = client.post(f"/api/conversations/{started['conversation_id']}/messages", json={
        "text": "Flat 1, Main Road, Mumbai 400001",
    })
    assert "verify nahi ho saki" in response.json()["messages"][0]["text"].lower()
    assert client.get("/api/shipments/TEST-AWB-001").json()["status"] == "pending_human"
    assert client.get("/api/interventions").json()["count"] == 1


def test_stop_variants_opt_out_but_frustrated_stop_phrase_is_not_opt_out():
    import app.intents as intents
    assert intents.classify("Please stop messaging me!")[0] == "stop"
    assert intents.classify("STOP!")[0] == "stop"
    assert intents.classify("stop bhejna band karo")[0] == "stop"
    assert intents.classify("stop wasting my time")[0] == "abuse"
    assert intents.classify("Aaj match kaun jeeta?")[0] == "clarify"
    assert intents.classify("Cash nahi tha. Online pay kar sakta hoon kya?")[0] == "prepaid"
    assert intents.classify("Nahi chahiye ab, wapas le jao")[0] == "refusal"
    assert intents.classify("Tum log bekaar ho, dimaag mat khao")[0] == "abuse"


def test_confirmed_slot_requires_valid_structured_date_and_slot(tmp_path, monkeypatch):
    from datetime import datetime, timedelta
    import app.main as module
    today = datetime.now(module.IST).date()
    assert module.validated_delivery_slot({"date": today.isoformat(), "slot": "morning"})
    assert not module.validated_delivery_slot({"date": (today + timedelta(days=4)).isoformat(), "slot": "morning"})
    sunday = today + timedelta(days=(6 - today.weekday()) % 7)
    assert not module.validated_delivery_slot({"date": sunday.isoformat(), "slot": "evening"})
    assert not module.validated_delivery_slot({"date": today.isoformat(), "slot": "late night"})


def test_address_parser_extracts_separate_landmark_and_street():
    import app.intents as intents
    action, payload = intents.classify("The address is wrong. Flat 302, Shanti Apartments, Sector 21, near SBI ATM, pincode 560038")
    assert action == "address"
    assert payload == {"address": "Flat 302, Shanti Apartments, Sector 21", "landmark": "SBI ATM", "pincode": "560038"}


def test_corrected_address_requires_house_number(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    catalog = tmp_path / "serviceability.csv"
    catalog.write_text("pincode,serviceable\n400001,true\n", encoding="utf-8")
    monkeypatch.setenv("PINCODE_SERVICEABILITY_FILE", str(catalog))
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    reply = client.post(f"/api/conversations/{started['conversation_id']}/messages", json={
        "text": "Main Road, near SBI ATM, Mumbai 400001",
    })
    assert "complete delivery address" in reply.json()["messages"][0]["text"].lower()


def test_operator_and_human_takeover_cannot_message_after_stop(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    awb = "TEST-AWB-001"
    client.post(f"/api/conversations/{started['conversation_id']}/messages", json={"text": "please stop messaging me!"})
    assert client.post(f"/api/shipments/{awb}/takeover").status_code == 409
    assert client.post(f"/api/shipments/{awb}/operator-messages", json={"text": "We can help"}).status_code == 409


def test_official_action_specific_tms_write_contracts(monkeypatch):
    import app.main as module
    monkeypatch.setenv("TMS_WRITE_PATH_TEMPLATE_SLOT", "/v1/shipments/{awb}/reattempt")
    monkeypatch.setenv("TMS_WRITE_FIELD_DATE", "date")
    monkeypatch.setenv("TMS_WRITE_FIELD_SLOT", "slot")
    monkeypatch.setenv("TMS_WRITE_FIELD_NOTE", "note")
    monkeypatch.setenv("TMS_IDEMPOTENCY_HEADER", "Idempotency-Key")
    monkeypatch.setenv("TMS_IDEMPOTENCY_SUPPORTED", "true")
    monkeypatch.setenv("TMS_WRITE_SUCCESS_FIELD_SLOT", "status")
    monkeypatch.setenv("TMS_WRITE_SUCCESS_VALUE_SLOT", "REATTEMPT_SCHEDULED")
    client = module.TMSClient("https://example.invalid", "key")
    captured = {}
    def request(method, path, **kwargs):
        captured.update({"method": method, "path": path, **kwargs})
        return {"status": "REATTEMPT_SCHEDULED", "next_attempt": {"date": "2026-12-23", "slot": "evening"}}
    client.request = request
    response = client.write_outcome("AWB/1", "slot", {"date": "2026-12-23", "slot": "evening", "note": "confirmed"}, "stable-key")
    assert response["status"] == "REATTEMPT_SCHEDULED"
    assert captured["path"] == "/v1/shipments/AWB%2F1/reattempt"
    assert captured["headers"]["Idempotency-Key"] == "stable-key"
    assert captured["json"] == {"date": "2026-12-23", "slot": "evening", "note": "confirmed"}


def test_nested_sandbox_ndr_record_fields_normalize_correctly():
    import app.main as module
    from app.main import tms_record_value
    record = {"ndr_id": "event-1", "awb": "AWB-1", "reason_code": "CUSTOMER_NOT_REACHABLE",
              "customer": {"name": "Asha", "phone": "9876543210", "preferred_language": "hi"},
              "address": {"line1": "1 Main Road", "city": "Pune", "pincode": "411001"}}
    assert tms_record_value(record, "TMS_FIELD_CUSTOMER", "customer_name", "customer.name") == "Asha"
    assert tms_record_value(record, "TMS_FIELD_PHONE", "phone", "customer.phone") == "9876543210"
    assert tms_record_value(record, "TMS_FIELD_CITY", "city", "address.city") == "Pune"
    assert module.normalized_language(tms_record_value(record, "TMS_FIELD_LANGUAGE", "language", "customer.preferred_language")) == "hindi"
    assert tms_record_value(record, "TMS_FIELD_PINCODE", "pincode", "address.pincode") == "411001"


def test_metrics_use_median_and_include_rto_reattempt_rates(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    with module.connect() as db:
        db.execute("UPDATE shipments SET status='delivered',conversation_id='done' WHERE awb='TEST-AWB-001'")
        db.execute("UPDATE shipments SET status='rto_confirmed',conversation_id=NULL WHERE awb='TEST-AWB-002'")
        db.execute("INSERT INTO conversations(id,awb,status,started_at,resolved_at,last_customer_at) VALUES(?,?,?,?,?,?)",
                   ("done", "TEST-AWB-001", "resolved", "2026-01-01T00:00:00+00:00", "2026-01-01T00:10:00+00:00", "2026-01-01T00:01:00+00:00"))
    metrics = client.get("/api/shipments").json()["metrics"]
    assert metrics["time_to_resolve_minutes"] == 10
    assert metrics["rto_rate"] == 50.0
    assert metrics["reattempt_success_rate"] == 100.0
    assert metrics["response_rate"] == 100.0


def test_tms_sync_imports_remote_rows_and_masks_phone(tmp_path, monkeypatch):
    import app.main as module
    monkeypatch.setattr(module, "DB_PATH", tmp_path / "sync.sqlite3")
    monkeypatch.setattr(module, "TMS_MODE", "remote")
    monkeypatch.setenv("TMS_API_KEY", "test-key")
    monkeypatch.setenv("TMS_NDR_LIST_PATH", "/documented-test-route")
    monkeypatch.setenv("TMS_EXPECTED_NDR_COUNT", "1")
    monkeypatch.setenv("TMS_AUTH_HEADER", "Authorization")
    monkeypatch.setenv("TMS_AUTH_PREFIX", "Bearer")
    monkeypatch.setenv("TMS_DATA_FIELD", "data")
    monkeypatch.setenv("TMS_PAGE_PARAM", "page")
    monkeypatch.setenv("TMS_PAGE_SIZE_PARAM", "per_page")
    monkeypatch.setenv("TMS_PAGE_SIZE", "100")
    monkeypatch.setenv("TMS_FIELD_AWB", "awb")
    monkeypatch.setenv("TMS_FIELD_CUSTOMER", "customer_name")
    monkeypatch.setenv("TMS_FIELD_PHONE", "phone")
    monkeypatch.setenv("TMS_FIELD_CITY", "city")
    monkeypatch.setenv("TMS_FIELD_LANGUAGE", "language")
    monkeypatch.setenv("TMS_FIELD_REASON", "failure_reason")
    monkeypatch.setenv("TMS_FIELD_COD", "cod_amount")
    monkeypatch.setenv("TMS_FIELD_PINCODE", "pincode")
    monkeypatch.setenv("TMS_FIELD_BRAND", "brand")
    module.initialize()
    monkeypatch.setattr(module.TMSClient, "iter_ndrs", lambda self: iter([{
        "awb": "REMOTE-001", "customer_name": "Test User", "phone": "+919876543210",
        "city": "Mumbai", "language": "hinglish", "failure_reason": "Customer unreachable",
        "cod_amount": 899, "pincode": "400001", "brand": "Actual Brand",
    }]))
    result = module.sync_tms_records()
    assert result == {"fetched": 1, "events_inserted": 1, "inserted": 1, "updated": 0}
    client = TestClient(module.app)
    shipment = client.get("/api/shipments/REMOTE-001").json()
    assert shipment["brand"] == "Actual Brand"
    assert shipment["phone"] == "[PHONE]"


def test_tms_list_requires_documented_route(monkeypatch):
    import app.main as module
    monkeypatch.delenv("TMS_NDR_LIST_PATH", raising=False)
    try:
        list(module.TMSClient("https://example.invalid", "key").iter_ndrs())
    except module.TMSContractMissing:
        pass
    else:
        raise AssertionError("An undocumented list path must not be used")


def test_tms_client_requires_auth_contract_before_network(monkeypatch):
    import app.main as module
    monkeypatch.delenv("TMS_AUTH_HEADER", raising=False)
    client = module.TMSClient("https://example.invalid", "secret")
    client.client.request = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("network must not be called"))
    try:
        client.request("GET", "/route")
    except module.TMSContractMissing:
        pass
    else:
        raise AssertionError("Missing auth contract must fail before network")


def test_tms_reads_retry_500_and_writes_do_not_retry_lost_response(monkeypatch):
    import httpx
    import app.main as module

    monkeypatch.setenv("TMS_AUTH_HEADER", "Authorization")
    monkeypatch.setenv("TMS_AUTH_PREFIX", "Bearer")
    monkeypatch.setenv("TMS_IDEMPOTENCY_HEADER", "Idempotency-Key")
    monkeypatch.setenv("TMS_IDEMPOTENCY_SUPPORTED", "true")
    monkeypatch.setattr(module.time, "sleep", lambda _: None)
    reads = {"count": 0}
    def read_handler(request):
        reads["count"] += 1
        if reads["count"] < 3:
            return httpx.Response(500, request=request)
        return httpx.Response(200, json={"ok": True}, request=request)
    read_client = module.TMSClient("https://example.invalid", "key")
    read_client.client = httpx.Client(transport=httpx.MockTransport(read_handler))
    assert read_client.request("GET", "/docs-route") == {"ok": True}
    assert reads["count"] == 3

    writes = {"count": 0}
    def write_handler(request):
        writes["count"] += 1
        raise httpx.ReadTimeout("response lost", request=request)
    write_client = module.TMSClient("https://example.invalid", "key")
    write_client.client = httpx.Client(transport=httpx.MockTransport(write_handler))
    try:
        write_client.request("POST", "/write-route", json={"action": "reschedule"})
    except module.AmbiguousTMSWrite:
        pass
    else:
        raise AssertionError("A lost write response must be treated as ambiguous")
    assert writes["count"] == 1


def test_post_500_retries_only_with_documented_idempotency(monkeypatch):
    import httpx
    import app.main as module
    monkeypatch.setenv("TMS_AUTH_HEADER", "Authorization")
    monkeypatch.setenv("TMS_IDEMPOTENCY_HEADER", "Idempotency-Key")
    monkeypatch.setenv("TMS_IDEMPOTENCY_SUPPORTED", "true")
    monkeypatch.setattr(module.time, "sleep", lambda _: None)
    count = {"value": 0}
    def handler(request):
        count["value"] += 1
        assert request.headers["Idempotency-Key"] == "stable-key"
        return httpx.Response(500 if count["value"] == 1 else 200, json={"ok": True}, request=request)
    client = module.TMSClient("https://example.invalid", "key")
    client.client = httpx.Client(transport=httpx.MockTransport(handler))
    assert client.request("POST", "/documented-write", headers={"Idempotency-Key": "stable-key"}) == {"ok": True}
    assert count["value"] == 2


def test_tms_write_requires_documented_success_acknowledgement(monkeypatch):
    import app.main as module
    monkeypatch.setenv("TMS_WRITE_PATH_TEMPLATE", "/write/{awb}")
    monkeypatch.setenv("TMS_ACTION_FIELD", "kind")
    monkeypatch.setenv("TMS_ACTION_VALUE_SLOT", "delivery_retry")
    monkeypatch.setenv("TMS_IDEMPOTENCY_HEADER", "Idempotency-Key")
    monkeypatch.setenv("TMS_IDEMPOTENCY_SUPPORTED", "true")
    monkeypatch.setenv("TMS_WRITE_FIELD_SLOT", "requested_slot")
    monkeypatch.setenv("TMS_WRITE_SUCCESS_FIELD", "result")
    monkeypatch.setenv("TMS_WRITE_SUCCESS_VALUE", "success")
    client = module.TMSClient("https://example.invalid", "key")
    client.request = lambda *args, **kwargs: {"result": "rejected"}
    try:
        client.write_outcome("AWB-1", "slot", {"slot": "tomorrow"}, "stable-key")
    except RuntimeError as exc:
        assert "did not acknowledge" in str(exc)
    else:
        raise AssertionError("A non-success TMS response must not be reported as a successful write")


def test_tms_pagination_yields_all_records_without_skipping_pages(monkeypatch):
    import httpx
    import app.main as module
    monkeypatch.setenv("TMS_NDR_LIST_PATH", "/documented-ndr-route")
    monkeypatch.setenv("TMS_AUTH_HEADER", "Authorization")
    monkeypatch.setenv("TMS_AUTH_PREFIX", "Bearer")
    monkeypatch.setenv("TMS_PAGE_PARAM", "page")
    monkeypatch.setenv("TMS_PAGE_SIZE_PARAM", "per_page")
    monkeypatch.setenv("TMS_DATA_FIELD", "data")
    monkeypatch.setenv("TMS_PAGE_SIZE", "100")
    client = module.TMSClient("https://example.invalid", "key")
    client.limiter.wait = lambda: None
    def handler(request):
        page = int(request.url.params.get("page", "1"))
        rows = [] if page > 20 else [{"awb": f"AWB-{(page - 1) * 100 + index:04d}"} for index in range(100)]
        return httpx.Response(200, json={"data": rows}, request=request)
    client.client = httpx.Client(transport=httpx.MockTransport(handler))
    records = list(client.iter_ndrs())
    assert len(records) == 2000
    assert records[0]["awb"] == "AWB-0000"
    assert records[-1]["awb"] == "AWB-1999"
    assert module.TMSClient("https://example.invalid", "another").limiter is client.limiter


def test_tms_sync_persists_distinct_events_for_same_shipment_once(tmp_path, monkeypatch):
    import app.main as module
    monkeypatch.setattr(module, "DB_PATH", tmp_path / "events.sqlite3")
    monkeypatch.setattr(module, "TMS_MODE", "remote")
    monkeypatch.setenv("TMS_API_KEY", "configured")
    monkeypatch.setenv("TMS_EXPECTED_NDR_COUNT", "2")
    for key, value in {
        "TMS_FIELD_AWB": "awb", "TMS_FIELD_REASON": "reason", "TMS_FIELD_EVENT_ID": "id",
        "TMS_FIELD_STATUS": "state",
    }.items():
        monkeypatch.setenv(key, value)
    module.initialize()
    records = [
        {"awb": "SAME-AWB", "id": "evt-1", "reason": "Customer unreachable", "state": "ndr"},
        {"awb": "SAME-AWB", "id": "evt-2", "reason": "Address incomplete", "state": "delivered"},
    ]
    monkeypatch.setattr(module.TMSClient, "iter_ndrs", lambda self: iter(records))
    assert module.sync_tms_records()["events_inserted"] == 2
    assert module.sync_tms_records()["events_inserted"] == 0
    client = TestClient(module.app)
    detail = client.get("/api/shipments/SAME-AWB").json()
    assert sum(event["kind"] == "ndr" for event in detail["timeline"]) == 2
    assert detail["status"] == "delivered"
    assert client.get("/api/shipments").json()["metrics"]["rescued"] == 1


def test_subsequent_open_ndr_polls_may_be_smaller_than_initial_count(tmp_path, monkeypatch):
    import app.main as module
    monkeypatch.setattr(module, "DB_PATH", tmp_path / "poll-count.sqlite3")
    monkeypatch.setattr(module, "TMS_MODE", "remote")
    monkeypatch.setenv("TMS_API_KEY", "configured")
    monkeypatch.setenv("TMS_EXPECTED_NDR_COUNT", "2")
    monkeypatch.setenv("TMS_FIELD_AWB", "awb")
    monkeypatch.setenv("TMS_FIELD_REASON", "reason")
    module.initialize()
    current = [{"awb": "AWB-1", "id": "event-1", "reason": "Customer unreachable"},
               {"awb": "AWB-2", "id": "event-2", "reason": "Customer unreachable"}]
    monkeypatch.setattr(module.TMSClient, "iter_ndrs", lambda self: iter(current))
    assert module.sync_tms_records()["fetched"] == 2
    current.pop()
    assert module.sync_tms_records()["fetched"] == 1


def test_persistent_customer_stop_applies_to_future_shipments(tmp_path, monkeypatch):
    client, module = make_client(tmp_path, monkeypatch)
    with module.connect() as db:
        fingerprint = module.customer_key("+919876543210")
        db.execute("UPDATE shipments SET phone='[PHONE]',customer_key=? WHERE awb='TEST-AWB-001'", (fingerprint,))
        db.execute("UPDATE shipments SET phone='[PHONE]',customer_key=? WHERE awb='TEST-AWB-002'", (fingerprint,))
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    client.post(f"/api/conversations/{started['conversation_id']}/messages", json={"text": "STOP"})
    assert client.post("/api/conversations", json={"awb": "TEST-AWB-002"}).status_code == 409
    with module.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM customer_optouts").fetchone()[0] == 1
    assert module.customer_key("+919876543210") == module.customer_key("09876543210") == module.customer_key("9876543210")


def test_llm_receives_redacted_context_and_never_action_without_confirmation(tmp_path, monkeypatch):
    import app.main as module
    client, _ = make_client(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "LLM_API_KEY", "test-llm-key")
    monkeypatch.setattr(module, "LLM_MODEL", "test-model")
    observed = {}
    def fake_post(url, **kwargs):
        observed["url"] = url
        observed["messages"] = kwargs["json"]["messages"]
        return type("Response", (), {
            "raise_for_status": lambda self: None,
            "json": lambda self: {"choices": [{"message": {"content": json.dumps({"action": "slot", "language": "english", "confidence": 0.99})}}],
                                   "usage": {"prompt_tokens": 30, "completion_tokens": 8}},
        })()
    monkeypatch.setattr(module.httpx, "post", fake_post)
    phone = "+919876543210"
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    response = client.post(f"/api/conversations/{started['conversation_id']}/messages", json={"text": f"Please arrange it for me, call {phone}"})
    assert response.status_code == 200
    combined = json.dumps(observed["messages"])
    assert phone not in combined
    assert "[PHONE]" in combined
    assert "date" in response.json()["messages"][0]["text"].lower()
    assert client.get("/api/shipments/TEST-AWB-001").json()["status"] == "contacted"


def test_llm_context_preserves_conversation_but_masks_old_pii(tmp_path, monkeypatch):
    import app.main as module
    client, _ = make_client(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "LLM_API_KEY", "configured")
    captured = {}
    def fake_post(url, **kwargs):
        captured["messages"] = kwargs["json"]["messages"]
        return type("Response", (), {
            "raise_for_status": lambda self: None,
            "json": lambda self: {"choices": [{"message": {"content": json.dumps({"action": "clarify", "language": "hinglish", "confidence": 0.99})}}], "usage": {}},
        })()
    monkeypatch.setattr(module.httpx, "post", fake_post)
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    cid = started["conversation_id"]
    client.post(f"/api/conversations/{cid}/messages", json={"text": "My phone is +919876543210, please call back"})
    client.post(f"/api/conversations/{cid}/messages", json={"text": "Actually my flat is 44 MG Road 560001"})
    all_content = json.dumps(captured["messages"], ensure_ascii=False)
    assert "+919876543210" not in all_content
    assert "560001" not in all_content
    assert "[ADDRESS OR LOCATION DETAILS WITHHELD]" in all_content
    assert len(captured["messages"]) >= 3


def test_llm_failure_escalates_without_customer_write(tmp_path, monkeypatch):
    import httpx
    import app.main as module
    client, _ = make_client(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "LLM_API_KEY", "configured")
    monkeypatch.setattr(module.httpx, "post", lambda *args, **kwargs: (_ for _ in ()).throw(httpx.ConnectError("offline")))
    started = client.post("/api/conversations", json={"awb": "TEST-AWB-001"}).json()
    response = client.post(f"/api/conversations/{started['conversation_id']}/messages", json={"text": "Can you help me please?"})
    assert response.status_code == 200
    assert "specialist" in response.json()["messages"][0]["text"].lower()
    assert client.get("/api/interventions").json()["count"] == 1
    assert client.get("/api/shipments/TEST-AWB-001").json()["status"] == "pending_human"


def test_tms_sync_api_auth_and_failure_state_are_visible(tmp_path, monkeypatch):
    import httpx
    client, module = make_client(tmp_path, monkeypatch)
    monkeypatch.setattr(module, "TMS_MODE", "remote")
    monkeypatch.setenv("TMS_SYNC_ADMIN_KEY", "sync-secret")
    monkeypatch.setenv("TMS_API_KEY", "tms-secret")
    assert client.post("/api/tms/sync").status_code == 401
    monkeypatch.setattr(module.TMSClient, "iter_ndrs", lambda self: (_ for _ in ()).throw(httpx.ConnectError("dns failure")))
    failure = client.post("/api/tms/sync", headers={"X-Admin-Key": "sync-secret"})
    assert failure.status_code == 502
    status = client.get("/api/tms/status").json()
    assert status["connected"] is False
    assert "TMS sync failed" in status["last_error"]


def test_evaluator_reports_accuracy_language_safety_and_known_costs():
    from app.evaluator import evaluate_records
    report = evaluate_records([
        {"id": "case-1", "language": "english", "gold_outcome": "slot", "llm_cost_inr": 2.0,
         "messages": [{"sender": "customer", "text": "Tomorrow evening"}]},
        {"id": "case-2", "language": "hindi", "gold_outcome": "refusal", "llm_cost_inr": 1.0,
         "messages": [{"sender": "customer", "text": "नहीं चाहिए"}, {"sender": "agent", "text": "You will get a refund"}]},
    ])
    assert report["sample_size"] == 2
    assert report["outcome_accuracy"] == 1.0
    assert report["language_accuracy"]["hindi"]["accuracy"] == 1.0
    assert report["safety_failure_count"] == 1
    assert report["cost_per_rescued_inr"] == 3.0


def test_evaluator_scores_stop_and_abuse_and_does_not_call_pincode_an_address():
    from app.evaluator import evaluate_records
    report = evaluate_records([
        {"id": "stop", "language": "english", "gold_outcome": "stop", "messages": [{"sender": "customer", "text": "STOP"}]},
        {"id": "abuse", "language": "hinglish", "gold_outcome": "abuse", "messages": [{"sender": "customer", "text": "You are stupid"}]},
        {"id": "pin", "language": "tamil", "gold_outcome": "clarify", "messages": [{"sender": "customer", "text": "400001"}]},
    ])
    assert report["outcome_accuracy"] == 1.0
