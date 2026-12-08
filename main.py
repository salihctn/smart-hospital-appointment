from fastapi import FastAPI, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from sqlalchemy import text, func
from pydantic import BaseModel, Field
from datetime import datetime, timedelta
from typing import Optional
import uuid

from database import engine, Base, get_db, Clinic, Physician, Slot, Appointment, VisitHistory
from seed import seed_if_empty

app = FastAPI(title="Smart Hospital Appointment API", version="2.2")


@app.on_event("startup")
def on_startup():
    Base.metadata.create_all(bind=engine)
    seed_if_empty()


class BookingRequest(BaseModel):
    slot_id: uuid.UUID
    patient_code: str = Field(..., pattern=r"^PAT-\d{3,6}$", examples=["PAT-000123"])
    patient_name: str = Field(..., min_length=2, examples=["Salih Cetin"])


class CancelRequest(BaseModel):
    appointment_id: uuid.UUID
    patient_code: str = Field(..., pattern=r"^PAT-\d{3,6}$", examples=["PAT-000123"])


class ErrorResponse(BaseModel):
    detail: str


@app.get("/")
def serve_ui():
    return FileResponse("index.html")


@app.get("/healthz")
def health_check(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {
        "status": "ok",
        "service": "hospital-appointment-api",
        "database": "connected",
        "timestamp": datetime.utcnow().isoformat() + "Z"
    }


@app.get("/api/v1/clinics")
def list_clinics(db: Session = Depends(get_db)):
    clinics = db.query(Clinic).order_by(Clinic.clinic_code).all()
    return [
        {"id": str(c.id), "clinic_code": c.clinic_code, "name": c.name}
        for c in clinics
    ]


@app.get("/api/v1/slots")
def list_available_slots(clinic_code: Optional[str] = None, db: Session = Depends(get_db)):
    now = datetime.utcnow()
    query = (
        db.query(Slot, Physician, Clinic)
        .join(Physician, Slot.physician_id == Physician.id)
        .join(Clinic, Physician.clinic_id == Clinic.id)
        .filter(Slot.status == "AVAILABLE", Slot.start_time > now)
    )
    if clinic_code:
        query = query.filter(Clinic.clinic_code == clinic_code)

    results = query.order_by(Slot.start_time).all()
    return [
        {
            "slot_id": str(slot.id),
            "clinic_code": clinic.clinic_code,
            "clinic_name": clinic.name,
            "physician_code": physician.physician_code,
            "physician_name": physician.full_name,
            "start_time": slot.start_time.isoformat() + "Z",
            "end_time": slot.end_time.isoformat() + "Z",
            "version": slot.version
        }
        for slot, physician, clinic in results
    ]


@app.post(
    "/api/v1/book",
    status_code=status.HTTP_201_CREATED,
    responses={
        400: {"model": ErrorResponse, "description": "Cannot book a past-dated slot"},
        404: {"model": ErrorResponse, "description": "Slot not found"},
        409: {"model": ErrorResponse, "description": "Slot is already booked or duplicate patient booking"},
    },
)
def book_slot(req: BookingRequest, db: Session = Depends(get_db)):
    now = datetime.utcnow()
    slot = (
        db.query(Slot)
        .filter(Slot.id == req.slot_id)
        .with_for_update()
        .first()
    )
    if not slot:
        raise HTTPException(status_code=404, detail="Slot not found")

    if slot.start_time <= now:
        raise HTTPException(status_code=400, detail="Cannot book a past-dated slot")

    existing_same_patient = (
        db.query(Appointment)
        .filter(
            Appointment.slot_id == slot.id,
            Appointment.patient_code == req.patient_code,
            Appointment.status == "CONFIRMED"
        )
        .first()
    )
    if existing_same_patient:
        raise HTTPException(status_code=409, detail="Patient already booked this slot")

    if slot.status != "AVAILABLE":
        raise HTTPException(status_code=409, detail="Slot is already booked")

    slot.status = "BOOKED"
    slot.version += 1

    appointment = Appointment(
        slot_id=slot.id,
        patient_code=req.patient_code,
        patient_name=req.patient_name,
        status="CONFIRMED",
        booked_at=now,
        cancelled_at=None
    )
    db.add(appointment)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Slot is already booked")

    db.refresh(appointment)
    return {
        "appointment_id": str(appointment.id),
        "slot_id": str(slot.id),
        "patient_code": appointment.patient_code,
        "patient_name": appointment.patient_name,
        "status": appointment.status,
        "booked_at": appointment.booked_at.isoformat() + "Z"
    }


@app.get("/api/v1/appointments")
def list_patient_appointments(
    patient_code: str = Query(..., pattern=r"^PAT-\d{3,6}$"),
    db: Session = Depends(get_db)
):
    rows = (
        db.query(Appointment, Slot, Physician, Clinic)
        .join(Slot, Appointment.slot_id == Slot.id)
        .join(Physician, Slot.physician_id == Physician.id)
        .join(Clinic, Physician.clinic_id == Clinic.id)
        .filter(Appointment.patient_code == patient_code)
        .order_by(Slot.start_time.asc(), Appointment.booked_at.desc())
        .all()
    )
    return [
        {
            "appointment_id": str(appt.id),
            "slot_id": str(slot.id),
            "clinic_code": clinic.clinic_code,
            "clinic_name": clinic.name,
            "physician_code": physician.physician_code,
            "physician_name": physician.full_name,
            "start_time": slot.start_time.isoformat() + "Z",
            "end_time": slot.end_time.isoformat() + "Z",
            "status": appt.status,
            "booked_at": appt.booked_at.isoformat() + "Z",
            "cancelled_at": appt.cancelled_at.isoformat() + "Z" if appt.cancelled_at else None
        }
        for appt, slot, physician, clinic in rows
    ]


@app.post(
    "/api/v1/cancel",
    responses={
        400: {"model": ErrorResponse, "description": "Appointment already cancelled or less than 2 hours before start_time"},
        404: {"model": ErrorResponse, "description": "Appointment or associated slot not found"},
    },
)
def cancel_appointment(req: CancelRequest, db: Session = Depends(get_db)):
    now = datetime.utcnow()
    appt = (
        db.query(Appointment)
        .filter(
            Appointment.id == req.appointment_id,
            Appointment.patient_code == req.patient_code
        )
        .with_for_update()
        .first()
    )
    if not appt:
        raise HTTPException(status_code=404, detail="Appointment not found")

    if appt.status != "CONFIRMED":
        raise HTTPException(status_code=400, detail="Appointment is already cancelled")

    slot = db.query(Slot).filter(Slot.id == appt.slot_id).with_for_update().first()
    if not slot:
        raise HTTPException(status_code=404, detail="Associated slot not found")

    if slot.start_time - now < timedelta(hours=2):
        raise HTTPException(
            status_code=400,
            detail="Cannot be cancelled: less than 2 hours before the appointment"
        )

    appt.status = "CANCELLED"
    appt.cancelled_at = now
    slot.status = "AVAILABLE"
    slot.version += 1

    db.commit()
    db.refresh(appt)

    return {
        "appointment_id": str(appt.id),
        "status": appt.status,
        "cancelled_at": appt.cancelled_at.isoformat() + "Z"
    }


@app.get("/api/v1/analytics/demand")
def demand_baseline(clinic_code: Optional[str] = None, db: Session = Depends(get_db)):
    query = (
        db.query(
            Clinic.clinic_code,
            Clinic.name.label("clinic_name"),
            VisitHistory.hour_of_day,
            func.count(VisitHistory.id).label("visit_count")
        )
        .join(Clinic, VisitHistory.clinic_id == Clinic.id)
    )
    if clinic_code:
        query = query.filter(Clinic.clinic_code == clinic_code)

    rows = (
        query.group_by(Clinic.clinic_code, Clinic.name, VisitHistory.hour_of_day)
        .order_by(Clinic.clinic_code, VisitHistory.hour_of_day)
        .all()
    )
    return [
        {
            "clinic_code": r.clinic_code,
            "clinic_name": r.clinic_name,
            "hour_of_day": r.hour_of_day,
            "visit_count": r.visit_count
        }
        for r in rows
    ]