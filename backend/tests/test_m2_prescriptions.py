from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from app.integrations.storage import LocalPrivateStorage
from app.modules.medication import router
from app.modules.medication.models import OcrJobs, PrescriptionItems, Prescriptions


def _user(client):
    email = f"{uuid4()}@example.test"
    credentials = {"email": email, "password": "prescription-test-password"}
    registration = client.post("/api/v1/auth/register", json={
        **credentials,
        "consent": {"version": "health-ai-v1", "scope": "HEALTH_DATA_AND_AI_PROCESSING", "is_accepted": True},
    })
    assert registration.status_code == 201
    login = client.post("/api/v1/auth/login", json=credentials)
    headers = {"Authorization": "Bearer " + login.json()["access_token"]}
    return UUID(client.get("/api/v1/auth/me", headers=headers).json()["id"]), headers


def test_save_reviewed_prescription_and_keep_history_private(client, db_session, tmp_path, monkeypatch):
    user_id, owner = _user(client)
    _, other = _user(client)
    guest = client.post(
        "/api/v1/guest-sessions", json={"consent_accepted": True, "consent_version": "guest-processing-v1"}
    ).json()
    guest_headers = {"X-Guest-Token": guest["guest_token"]}
    storage = LocalPrivateStorage(str(tmp_path))
    monkeypatch.setattr(router.ocr_service, "storage", storage)
    key = storage.put(b"private image fixture")
    row = Prescriptions(
        user_id=user_id, original_file_url=key, file_type="image/png", status="PENDING_REVIEW",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        raw_ocr_text="Private OCR data",
    )
    db_session.add(row)
    db_session.flush()
    job = OcrJobs(prescription_id=row.id, status="COMPLETED")
    db_session.add(job)
    db_session.commit()
    path = f"/api/v1/prescriptions/{row.id}"

    assert client.post(f"{path}/save", headers=owner).status_code == 409
    assert client.post(f"{path}/save", headers=guest_headers).status_code == 403
    assert client.get(path, headers=other).status_code == 404
    assert client.get(f"{path}/image", headers=other).status_code == 404
    assert client.get("/api/v1/prescriptions", headers=owner).json()["items"] == []

    review_url = f"/api/v1/ocr-jobs/{job.id}/review"
    review = {"items": [{"item_order": 1, "extracted_name": "Synthetic med", "unresolved": True}]}
    assert client.post(review_url, headers=owner, json=review).status_code == 200
    metadata = {"prescription_date": "2026-11-25", "healthcare_facility": "Test clinic"}
    response = client.post(f"{path}/save", headers=owner, json=metadata)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["status"] == "CONFIRMED"
    assert data["expires_at"] is None
    assert data["items"][0]["resolution_status"] == "UNRESOLVED_DRUG"
    assert "raw_ocr_text" not in data and "original_file_url" not in data
    assert client.post(f"{path}/save", headers=owner, json=metadata).json() == data
    assert client.post(f"{path}/save", headers=owner, json={"healthcare_facility": "Other"}).status_code == 409
    assert client.post(review_url, headers=owner, json=review).status_code == 409

    history = client.get("/api/v1/prescriptions?from=2026-11-25&to=2026-11-25", headers=owner).json()
    assert history["pagination"]["total"] == 1
    assert history["items"][0]["item_count"] == 1
    assert client.get("/api/v1/prescriptions", headers=other).json()["items"] == []
    image = client.get(f"{path}/image", headers=owner)
    assert image.content == b"private image fixture"
    assert image.headers["cache-control"] == "private, no-store"


def test_expired_draft_is_hidden_even_from_owner(client, db_session):
    user_id, owner = _user(client)
    row = Prescriptions(
        user_id=user_id, source_type="MANUAL_ENTRY", status="PENDING_REVIEW",
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    db_session.add(row)
    db_session.flush()
    db_session.add(PrescriptionItems(
        prescription_id=row.id, extracted_name="Synthetic med", verification_status="EDITED_BY_USER",
    ))
    db_session.commit()
    path = f"/api/v1/prescriptions/{row.id}"
    assert client.get(path, headers=owner).status_code == 404
    assert client.post(f"{path}/save", headers=owner).status_code == 404
