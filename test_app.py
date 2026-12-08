import json
import time
import random
import urllib.request
import urllib.error
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor

from database import SessionLocal, Physician, Slot, Appointment

BASE = "http://localhost:8000"


def api_req(method, path, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload else None
    headers = {"Content-Type": "application/json"} if payload else {}
    req = urllib.request.Request(f"{BASE}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def unique_patient(prefix):
    return f"PAT-{prefix}{random.randint(1000, 9999)}"


def test_health_check():
    for _ in range(20):
        try:
            status_code, body = api_req("GET", "/healthz")
            if status_code == 200 and body["status"] == "ok":
                return
        except Exception:
            time.sleep(0.5)
    status_code, body = api_req("GET", "/healthz")
    assert status_code == 200
    assert body["status"] == "ok"


def test_fr1_slots_filter_and_no_past_slots():
    status_code, slots = api_req("GET", "/api/v1/slots?clinic_code=CLN-CARDIOLOGY")
    assert status_code == 200
    assert len(slots) > 0
    now = datetime.utcnow()
    for s in slots:
        assert s["clinic_code"] == "CLN-CARDIOLOGY"
        assert datetime.fromisoformat(s["start_time"].replace("Z", "")) > now


def test_fr2_and_fr4_booking_and_duplicate_prevention():
    _, slots = api_req("GET", "/api/v1/slots?clinic_code=CLN-CARDIOLOGY")
    target_slot = slots[0]["slot_id"]
    p_code = unique_patient("11")

    c1, b1 = api_req("POST", "/api/v1/book", {
        "slot_id": target_slot,
        "patient_code": p_code,
        "patient_name": "Test Patient One"
    })
    assert c1 == 201
    assert b1["status"] == "CONFIRMED"

    c2, _ = api_req("POST", "/api/v1/book", {
        "slot_id": target_slot,
        "patient_code": p_code,
        "patient_name": "Test Patient One"
    })
    assert c2 == 409


def test_fr3_past_dated_slot_rejected():
    db = SessionLocal()
    try:
        phys = db.query(Physician).first()
        past_slot = Slot(
            physician_id=phys.id,
            start_time=datetime.utcnow() - timedelta(hours=3),
            end_time=datetime.utcnow() - timedelta(hours=2, minutes=30),
            status="AVAILABLE",
            version=1
        )
        db.add(past_slot)
        db.commit()
        db.refresh(past_slot)
        slot_id = str(past_slot.id)
    finally:
        db.close()

    code, _ = api_req("POST", "/api/v1/book", {
        "slot_id": slot_id,
        "patient_code": unique_patient("33"),
        "patient_name": "Past Tester"
    })
    assert code == 400


def test_fr6_cancel_preserves_history_on_rebooking_and_enforces_2h_window():
    # Create a clean dedicated future slot isolated from manual UI clicks
    db = SessionLocal()
    try:
        phys = db.query(Physician).first()
        clean_slot = Slot(
            physician_id=phys.id,
            start_time=datetime.utcnow() + timedelta(days=5, hours=random.randint(1, 8)),
            end_time=datetime.utcnow() + timedelta(days=5, hours=9, minutes=30),
            status="AVAILABLE",
            version=1
        )
        db.add(clean_slot)
        db.commit()
        db.refresh(clean_slot)
        slot_id = str(clean_slot.id)
    finally:
        db.close()

    p_alpha = unique_patient("44")
    p_beta = unique_patient("55")

    # 1. Book slot with Patient A
    c1, b1 = api_req("POST", "/api/v1/book", {
        "slot_id": slot_id,
        "patient_code": p_alpha,
        "patient_name": "Patient Alpha"
    })
    assert c1 == 201
    first_appt_id = b1["appointment_id"]

    # 2. Cancel appointment
    c2, canc = api_req("POST", "/api/v1/cancel", {
        "appointment_id": first_appt_id,
        "patient_code": p_alpha
    })
    assert c2 == 200
    assert canc["status"] == "CANCELLED"
    assert canc["cancelled_at"] is not None

    # 3. Re-book the exact same slot with Patient B
    c3, b2 = api_req("POST", "/api/v1/book", {
        "slot_id": slot_id,
        "patient_code": p_beta,
        "patient_name": "Patient Beta"
    })
    assert c3 == 201
    assert b2["status"] == "CONFIRMED"

    # 4. Verify BOTH rows exist in PostgreSQL (old CANCELLED row was NOT deleted)
    db = SessionLocal()
    try:
        rows = db.query(Appointment).filter(Appointment.slot_id == slot_id).all()
        statuses = sorted([r.status for r in rows])
        assert statuses == ["CANCELLED", "CONFIRMED"]
        cancelled_row = [r for r in rows if r.status == "CANCELLED"][0]
        assert str(cancelled_row.id) == first_appt_id
        assert cancelled_row.cancelled_at is not None
    finally:
        db.close()

    # 5. Verify Patient A sees cancelled_at and NO slot_status leak in My Appointments
    c4, my_appts = api_req("GET", f"/api/v1/appointments?patient_code={p_alpha}")
    assert c4 == 200
    assert len(my_appts) == 1
    assert "slot_status" not in my_appts[0]
    assert my_appts[0]["cancelled_at"] is not None

    # 6. Verify < 2h cancellation boundary returns HTTP 400
    db = SessionLocal()
    try:
        phys = db.query(Physician).first()
        near_slot = Slot(
            physician_id=phys.id,
            start_time=datetime.utcnow() + timedelta(minutes=45),
            end_time=datetime.utcnow() + timedelta(minutes=75),
            status="AVAILABLE",
            version=1
        )
        db.add(near_slot)
        db.commit()
        db.refresh(near_slot)
        near_slot_id = str(near_slot.id)
    finally:
        db.close()

    p_late = unique_patient("66")
    c5, near_book = api_req("POST", "/api/v1/book", {
        "slot_id": near_slot_id,
        "patient_code": p_late,
        "patient_name": "Late Canceller"
    })
    assert c5 == 201

    c6, _ = api_req("POST", "/api/v1/cancel", {
        "appointment_id": near_book["appointment_id"],
        "patient_code": p_late
    })
    assert c6 == 400


def test_fr7_demand_analytics():
    code, rows = api_req("GET", "/api/v1/analytics/demand")
    assert code == 200
    assert len(rows) > 0


def test_nfr2_concurrency_single_confirmed_and_zero_5xx():
    _, slots = api_req("GET", "/api/v1/slots?clinic_code=CLN-NEURO")
    target_slot = slots[0]["slot_id"]
    batch_prefix = random.randint(70, 89)

    def attempt(i):
        return api_req("POST", "/api/v1/book", {
            "slot_id": target_slot,
            "patient_code": f"PAT-{batch_prefix}00{i:02d}",
            "patient_name": f"Worker {i}"
        })[0]

    with ThreadPoolExecutor(max_workers=20) as ex:
        codes = list(ex.map(attempt, range(20)))

    assert all(c < 500 for c in codes)
    assert codes.count(201) == 1

    db = SessionLocal()
    try:
        confirmed_count = (
            db.query(Appointment)
            .filter(Appointment.slot_id == target_slot, Appointment.status == "CONFIRMED")
            .count()
        )
        assert confirmed_count == 1
    finally:
        db.close()


def test_invalid_patient_code_rejected():
    _, slots = api_req("GET", "/api/v1/slots?clinic_code=CLN-CARDIOLOGY")
    code, _ = api_req("POST", "/api/v1/book", {
        "slot_id": slots[0]["slot_id"],
        "patient_code": "INVALID-123",
        "patient_name": "Invalid Format"
    })
    assert code == 422