import io
from uuid import UUID, uuid4
from datetime import datetime, timedelta, timezone
from PIL import Image
import pytest
from sqlalchemy.orm import Session

from app.integrations.providers import OcrProvider, PrescriptionOcrProvider
from app.modules.auth.models import GuestSession, User
from app.modules.medication.models import Drugs, OcrJobItems, OcrJobs, Prescriptions
from app.workers.models import BackgroundJob
from app.services.ocr.scanner import extract_drugs_from_image, extract_full_prescription


@pytest.fixture(autouse=True)
def _force_mock_ai(monkeypatch):
    monkeypatch.setenv("USE_MOCK_AI", "True")


def make_dummy_jpeg() -> bytes:
    img = Image.new("RGB", (200, 200), color=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def make_dummy_png() -> bytes:
    img = Image.new("RGB", (200, 200), color=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def create_test_guest(client) -> str:
    res = client.post(
        "/api/v1/guest-sessions",
        json={"consent_accepted": True, "consent_version": "guest-processing-v1"},
    )
    assert res.status_code == 201, res.text
    return res.json()["guest_token"]


def test_ocr_provider_protocol_conformance():
    provider = PrescriptionOcrProvider(use_mock=True)
    assert isinstance(provider, OcrProvider)
    result = provider.extract(make_dummy_jpeg())
    assert isinstance(result, list)
    assert len(result) > 0
    assert "raw_name" in result[0]
    assert "confidence" in result[0]


def test_ocr_scanner_service():
    jpeg_bytes = make_dummy_jpeg()
    data = extract_full_prescription(jpeg_bytes, use_mock=True)
    assert len(data.medications) >= 4
    assert any("Omeprazole" in med.drug_name for med in data.medications)

    raw_items = extract_drugs_from_image(jpeg_bytes)
    assert len(raw_items) >= 4
    assert any("Omeprazole" in item["raw_name"] for item in raw_items)


def test_paddle_v3_result_is_converted_to_backend_line_contract(monkeypatch):
    from types import SimpleNamespace
    from app.services.ocr import ocr

    class FakePaddleOCR:
        def __init__(self, **kwargs):
            assert kwargs["lang"] == "vi"
            assert kwargs["device"] == "cpu"

        def predict(self, input):
            return [SimpleNamespace(json={"res": {
                "rec_texts": ["1. Paracetamol 500mg"],
                "rec_scores": [0.91],
                "rec_boxes": [[1, 2, 30, 12]],
            }})]

    monkeypatch.setattr(ocr, "HAS_PADDLE", True)
    monkeypatch.setattr(ocr, "PaddleOCR", FakePaddleOCR, raising=False)
    engine = ocr.PrintedOCREngine(use_mock=False)
    lines = engine.extract_lines(make_dummy_jpeg())
    assert lines == [{
        "text": "1. Paracetamol 500mg",
        "confidence": 0.91,
        "bbox": [1, 2, 30, 12],
    }]


def test_missing_paddle_fails_instead_of_returning_mock(monkeypatch):
    from app.services.ocr import ocr

    monkeypatch.setattr(ocr, "HAS_PADDLE", False)
    with pytest.raises(RuntimeError, match="PaddleOCR is unavailable"):
        ocr.PrintedOCREngine(use_mock=False)


def test_gemini_errors_are_not_converted_to_mock(monkeypatch):
    import requests
    from app.services.ocr.vision_model import VisionModelEngine

    engine = VisionModelEngine(provider="gemini", api_key="test-key", use_mock=False)
    monkeypatch.setattr(engine, "_call_gemini", lambda image: (_ for _ in ()).throw(requests.ConnectionError("Gemini unavailable")))
    with pytest.raises(requests.ConnectionError):
        engine.analyze_image(make_dummy_jpeg())


def test_gemini_provider_requires_api_key(monkeypatch):
    from app.services.ocr.vision_model import VisionModelEngine

    monkeypatch.setattr("app.services.ocr.vision_model._resolve_gemini_api_key", lambda: "")
    engine = VisionModelEngine(provider="gemini", use_mock=False)
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY is required"):
        engine.analyze_image(make_dummy_jpeg())


def test_expired_prescription_image_is_enqueued_for_private_file_deletion(db_session, monkeypatch):
    from app.modules.medication.models import OcrJobs
    from app.workers import runner

    prescription = Prescriptions(
        id=uuid4(), is_guest=True, original_file_url="a" * 32,
        status="PENDING_REVIEW", expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
    )
    db_session.add(prescription)
    db_session.flush()
    db_session.add(OcrJobs(
        id=uuid4(), prescription_id=prescription.id, status="COMPLETED",
    ))
    db_session.commit()
    monkeypatch.setattr(runner, "SessionLocal", lambda: Session(bind=db_session.get_bind()))

    runner._queue_expired_prescription_files()

    db_session.expire_all()
    assert db_session.get(Prescriptions, prescription.id).original_file_url is None
    delete_job = db_session.query(BackgroundJob).filter_by(kind="DELETE_FILE").one()
    assert delete_job.payload == {"storage_key": "a" * 32}


def test_ocr_upload_unauthorized_without_principal(client):
    response = client.post(
        "/api/v1/prescriptions/ocr",
        files={"image_file": ("prescription.jpg", make_dummy_jpeg(), "image/jpeg")},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "AUTH_REQUIRED"


def test_ocr_upload_invalid_mime_type_and_empty(client, db_session):
    token = create_test_guest(client)

    # Test empty file
    res_empty = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": token},
        files={"image_file": ("empty.jpg", b"", "image/jpeg")},
    )
    assert res_empty.status_code == 422

    # Test invalid file (text file disguised as jpeg)
    res_invalid = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": token},
        files={"image_file": ("test.txt", b"plain text content", "text/plain")},
    )
    assert res_invalid.status_code == 415


def test_ocr_upload_with_guest_and_polling(client, db_session, monkeypatch):
    from datetime import datetime, timezone
    # Seed a drug for candidate matching
    drug = Drugs(
        id=uuid4(),
        brand_name="Omeprazole 20mg",
        normalized_brand_name="omeprazole 20mg",
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(drug)
    db_session.commit()

    token = create_test_guest(client)

    # Upload valid JPEG image
    upload_res = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": token},
        files={"image_file": ("prescription.jpg", make_dummy_jpeg(), "image/jpeg")},
    )
    assert upload_res.status_code == 202
    body = upload_res.json()
    assert "prescription_id" in body
    assert "job_id" in body
    assert body["job_status"] == "PENDING"
    assert body["expires_at"] is not None
    assert body["items"] == []

    job_id = body["job_id"]
    from app.modules.medication import service as medication_service
    from app.modules.medication.service import MedicationOcrService
    from app.services.ocr.schemas import MedicationItem, PrescriptionData
    observed = {}

    def engine_boundary(image_bytes, mode, use_mock):
        observed.update(mode=mode, use_mock=use_mock, image_bytes=image_bytes)
        return PrescriptionData(medications=[
            MedicationItem(drug_name="Omeprazole", strength="20mg", confidence=0.95),
            MedicationItem(drug_name="Amlodipine", strength="5mg", confidence=0.91),
            MedicationItem(drug_name="Simvastatin", strength="10mg", confidence=0.89),
            MedicationItem(drug_name="Metformin", strength="500mg", confidence=0.87),
        ])

    monkeypatch.setattr(medication_service, "extract_full_prescription", engine_boundary)
    MedicationOcrService().process_ocr_job(UUID(job_id), db_session)
    assert observed["use_mock"] is False
    assert observed["image_bytes"]

    assert upload_res.headers.get("location") == f"/api/v1/ocr-jobs/{job_id}"

    # Poll OCR job result
    poll_res = client.get(
        f"/api/v1/ocr-jobs/{job_id}",
        headers={"X-Guest-Token": token},
    )
    assert poll_res.status_code == 200
    poll_body = poll_res.json()
    assert poll_body["status"] == "COMPLETED"
    assert poll_body["started_at"] is not None
    assert poll_body["completed_at"] is not None
    assert poll_body["created_at"] is not None
    assert poll_body["error"] is None
    assert len(poll_body["items"]) >= 4
    assert "route" in poll_body["items"][0]

    # Verify drug candidate resolution
    omeprazole_item = next(
        (it for it in poll_body["items"] if "Omeprazole" in it["extracted_name"]),
        None,
    )
    assert omeprazole_item is not None
    assert omeprazole_item["candidate_drug_id"] == str(drug.id)
    assert omeprazole_item["resolution_status"] in ("MATCHED", "AMBIGUOUS")

    review_res = client.post(
        f"/api/v1/ocr-jobs/{job_id}/review",
        headers={"X-Guest-Token": token},
        json={"items": [{
            "source_ocr_item_id": omeprazole_item["id"],
            "item_order": 1,
            "extracted_name": "Omeprazole",
            "extracted_strength": "20mg",
            "confidence": 0.95,
            "unresolved": False,
        }]},
    )
    assert review_res.status_code == 200
    assert review_res.json()["saved_items"] == 1


def test_ocr_job_ownership_boundary(client, db_session):
    token1 = create_test_guest(client)
    token2 = create_test_guest(client)

    # Guest 1 uploads prescription
    upload_res = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": token1},
        files={"image_file": ("rx.png", make_dummy_png(), "image/png")},
    )
    job_id = upload_res.json()["job_id"]

    # Guest 2 tries to access Guest 1's job -> 404 RESOURCE_NOT_FOUND
    res_forbidden = client.get(
        f"/api/v1/ocr-jobs/{job_id}",
        headers={"X-Guest-Token": token2},
    )
    assert res_forbidden.status_code == 404
    assert res_forbidden.json()["error"]["code"] == "RESOURCE_NOT_FOUND"


def test_queued_ocr_rechecks_guest_consent_before_model_call(client, db_session, tmp_path, monkeypatch):
    from app.integrations.storage import LocalPrivateStorage
    from app.modules.medication import router as med_router
    from app.modules.medication import service as med_service
    from app.modules.auth.router import AuthError

    storage = LocalPrivateStorage(str(tmp_path))
    monkeypatch.setattr(med_router.ocr_service, "storage", storage)
    token = create_test_guest(client)
    response = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": token},
        files={"image_file": ("rx.jpg", make_dummy_jpeg(), "image/jpeg")},
    )
    assert response.status_code == 202
    guest = db_session.query(GuestSession).one()
    guest.consent_accepted = False
    db_session.commit()

    def should_not_run(*args, **kwargs):
        pytest.fail("OCR model ran after guest consent was revoked")

    monkeypatch.setattr(med_service, "extract_full_prescription", should_not_run)
    with pytest.raises(AuthError):
        med_router.ocr_service.process_ocr_job(UUID(response.json()["job_id"]), db_session)

    stored_key = db_session.query(Prescriptions).one().original_file_url
    storage.delete(stored_key)


def test_provider_forwards_mode_and_use_mock(monkeypatch):
    from app.services.ocr import scanner

    captured = {}

    def fake_extract_full(image_bytes, mode="vlm", use_mock=None):
        captured["mode"] = mode
        captured["use_mock"] = use_mock
        from app.services.ocr.schemas import PrescriptionData
        return PrescriptionData(raw_text="demo", medications=[])

    monkeypatch.setattr(scanner, "extract_full_prescription", fake_extract_full)

    provider = PrescriptionOcrProvider(mode="ocr", use_mock=False)
    assert provider.extract(b"fake-bytes") == []
    assert captured == {"mode": "ocr", "use_mock": False}


def test_user_ai_consent_enforced_before_upload(client, db_session):
    from datetime import datetime, timezone
    from app.core.security import create_access_token
    from app.modules.auth.models import UserConsent

    user = User(
        id=uuid4(),
        email="ocr-consent@example.test",
        password_hash="unused",
        role="USER",
        status="ACTIVE",
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(user)
    db_session.commit()

    headers = {"Authorization": f"Bearer {create_access_token({'sub': str(user.id)})}"}

    # User without consent -> 403 CONSENT_REQUIRED
    res_no_consent = client.post(
        "/api/v1/prescriptions/ocr",
        headers=headers,
        files={"image_file": ("rx.jpg", make_dummy_jpeg(), "image/jpeg")},
    )
    assert res_no_consent.status_code == 403
    assert res_no_consent.json()["error"]["code"] == "CONSENT_REQUIRED"

    # Grant consent -> 202 Accepted
    consent = UserConsent(
        id=uuid4(),
        user_id=user.id,
        consent_version="health-ai-v1",
        scope="HEALTH_DATA_AND_AI_PROCESSING",
        is_accepted=True,
        consented_at=datetime.now(timezone.utc),
    )
    db_session.add(consent)
    db_session.commit()

    res_ok = client.post(
        "/api/v1/prescriptions/ocr",
        headers=headers,
        files={"image_file": ("rx.jpg", make_dummy_jpeg(), "image/jpeg")},
    )
    assert res_ok.status_code == 202

    # Revoke consent -> 403 CONSENT_REQUIRED
    consent.revoked_at = datetime.now(timezone.utc)
    db_session.commit()

    res_revoked = client.post(
        "/api/v1/prescriptions/ocr",
        headers=headers,
        files={"image_file": ("rx.jpg", make_dummy_jpeg(), "image/jpeg")},
    )
    assert res_revoked.status_code == 403
    assert res_revoked.json()["error"]["code"] == "CONSENT_REQUIRED"


def test_corrupt_and_oversized_image_rejected(client, db_session):
    token = create_test_guest(client)

    # Corrupt JPEG (valid magic header, truncated/invalid body) -> 422
    res_corrupt = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": token},
        files={"image_file": ("corrupt.jpg", b"\xff\xd8\xff\xe0not-a-valid-jpeg", "image/jpeg")},
    )
    assert res_corrupt.status_code == 422

    # Oversized payload (> 10 MiB) -> 413
    oversized = b"\xff\xd8\xff" + (b"\x00" * (10 * 1024 * 1024 + 100))
    res_large = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": token},
        files={"image_file": ("huge.jpg", oversized, "image/jpeg")},
    )
    assert res_large.status_code == 413


def test_failed_ocr_persists_failure_and_queues_private_file_cleanup(client, db_session, tmp_path, monkeypatch):
    from app.integrations.storage import LocalPrivateStorage
    from app.modules.medication import router as med_router
    from app.modules.medication import service as med_service

    storage = LocalPrivateStorage(str(tmp_path))
    monkeypatch.setattr(med_router.ocr_service, "storage", storage)

    def boom(*args, **kwargs):
        raise RuntimeError("INTERNAL_SECRET_DB_PASSWORD_LEAK")

    monkeypatch.setattr(med_service, "extract_full_prescription", boom)

    token = create_test_guest(client)
    res = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": token},
        files={"image_file": ("rx.jpg", make_dummy_jpeg(), "image/jpeg")},
    )

    assert res.status_code == 202
    queued_job_id = res.json()["job_id"]
    monkeypatch.setattr(med_router.ocr_service, "storage", storage)
    with pytest.raises(RuntimeError, match="INTERNAL_SECRET_DB_PASSWORD_LEAK"):
        med_router.ocr_service.process_ocr_job(UUID(queued_job_id), db_session)

    bg_job = db_session.query(BackgroundJob).filter_by(kind="PROCESS_OCR").one()
    failed_job_id = db_session.query(OcrJobs).one().id
    from app.workers import runner
    monkeypatch.setattr(runner, "engine", db_session.get_bind())
    monkeypatch.setattr(runner, "LocalPrivateStorage", lambda root: storage)
    runner._record_failure(
        {"id": str(bg_job.id), "kind": bg_job.kind, "payload": {"ocr_job_id": failed_job_id.hex},
         "attempts": 3, "max_attempts": 3},
        retry=False,
    )

    db_session.expire_all()
    assert len(list(tmp_path.iterdir())) == 1
    delete_job = db_session.query(BackgroundJob).filter_by(kind="DELETE_FILE").one()
    assert delete_job.payload["storage_key"] == next(tmp_path.iterdir()).name
    failed_rx = db_session.query(Prescriptions).first()
    failed_job = db_session.query(OcrJobs).first()
    assert failed_rx is not None
    assert failed_rx.status == "FAILED"
    assert failed_rx.original_file_url is None
    assert failed_job is not None
    assert failed_job.status == "FAILED"
    assert failed_job.error_message == "OCR_PROCESSING_FAILED"
    assert "INTERNAL_SECRET_DB_PASSWORD_LEAK" not in (failed_job.error_message or "")

    # Polling failed job must return 200 with structured error object
    poll_failed = client.get(
        f"/api/v1/ocr-jobs/{failed_job.id}",
        headers={"X-Guest-Token": token},
    )
    assert poll_failed.status_code == 200
    failed_payload = poll_failed.json()
    assert failed_payload["status"] == "FAILED"
    assert failed_payload["error"] == {
        "code": "OCR_PROCESSING_FAILED",
        "message": "Không thể xử lý nhận dạng đơn thuốc",
    }


def test_exif_gps_metadata_is_stripped_before_storage(client, db_session, tmp_path, monkeypatch):
    from app.integrations.storage import LocalPrivateStorage
    from app.modules.medication import router as med_router

    storage = LocalPrivateStorage(str(tmp_path))
    monkeypatch.setattr(med_router.ocr_service, "storage", storage)

    img = Image.new("RGB", (200, 200), color=(255, 255, 255))
    exif = img.getexif()
    exif[0x010E] = "Patient secret note"
    exif[0x8825] = {1: "N", 2: (10.0, 45.0, 0.0), 3: "E", 4: (106.0, 40.0, 0.0)}
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())
    raw_with_exif = buf.getvalue()

    with Image.open(io.BytesIO(raw_with_exif)) as before:
        assert len(before.getexif()) > 0

    token = create_test_guest(client)
    res = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": token},
        files={"image_file": ("gps.jpg", raw_with_exif, "image/jpeg")},
    )
    assert res.status_code == 202

    stored_rx = db_session.query(Prescriptions).one()
    stored_bytes = storage.read(stored_rx.original_file_url)
    with Image.open(io.BytesIO(stored_bytes)) as after:
        assert len(after.getexif()) == 0


def test_generic_name_matching_and_lasa_safety_guard(db_session):
    from app.modules.medication.service import MedicationOcrService
    from app.services.ocr.schemas import MedicationItem

    now = datetime.now(timezone.utc)
    panadol = Drugs(
        id=uuid4(),
        brand_name="Panadol Extra",
        normalized_brand_name="panadol extra",
        generic_name="Paracetamol",
        strength="500mg",
        created_at=now,
    )
    flucofast = Drugs(
        id=uuid4(),
        brand_name="Flucofast",
        normalized_brand_name="flucofast",
        generic_name="Fluconazole",
        strength="150mg",
        created_at=now,
    )
    db_session.add_all([panadol, flucofast])
    db_session.commit()

    # 1. Generic name match ("Paracetamol") must resolve to MATCHED
    cand_id, status, _ = MedicationOcrService._resolve_drug_entity(
        MedicationItem(drug_name="Paracetamol", strength="500mg"),
        db_session,
    )
    assert status == "MATCHED"
    assert cand_id == panadol.id

    # 2. LASA safety guard: "GLUCOFAST" (Metformin) vs "Flucofast" (Fluconazole) must NOT auto-MATCH
    lasa_id, lasa_status, lasa_cands = MedicationOcrService._resolve_drug_entity(
        MedicationItem(drug_name="GLUCOFAST", strength="850mg"),
        db_session,
    )
    assert lasa_status == "AMBIGUOUS"
    assert lasa_id is None
    assert len(lasa_cands) == 1


def test_parse_compound_strength_and_multiline_dosage():
    from app.services.ocr.extraction import parse_ocr_lines_to_prescription

    lines = [
        {"text": "1) RENAPRIL 5MG 5mg", "confidence": 0.95},
        {"text": "SL: 28 Viên", "confidence": 0.95},
        {"text": "Ghi chú Uống:", "confidence": 0.95},
        {"text": "Sáng 1 Viên", "confidence": 0.95},
        {"text": "3) HOẠT HUYẾT DƯỠNG NÃO 150mg+20mg", "confidence": 0.95},
        {"text": "SL: 20 Viên", "confidence": 0.95},
        {"text": "Tối 2 Viên", "confidence": 0.95},
        {"text": "Cộng khoản: 3 khoản", "confidence": 0.95},
    ]
    parsed = parse_ocr_lines_to_prescription(lines)
    assert len(parsed.medications) == 2
    assert parsed.medications[0].drug_name == "RENAPRIL"
    assert parsed.medications[0].quantity == 28
    assert "Sáng 1 Viên" in (parsed.medications[0].instructions or "")
    assert parsed.medications[1].drug_name == "HOẠT HUYẾT DƯỠNG NÃO"
    assert parsed.medications[1].strength == "150mg+20mg"
    assert parsed.medications[1].quantity == 20
    assert "Tối 2 Viên" in (parsed.medications[1].instructions or "")
    assert "Cộng khoản" not in (parsed.medications[1].instructions or "")

def test_m2_01_to_07_parser_bugfixes():
    from app.services.ocr.extraction import parse_medication_line, parse_ocr_lines_to_prescription

    # M2-01: không cắt "2 giọt" / "5 gói" thành "2g" / "5g"
    assert parse_medication_line("1. Siro ho - 2 giọt/ngày").strength is None
    assert parse_medication_line("1. Smecta - 5 gói").strength is None

    # M2-02: hàm lượng phối hợp "500/125mg"
    m2 = parse_medication_line("1. Augmentin 500/125mg - SL: 10 viên")
    assert m2.drug_name == "Augmentin"
    assert m2.strength == "500/125mg"

    # M2-03: không đọc nhầm "Sáng 1 viên, Chiều 1 viên" thành quantity=1
    m3 = parse_medication_line("1. Panadol 500mg - Sáng 1 viên, Chiều 1 viên")
    assert m3.quantity is None
    assert m3.unit is None

    # M2-04: "SL: 0 viên" không crash ValidationError(ge=1)
    m4 = parse_medication_line("1. Panadol 500mg - SL: 0 viên")
    assert m4.quantity is None

    # M2-05: địa chỉ, tuổi, lời dặn đánh số không thành thuốc giả
    rx = parse_ocr_lines_to_prescription([
        {"text": "123 Nguyễn Văn Cừ", "confidence": 0.9},
        {"text": "35 tuổi", "confidence": 0.9},
        {"text": "1. Panadol 500mg - SL: 10 viên", "confidence": 0.95},
        {"text": "Lời dặn:", "confidence": 0.95},
        {"text": "1. Kiêng đồ cay", "confidence": 0.9},
        {"text": "2. Uống nhiều nước", "confidence": 0.9},
    ])
    assert [m.drug_name for m in rx.medications] == ["Panadol"]

    # M2-06 & M2-07: giữ ngoặc hoạt chất, tách dấu "-", không vứt extra_parts
    m67 = parse_medication_line("1. Augmentin (Amoxicillin + Clavulanic) 625mg- SL: 10 viên - Uống sau ăn")
    assert m67.drug_name == "Augmentin (Amoxicillin + Clavulanic)"
    assert m67.strength == "625mg"
    assert m67.quantity == 10
    assert m67.instructions == "Uống sau ăn"

    m6b = parse_medication_line("1. Omeprazole 20mg (uống trước ăn) - Sáng 1 viên")
    assert "uống trước ăn" in (m6b.instructions or "")
    assert "Sáng 1 viên" in (m6b.instructions or "")


def test_m2_08_09_process_ocr_job_edge_cases(client, db_session, tmp_path, monkeypatch):
    from app.integrations.storage import LocalPrivateStorage
    from app.modules.medication import router as med_router, service as med_service
    from app.services.ocr.schemas import MedicationItem, PrescriptionData

    storage = LocalPrivateStorage(str(tmp_path))
    monkeypatch.setattr(med_router.ocr_service, "storage", storage)
    token = create_test_guest(client)

    # Case 1 (M2-08): 0 thuốc -> job.confidence phải là 0.0 (không phải 1.0)
    monkeypatch.setattr(
        med_service,
        "extract_full_prescription",
        lambda *a, **kw: PrescriptionData(raw_text="blank", medications=[]),
    )
    res_empty = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": token},
        files={"image_file": ("empty.jpg", make_dummy_jpeg(), "image/jpeg")},
    )
    job_empty_id = UUID(res_empty.json()["job_id"])
    med_router.ocr_service.process_ocr_job(job_empty_id, db_session)
    assert float(db_session.get(OcrJobs, job_empty_id).confidence) == 0.0

    # Case 2 (M2-08 + M2-09): unit=None vẫn giữ quantity="10"; chuỗi dài bị cắt <= 255/100
    monkeypatch.setattr(
        med_service,
        "extract_full_prescription",
        lambda *a, **kw: PrescriptionData(
            facility_name="F" * 300,
            raw_text="raw",
            medications=[MedicationItem(drug_name="D" * 300, strength="S" * 150, quantity=10, unit=None)],
        ),
    )
    res_long = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": token},
        files={"image_file": ("long.jpg", make_dummy_jpeg(), "image/jpeg")},
    )
    job_long_id = UUID(res_long.json()["job_id"])
    med_router.ocr_service.process_ocr_job(job_long_id, db_session)

    job_long = db_session.get(OcrJobs, job_long_id)
    rx_long = db_session.get(Prescriptions, job_long.prescription_id)
    item = db_session.query(OcrJobItems).filter_by(ocr_job_id=job_long_id).one()
    assert len(rx_long.healthcare_facility) == 255
    assert len(item.extracted_name) == 255
    assert len(item.extracted_strength) == 100
    assert item.extracted_dosage == "10"


def test_m2_24_25_png_palette_and_pixel_bomb_rejection(monkeypatch):
    from starlette.exceptions import HTTPException
    from app.modules.medication import service as med_service

    # M2-25: PNG mode="P" (red palette) must not turn black after sanitize
    pal_img = Image.new("P", (8, 8))
    pal_img.putpalette([255, 0, 0] + [0] * (256 * 3 - 3))
    buf = io.BytesIO()
    pal_img.save(buf, format="PNG")
    mime, sanitized = med_service.MedicationOcrService.sanitize_image_bytes(buf.getvalue())
    assert mime == "image/png"
    with Image.open(io.BytesIO(sanitized)) as out:
        assert out.mode == "RGB"
        assert out.getpixel((0, 0)) == (255, 0, 0)

    # M2-24: Oversized pixel dimensions rejected with 422 before full decode
    monkeypatch.setattr(med_service, "MAX_IMAGE_PIXELS", 100)
    big_buf = io.BytesIO()
    Image.new("RGB", (20, 20), color=(255, 255, 255)).save(big_buf, format="PNG")
    with pytest.raises(HTTPException) as exc_info:
        med_service.MedicationOcrService.sanitize_image_bytes(big_buf.getvalue())
    assert exc_info.value.status_code == 422


def test_m2_18_ilike_wildcard_escape(db_session):
    from app.modules.medication.service import MedicationOcrService

    db_session.add(
        Drugs(
            id=uuid4(),
            brand_name="Panadol Extra",
            normalized_brand_name="panadol extra",
            generic_name="Paracetamol",
            created_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()
    # Wildcard-only input must not match every drug in the catalog
    assert MedicationOcrService._query_candidate_drugs(db_session, "%%%") == []
    assert MedicationOcrService._query_candidate_drugs(db_session, "___") == []


def test_chg04_user_vs_guest_ttl_and_runner_guest_filter(client, db_session, tmp_path, monkeypatch):
    from app.integrations.storage import LocalPrivateStorage
    from app.modules.auth.models import User, UserConsent
    from app.core.security import create_access_token, get_password_hash
    from app.modules.medication import router as med_router
    from app.workers import runner

    storage = LocalPrivateStorage(str(tmp_path))
    monkeypatch.setattr(med_router.ocr_service, "storage", storage)

    # Create USER with AI consent
    now = datetime.now(timezone.utc)
    user = User(
        id=uuid4(),
        email="ttl-user@vitap.vn",
        password_hash=get_password_hash("StrongPass123!"),
        role="USER",
        status="ACTIVE",
        created_at=now,
    )
    db_session.add(user)
    db_session.flush()
    db_session.add(UserConsent(
        id=uuid4(),
        user_id=user.id,
        consent_version="health-ai-v1",
        scope="HEALTH_DATA_AND_AI_PROCESSING",
        is_accepted=True,
        consented_at=now,
    ))
    db_session.commit()

    access = create_access_token({"sub": str(user.id), "role": "USER"})
    res_user = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"Authorization": f"Bearer {access}"},
        files={"image_file": ("u.jpg", make_dummy_jpeg(), "image/jpeg")},
    )
    assert res_user.status_code == 202
    assert res_user.json()["expires_at"] is None

    # Guest upload still gets 24h expires_at
    guest_token = create_test_guest(client)
    res_guest = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": guest_token},
        files={"image_file": ("g.jpg", make_dummy_jpeg(), "image/jpeg")},
    )
    assert res_guest.status_code == 202
    assert res_guest.json()["expires_at"] is not None

    # Even if a USER prescription has a past expires_at, runner must NOT purge it (only is_guest=True)
    user_rx = db_session.get(Prescriptions, UUID(res_user.json()["prescription_id"]))
    user_rx.expires_at = now - timedelta(hours=2)
    db_session.query(OcrJobs).filter_by(prescription_id=user_rx.id).update({"status": "COMPLETED"})
    db_session.commit()

    monkeypatch.setattr(runner, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)
    runner._queue_expired_prescription_files()
    db_session.refresh(user_rx)
    assert user_rx.original_file_url is not None


def test_chg05_rate_limit_proxy_ip_and_audit_logs(client, db_session, tmp_path, monkeypatch):
    from app.core.config import settings
    from app.integrations.storage import LocalPrivateStorage
    from app.modules.medication import router as med_router
    from app.modules.medication.models import AuditLogs
    from app.shared.rate_limit import reset_rate_limits

    storage = LocalPrivateStorage(str(tmp_path))
    monkeypatch.setattr(med_router.ocr_service, "storage", storage)
    monkeypatch.setattr(settings, "GUEST_SESSION_RATE_LIMIT_PER_MINUTE", 2)
    body = {"consent_accepted": True, "consent_version": "guest-processing-v1"}

    # Default TRUST_PROXY_HEADERS=False: spoofed X-Forwarded-For must NOT bypass rate limit
    assert settings.TRUST_PROXY_HEADERS is False
    assert client.post("/api/v1/guest-sessions", json=body, headers={"X-Forwarded-For": "198.51.100.1"}).status_code == 201
    assert client.post("/api/v1/guest-sessions", json=body, headers={"X-Forwarded-For": "198.51.100.2"}).status_code == 201
    spoof_blocked = client.post("/api/v1/guest-sessions", json=body, headers={"X-Forwarded-For": "198.51.100.3"})
    assert spoof_blocked.status_code == 429
    assert spoof_blocked.json()["error"]["code"] == "RATE_LIMITED"

    # With TRUST_PROXY_HEADERS=True (behind 1-hop Caddy/Nginx): uses rightmost IP (proxy-appended)
    reset_rate_limits()
    monkeypatch.setattr(settings, "TRUST_PROXY_HEADERS", True)
    headers_a1 = {"X-Forwarded-For": "198.51.100.1, 203.0.113.10"}
    headers_a2 = {"X-Forwarded-For": "198.51.100.2, 203.0.113.10"}
    headers_b = {"X-Forwarded-For": "203.0.113.20"}

    assert client.post("/api/v1/guest-sessions", json=body, headers=headers_a1).status_code == 201
    assert client.post("/api/v1/guest-sessions", json=body, headers=headers_a2).status_code == 201
    limited = client.post("/api/v1/guest-sessions", json=body, headers=headers_a1)
    assert limited.status_code == 429
    assert "Retry-After" in limited.headers
    assert limited.json()["error"]["code"] == "RATE_LIMITED"
    # Different proxied client IP is NOT blocked
    res_b = client.post("/api/v1/guest-sessions", json=body, headers=headers_b)
    assert res_b.status_code == 201

    # OCR upload records AuditLogs with rightmost proxied IP
    up = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": res_b.json()["guest_token"], **headers_b},
        files={"image_file": ("a.jpg", make_dummy_jpeg(), "image/jpeg")},
    )
    assert up.status_code == 202
    audit = db_session.query(AuditLogs).filter_by(action="OCR_UPLOAD").one()
    assert audit.ip_address == "203.0.113.20"


def test_m2_16_bbox_merge_and_m2_20_mini_importer(db_session, tmp_path):
    from app.services.ocr.extraction import parse_ocr_lines_to_prescription
    from data_seed.import_m2_v1 import import_m2_dataset

    # M2-16: merged bbox from PaddleOCR polygon lines
    parsed = parse_ocr_lines_to_prescription([
        {"text": "1. Panadol 500mg", "confidence": 0.95, "bbox": [[10, 20], [110, 20], [110, 40], [10, 40]]},
        {"text": "SL: 10 Viên", "confidence": 0.90, "bbox": [[12, 45], [90, 45], [90, 65], [12, 65]]},
    ])
    assert len(parsed.medications) == 1
    assert parsed.medications[0].bbox == {"x": 10.0, "y": 20.0, "width": 100.0, "height": 45.0}
    assert parsed.medications[0].field_confidences == {"overall": 0.925}

    # M2-20: idempotent importer handles truncation, null amount/unit, and canonical DDI order
    (tmp_path / "sources.json").write_text(
        '{"sources":[{"source_id":"s1","source_name":"DAV","source_version":"1.0"}]}',
        encoding="utf-8",
    )
    (tmp_path / "ingredients.csv").write_text(
        "external_id,inn_name\ninn:1,Clopidogrel\ninn:2,Omeprazole\n",
        encoding="utf-8",
    )
    long_brand = "B" * 300
    (tmp_path / "drugs.csv").write_text(
        f"external_id,brand_name,dosage_form,manufacturer,origin_country,registration_number,source_id\n"
        f"d:1,{long_brand},{'F'*120},{'M'*300},VN,REG1,s1\n"
        f"d:2,Losec 20mg,Capsule,Astra,SE,REG2,s1\n",
        encoding="utf-8",
    )
    (tmp_path / "drug_ingredients.csv").write_text(
        "drug_external_id,ingredient_external_id,strength_raw,amount,unit\n"
        "d:1,inn:1,75mg,,\n"
        "d:2,inn:2,20mg,20,mg\n",
        encoding="utf-8",
    )
    (tmp_path / "ddi_rules.csv").write_text(
        "external_id,ingredient_a_external_id,ingredient_b_external_id,severity,description,mechanism,recommendation,source_id,evidence_locator\n"
        "r:1,inn:2,inn:1,MAJOR,Test DDI,,,s1,ddinter_A.csv#L2\n",
        encoding="utf-8",
    )
    first = import_m2_dataset(db_session, tmp_path)
    assert first["drugs"] == 2
    assert first["drug_ingredients"] == 2
    assert first["ddi_rules"] == 1
    assert first["truncated_brand_name"] == 1
    assert first.get("ddi_missing_evidence_locator", 0) == 0
    # Imported rule must be accepted by check_interactions() as INTERACTION_FOUND
    from app.modules.medication.interaction_schemas import InteractionCheck, InteractionSelection
    from app.modules.medication.interactions import check_interactions
    from app.shared.principal import Principal
    from data_seed.import_m2_v1 import deterministic_uuid

    report = check_interactions(
        db_session,
        InteractionCheck(items=[
            InteractionSelection(selection_id="s1", drug_id=deterministic_uuid("d:1")),
            InteractionSelection(selection_id="s2", drug_id=deterministic_uuid("d:2")),
        ]),
        Principal("PUBLIC", None),
    )
    assert report.pairs[0].status.value == "INTERACTION_FOUND"
    assert report.pairs[0].highest_severity == "MAJOR"
    # Re-run is idempotent (0 new rows)
    second = import_m2_dataset(db_session, tmp_path)
    assert second.get("drugs", 0) == 0
    assert second.get("ddi_rules", 0) == 0


def test_m2_17_strength_conflict_blocking_and_vietnamese_folding(db_session):
    from app.modules.medication.service import MedicationOcrService
    from app.services.ocr.schemas import MedicationItem

    now = datetime.now(timezone.utc)
    db_session.add(
        Drugs(
            id=uuid4(),
            brand_name="Đông trùng hạ thảo",
            normalized_brand_name="đông trùng hạ thảo",
            generic_name="Cordyceps",
            strength="500mg",
            created_at=now,
        )
    )
    db_session.commit()

    # Diacritic-folded match with matching strength -> MATCHED
    cand_ok, status_ok, _ = MedicationOcrService._resolve_drug_entity(
        MedicationItem(drug_name="Dong trung ha thao", strength="500mg"),
        db_session,
    )
    assert status_ok == "MATCHED" and cand_ok is not None

    # Strength conflict (500mg vs 1000mg) -> blocked from auto-MATCHED, returns AMBIGUOUS + None
    cand_bad, status_bad, _ = MedicationOcrService._resolve_drug_entity(
        MedicationItem(drug_name="Dong trung ha thao", strength="1000mg"),
        db_session,
    )
    assert status_bad == "AMBIGUOUS" and cand_bad is None

    # Unit conflict (500mg vs 500mcg — 1000x dosage difference) -> AMBIGUOUS + None
    cand_unit, status_unit, _ = MedicationOcrService._resolve_drug_entity(
        MedicationItem(drug_name="Dong trung ha thao", strength="500mcg"),
        db_session,
    )
    assert status_unit == "AMBIGUOUS" and cand_unit is None

    # Tie-breaking: Panadol 1000mg inserted BEFORE Panadol 500mg; querying "Panadol" + "500mg" must pick 500mg
    pan_1000 = Drugs(
        id=uuid4(), brand_name="Panadol", normalized_brand_name="panadol",
        generic_name="Paracetamol", strength="1000mg", created_at=now,
    )
    pan_500 = Drugs(
        id=uuid4(), brand_name="Panadol", normalized_brand_name="panadol",
        generic_name="Paracetamol", strength="500mg", created_at=now,
    )
    db_session.add_all([pan_1000, pan_500])
    db_session.commit()
    cand_tie, status_tie, _ = MedicationOcrService._resolve_drug_entity(
        MedicationItem(drug_name="Panadol", strength="500mg"),
        db_session,
    )
    assert status_tie == "MATCHED" and cand_tie == pan_500.id


def test_chg07_m3_adapters_use_m2_services(db_session, monkeypatch):
    import asyncio
    from app.modules.ai_assistant import adapters as ai_adapters
    from app.modules.medication.models import DrugIngredients, Ingredients

    now = datetime.now(timezone.utc)
    ing = Ingredients(id=uuid4(), name="Paracetamol", normalized_name="paracetamol", created_at=now)
    drug = Drugs(
        id=uuid4(),
        brand_name="Panadol 500mg",
        normalized_brand_name="panadol 500mg",
        generic_name="Paracetamol",
        strength="500mg",
        created_at=now,
    )
    db_session.add_all([ing, drug])
    db_session.flush()
    db_session.add(DrugIngredients(drug_id=drug.id, ingredient_id=ing.id))
    db_session.commit()

    monkeypatch.setattr(ai_adapters, "SessionLocal", lambda: Session(bind=db_session.get_bind()))

    res = asyncio.run(ai_adapters.DrugEntityResolverAdapter().resolve_drug_entity("Panadol", "500mg"))
    assert res.resolution_status == "MATCHED"
    assert res.candidate_drug_id == drug.id

    summaries = asyncio.run(ai_adapters.DrugDirectoryAdapter().get_drug_summaries([drug.id]))
    assert summaries[drug.id].name == "Panadol 500mg"
    assert summaries[drug.id].ingredient_names == ("Paracetamol",)

    # InteractionCheckerAdapter test
    from app.modules.ai_assistant.integration import DrugSelection
    from app.modules.medication.models import DrugInteractions, DrugSources

    src = DrugSources(id=uuid4(), source_name="DDInter", version="1.0", updated_at=now)
    ing2 = Ingredients(id=uuid4(), name="Warfarin", normalized_name="warfarin", created_at=now)
    drug2 = Drugs(
        id=uuid4(), brand_name="Coumadin 5mg", normalized_brand_name="coumadin 5mg",
        generic_name="Warfarin", strength="5mg", created_at=now,
    )
    db_session.add_all([src, ing2, drug2])
    db_session.flush()
    db_session.add(DrugIngredients(drug_id=drug2.id, ingredient_id=ing2.id))
    a_id, b_id = (ing.id, ing2.id) if ing.id < ing2.id else (ing2.id, ing.id)
    db_session.add(DrugInteractions(
        id=uuid4(), ingredient_a_id=a_id, ingredient_b_id=b_id, severity="MODERATE",
        description="Test interaction", evidence_locator="ref#1", source_id=src.id, created_at=now,
    ))
    db_session.commit()

    principal = ai_adapters.AssistantPrincipal(user_id=uuid4())
    report = asyncio.run(
        ai_adapters.InteractionCheckerAdapter().check_drug_interactions(
            principal,
            [DrugSelection("s1", drug.id), DrugSelection("s2", drug2.id)],
        )
    )
    assert report["pairs"][0]["status"] == "INTERACTION_FOUND"
    assert report["pairs"][0]["highest_severity"] == "MODERATE"


def test_m2_31_save_ocr_review_blocks_overwrite_when_linked_to_m1_course(db_session):
    from starlette.exceptions import HTTPException
    from app.core.security import get_password_hash
    from app.modules.auth.models import User, UserConsent
    from app.modules.auth.router import Principal
    from app.modules.health.models import MedicationCourses
    from app.modules.medication.models import PrescriptionItems
    from app.modules.medication.schemas import OcrReviewItem, OcrReviewRequest
    from app.modules.medication.service import MedicationOcrService

    now = datetime.now(timezone.utc)
    user = User(
        id=uuid4(), email="fk-guard@vitap.vn", password_hash=get_password_hash("StrongPass123!"),
        role="USER", status="ACTIVE", created_at=now,
    )
    db_session.add(user)
    db_session.flush()
    db_session.add(UserConsent(
        id=uuid4(), user_id=user.id, consent_version="health-ai-v1",
        scope="HEALTH_DATA_AND_AI_PROCESSING", is_accepted=True, consented_at=now,
    ))
    rx = Prescriptions(
        id=uuid4(), user_id=user.id, is_guest=False, original_file_url="b" * 32,
        status="PENDING_REVIEW", source_type="IMAGE_UPLOAD", created_at=now,
    )
    db_session.add(rx)
    db_session.flush()
    job = OcrJobs(id=uuid4(), prescription_id=rx.id, status="COMPLETED", created_at=now)
    rx_item = PrescriptionItems(
        id=uuid4(), prescription_id=rx.id, extracted_name="Panadol",
        resolution_status="UNRESOLVED_DRUG", verification_status="VERIFIED_BY_USER", created_at=now,
    )
    db_session.add_all([job, rx_item])
    db_session.flush()
    db_session.add(MedicationCourses(
        id=uuid4(), user_id=user.id, prescription_item_id=rx_item.id,
        status="ACTIVE", created_at=now,
    ))
    db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        MedicationOcrService().save_ocr_review(
            job.id,
            Principal(kind="USER", id=user.id),
            OcrReviewRequest(items=[OcrReviewItem(item_order=1, extracted_name="Panadol", unresolved=True)]),
            db_session,
        )
    assert exc_info.value.status_code == 409


def test_resolve_bhyt_generic_brand_parenthetical_format(db_session):
    from app.modules.medication.service import MedicationOcrService
    from app.services.ocr.schemas import MedicationItem

    now = datetime.now(timezone.utc)
    met_id = uuid4()
    gold_id = uuid4()
    db_session.add_all([
        Drugs(
            id=met_id,
            brand_name="Metformin 500",
            normalized_brand_name="metformin 500",
            generic_name="Metformin",
            strength="500mg",
            created_at=now,
        ),
        Drugs(
            id=gold_id,
            brand_name="Golddicron",
            normalized_brand_name="golddicron",
            generic_name="Gliclazide",
            strength="30mg",
            created_at=now,
        ),
        Drugs(
            id=uuid4(),
            brand_name="Glisan 30 MR",
            normalized_brand_name="glisan 30 mr",
            generic_name="Gliclazide",
            strength="30mg",
            created_at=now,
        ),
    ])
    db_session.commit()

    cid1, st1, _ = MedicationOcrService._resolve_drug_entity(
        MedicationItem(drug_name="Metformin (Metformin 500)", strength="500mg"), db_session
    )
    assert st1 == "MATCHED"
    assert cid1 == met_id

    cid2, st2, _ = MedicationOcrService._resolve_drug_entity(
        MedicationItem(drug_name="Gliclazid (Golddicron)", strength="30mg"), db_session
    )
    assert st2 == "MATCHED"
    assert cid2 == gold_id

    # Strength conflict guard must still hold on Generic (Brand) format
    cid3, st3, _ = MedicationOcrService._resolve_drug_entity(
        MedicationItem(drug_name="Gliclazid (Golddicron)", strength="60mg"), db_session
    )
    assert st3 == "AMBIGUOUS"
    assert cid3 is None


def test_paddle_vietnamese_dosage_normalization():
    from app.services.ocr.extraction import parse_medication_line

    med = parse_medication_line(
        "1. Gliclazid (Golddicron) 30mg - SL: 30 Viên - Ung trực khi ăn : SÁNG 1 viên CHIU 1 viên, 2 ln/ngy"
    )
    assert med is not None
    assert med.drug_name == "Gliclazid (Golddicron)"
    assert med.strength == "30mg"
    assert med.quantity == 30
    assert med.instructions == "Uống trước khi ăn : SÁNG 1 viên CHIỀU 1 viên, 2 lần/ngày"


def test_vietocr_hybrid_guard_and_routing():
    from app.services.ocr.ocr import _accept_vietocr_text, _needs_vietocr

    # Pure numeric/date and clean high-conf CTC SL quantity boxes skip VietOCR;
    # low-conf SL lines and drug/Vietnamese text still run VietOCR
    assert _needs_vietocr("03/07/2019", 0.98) is False
    assert _needs_vietocr("1/1", 0.95) is False
    assert _needs_vietocr("03/07/2019", 0.70) is True
    assert _needs_vietocr("Hoạt huyết dưỡng não", 0.99) is True
    assert _needs_vietocr("SL: 34 Viên", 0.99) is False
    assert _needs_vietocr("SL: 34 Viên", 0.70) is True

    # Normal Vietnamese text accepted
    assert _accept_vietocr_text("Đinh lăng, bạch quả (Hoạt huyết dưỡng não)", 0.94, "Đinh lăng, bch quả (Hot huyt dưng não)", 0.91) is True
    # Seq2seq repetition loop rejected
    assert _accept_vietocr_text("trong như thuy thuy thuy thuy", 0.80, "Đinh lăng", 0.90) is False
    # Runaway length hallucination rejected
    assert _accept_vietocr_text("a" * 50, 0.90, "SL: 34 Viên", 0.92) is False
    # Low VietOCR confidence rejected when PaddleOCR CTC is high-confidence
    assert _accept_vietocr_text("Metfơmin", 0.55, "Metformin 500", 0.95) is False


# ==============================================================================
# Group 6 (8 cases): Adversarial OCR -> Entity Resolution & LASA safety guards
# ==============================================================================


@pytest.mark.parametrize(
    "raw_line,expected_status,expected_brand",
    [
        # Cleaned BHYT lines from real scans must resolve to MATCHED
        ("1 M Metformin (Metformin 500) 500mg", "MATCHED", "Metformin 500"),
        (") Bisoprolol (SaviProlol 2,5) 2,5mg", "MATCHED", "SaviProlol 2,5"),
        ("3) ENALAPRIL 5mg", "MATCHED", "Aginaril"),
        # Strength mismatch on same brand must never auto-MATCH (must stay AMBIGUOUS)
        ("1) Metformin (Metformin 500) 850mg", "AMBIGUOUS", None),
        ("2) Bisoprolol (SaviProlol 2,5) 5mg", "AMBIGUOUS", None),
        # LASA look-alike / OCR confusion must never auto-MATCH wrong drug (must stay AMBIGUOUS)
        ("1) Celex", "AMBIGUOUS", None),
        ("2) Metformidazol 500mg", "AMBIGUOUS", None),
        # Completely out-of-catalog herbal drug must stay UNRESOLVED_DRUG
        ("1) BỒ GAN P/H 125mg+100mg+25mg", "UNRESOLVED_DRUG", None),
    ],
)
def test_adversarial_ocr_to_entity_resolution_safety_guards(
    db_session, raw_line, expected_status, expected_brand
):
    from app.modules.medication.service import MedicationOcrService
    from app.services.ocr.extraction import parse_medication_line

    now = datetime.now(timezone.utc)
    drugs = [
        Drugs(
            id=uuid4(),
            brand_name="Metformin 500",
            normalized_brand_name="metformin 500",
            generic_name="Metformin",
            strength="500mg",
            created_at=now,
        ),
        Drugs(
            id=uuid4(),
            brand_name="SaviProlol 2,5",
            normalized_brand_name="saviprolol 2,5",
            generic_name="Bisoprolol",
            strength="2,5mg",
            created_at=now,
        ),
        Drugs(
            id=uuid4(),
            brand_name="Aginaril",
            normalized_brand_name="aginaril",
            generic_name="Enalapril",
            strength="5mg",
            created_at=now,
        ),
        Drugs(
            id=uuid4(),
            brand_name="Celebrex 200mg",
            normalized_brand_name="celebrex 200mg",
            generic_name="Celecoxib",
            strength="200mg",
            created_at=now,
        ),
        Drugs(
            id=uuid4(),
            brand_name="Celexa 20mg",
            normalized_brand_name="celexa 20mg",
            generic_name="Citalopram",
            strength="20mg",
            created_at=now,
        ),
        Drugs(
            id=uuid4(),
            brand_name="Metronidazol 250mg",
            normalized_brand_name="metronidazol 250mg",
            generic_name="Metronidazole",
            strength="250mg",
            created_at=now,
        ),
    ]
    db_session.add_all(drugs)
    db_session.commit()

    med = parse_medication_line(raw_line)
    assert med is not None
    cid, status_out, _ = MedicationOcrService._resolve_drug_entity(med, db_session)
    assert status_out == expected_status
    if expected_brand is None:
        assert cid is None
    else:
        matched = db_session.get(Drugs, cid)
        assert matched is not None
        assert matched.brand_name == expected_brand


# ==============================================================================
# Group 7 (6 cases): VLM JSON resilience & corrupted image upload guards
# ==============================================================================


@pytest.mark.parametrize(
    "raw_json,expected_count",
    [
        # Markdown-fenced JSON with preamble prose
        ('Here is the result:\n```json\n{"medications": [{"drug_name": "Panadol", "strength": "500mg", "quantity": 10}]}\n```', 1),
        # Missing medications key sanitized to empty list
        ('{"raw_text": "blank"}', 0),
        # Negative quantity, out-of-range confidence, empty drug_name filtered/clamped
        ('{"medications": [{"drug_name": "", "quantity": 5}, {"drug_name": "Enalapril", "quantity": -3, "confidence": 1.8}]}', 1),
    ],
)
def test_vlm_json_parser_and_sanitizer_handles_adversarial_payloads(raw_json, expected_count):
    from app.services.ocr.vision_model import VisionModelEngine

    parsed = VisionModelEngine._clean_and_parse_json(raw_json)
    sanitized = VisionModelEngine._sanitize_vlm_payload(parsed)
    assert len(sanitized["medications"]) == expected_count
    if expected_count == 1 and sanitized["medications"][0]["drug_name"] == "Enalapril":
        assert sanitized["medications"][0]["quantity"] is None
        assert sanitized["medications"][0]["confidence"] == 1.0


@pytest.mark.parametrize("malformed", ["not json at all", "[1, 2, 3]"])
def test_vlm_json_parser_rejects_non_object_or_truncated_json(malformed):
    from app.services.ocr.vision_model import VisionModelEngine

    with pytest.raises(ValueError):
        VisionModelEngine._clean_and_parse_json(malformed)


def test_corrupted_jpeg_bytes_rejected_by_upload_endpoint(client, db_session):
    token = create_test_guest(client)
    corrupted_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00corrupted_truncated_bytes"
    res = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": token},
        files={"image_file": ("broken.jpg", corrupted_jpeg, "image/jpeg")},
    )
    assert res.status_code in (415, 422)

# ==============================================================================
# Group 8 (PV-03): Guest OCR TTL 24h cleanup (ocr_jobs, ocr_job_items, files)
# ==============================================================================

def test_cand_rank_prefers_exact_name_with_strength_conflict_over_weaker_match(db_session):
    from app.modules.medication.service import MedicationOcrService
    from app.services.ocr.extraction import parse_medication_line

    now = datetime.now(timezone.utc)
    exact = Drugs(
        id=uuid4(),
        brand_name="Paracetamol 500mg",
        normalized_brand_name="paracetamol 500mg",
        generic_name="Paracetamol",
        strength="500mg",
        created_at=now,
    )
    weaker = Drugs(
        id=uuid4(),
        brand_name="Paracetamola 250mg",
        normalized_brand_name="paracetamola 250mg",
        generic_name="Paracetamola",
        strength="250mg",
        created_at=now,
    )
    db_session.add_all([exact, weaker])
    db_session.commit()

    med = parse_medication_line("Paracetamol 250mg - SL: 10 Viên")
    assert med is not None
    cid, status_out, candidates = MedicationOcrService._resolve_drug_entity(med, db_session)
    assert cid is None
    assert status_out == "AMBIGUOUS"
    assert candidates[0]["drug_id"] == str(exact.id)



def test_pv03_guest_ttl_24h_purges_ocr_jobs_items_and_private_image_file(
    client, db_session, tmp_path, monkeypatch
):
    from app.integrations.storage import LocalPrivateStorage
    from app.modules.medication import router as med_router
    from app.modules.medication.models import OcrJobItems, OcrJobs, PrescriptionItems
    from app.workers import runner

    storage = LocalPrivateStorage(str(tmp_path))
    monkeypatch.setattr(med_router.ocr_service, "storage", storage)

    guest_token = create_test_guest(client)
    up = client.post(
        "/api/v1/prescriptions/ocr",
        headers={"X-Guest-Token": guest_token},
        files={"image_file": ("guest_rx.jpg", make_dummy_jpeg(), "image/jpeg")},
    )
    assert up.status_code == 202
    payload = up.json()
    rx_id = UUID(payload["prescription_id"])
    job_id = UUID(payload["job_id"])
    assert payload["expires_at"] is not None

    rx = db_session.get(Prescriptions, rx_id)
    job = db_session.get(OcrJobs, job_id)
    storage_key = rx.original_file_url
    assert storage_key is not None
    assert storage.path(storage_key).exists()

    # Simulate completed OCR extraction + reviewed prescription item referencing ocr_job_items
    job.status = "COMPLETED"
    rx.status = "PENDING_REVIEW"
    rx.raw_ocr_text = "1. Paracetamol 500mg - 10 vien"
    rx.prescriber_name = "BS. Nguyen Van A"
    rx.healthcare_facility = "BV Da Khoa"
    ocr_item = OcrJobItems(
        id=uuid4(),
        ocr_job_id=job.id,
        item_order=1,
        extracted_name="Paracetamol",
        extracted_strength="500mg",
        resolution_status="UNRESOLVED_DRUG",
    )
    db_session.add(ocr_item)
    db_session.flush()
    rx_item = PrescriptionItems(
        id=uuid4(),
        prescription_id=rx.id,
        source_ocr_item_id=ocr_item.id,
        extracted_name="Paracetamol",
        extracted_strength="500mg",
        resolution_status="UNRESOLVED_DRUG",
        verification_status="VERIFIED_BY_USER",
    )
    db_session.add(rx_item)
    # Advance past 24h TTL
    rx.expires_at = datetime.now(timezone.utc) - timedelta(hours=25)
    db_session.commit()

    monkeypatch.setattr(runner, "SessionLocal", lambda: Session(bind=db_session.get_bind()))
    runner._queue_expired_prescription_files()

    # Execute queued DELETE_FILE background job against LocalPrivateStorage
    delete_jobs = db_session.query(BackgroundJob).filter_by(kind="DELETE_FILE").all()
    assert len(delete_jobs) == 1
    assert delete_jobs[0].payload == {"storage_key": storage_key}
    storage.delete(delete_jobs[0].payload["storage_key"])

    db_session.expire_all()
    assert not storage.path(storage_key).exists()
    assert db_session.get(OcrJobs, job_id) is None
    assert db_session.query(OcrJobItems).filter_by(ocr_job_id=job_id).count() == 0
    assert db_session.query(PrescriptionItems).filter_by(prescription_id=rx_id).count() == 0

    purged_rx = db_session.get(Prescriptions, rx_id)
    assert purged_rx.original_file_url is None
    assert purged_rx.raw_ocr_text is None
    assert purged_rx.prescriber_name is None
    assert purged_rx.healthcare_facility is None
    assert purged_rx.status == "DELETED"

    # API access is denied (404) after purge
    assert client.get(f"/api/v1/ocr-jobs/{job_id}", headers={"X-Guest-Token": guest_token}).status_code == 404
    assert client.get(f"/api/v1/prescriptions/{rx_id}", headers={"X-Guest-Token": guest_token}).status_code == 404

    # Idempotency: second sweep must not enqueue duplicate DELETE_FILE jobs
    runner._queue_expired_prescription_files()
    assert db_session.query(BackgroundJob).filter_by(kind="DELETE_FILE").count() == 1


def test_pv03_expired_failed_guest_ocr_job_without_image_still_purged(db_session, monkeypatch):
    from app.modules.medication.models import OcrJobItems, OcrJobs
    from app.workers import runner

    rx = Prescriptions(
        id=uuid4(),
        is_guest=True,
        original_file_url=None,
        status="FAILED",
        raw_ocr_text="partial text",
        expires_at=datetime.now(timezone.utc) - timedelta(hours=26),
    )
    db_session.add(rx)
    db_session.flush()
    job = OcrJobs(
        id=uuid4(),
        prescription_id=rx.id,
        status="FAILED",
        error_message="GUEST_SESSION_EXPIRED",
    )
    db_session.add(job)
    db_session.flush()
    db_session.add(
        OcrJobItems(
            id=uuid4(),
            ocr_job_id=job.id,
            item_order=1,
            extracted_name="Stale item",
        )
    )
    job_id = job.id
    rx_id = rx.id
    db_session.commit()

    monkeypatch.setattr(runner, "SessionLocal", lambda: Session(bind=db_session.get_bind()))
    runner._queue_expired_prescription_files()

    db_session.expire_all()
    assert db_session.get(OcrJobs, job_id) is None
    assert db_session.query(OcrJobItems).filter_by(ocr_job_id=job_id).count() == 0
    assert db_session.get(Prescriptions, rx_id).status == "DELETED"
    assert db_session.get(Prescriptions, rx_id).raw_ocr_text is None
    assert db_session.query(BackgroundJob).filter_by(kind="DELETE_FILE").count() == 0


def test_pv03_preserves_unexpired_guest_active_job_and_user_records(db_session, monkeypatch):
    from app.modules.medication.models import OcrJobItems, OcrJobs
    from app.workers import runner

    now = datetime.now(timezone.utc)
    # 1. Unexpired Guest (within 24h TTL)
    fresh_guest_rx = Prescriptions(
        id=uuid4(),
        is_guest=True,
        original_file_url="1" * 32,
        status="PENDING_REVIEW",
        expires_at=now + timedelta(hours=12),
    )
    # 2. Expired Guest with active PROCESSING job (must not race with in-flight worker)
    active_guest_rx = Prescriptions(
        id=uuid4(),
        is_guest=True,
        original_file_url="2" * 32,
        status="UPLOADED",
        expires_at=now - timedelta(hours=1),
    )
    # 3. Registered USER prescription (even with past expires_at)
    user_rx = Prescriptions(
        id=uuid4(),
        is_guest=False,
        original_file_url="3" * 32,
        status="CONFIRMED",
        expires_at=now - timedelta(hours=48),
    )
    db_session.add_all([fresh_guest_rx, active_guest_rx, user_rx])
    db_session.flush()

    fresh_job = OcrJobs(id=uuid4(), prescription_id=fresh_guest_rx.id, status="COMPLETED")
    active_job = OcrJobs(id=uuid4(), prescription_id=active_guest_rx.id, status="PROCESSING")
    user_job = OcrJobs(id=uuid4(), prescription_id=user_rx.id, status="COMPLETED")
    db_session.add_all([fresh_job, active_job, user_job])
    db_session.flush()
    db_session.add(OcrJobItems(id=uuid4(), ocr_job_id=fresh_job.id, item_order=1, extracted_name="Fresh"))
    db_session.add(OcrJobItems(id=uuid4(), ocr_job_id=user_job.id, item_order=1, extracted_name="UserMed"))
    db_session.commit()

    monkeypatch.setattr(runner, "SessionLocal", lambda: Session(bind=db_session.get_bind()))
    runner._queue_expired_prescription_files()

    db_session.expire_all()
    assert db_session.get(OcrJobs, fresh_job.id) is not None
    assert db_session.get(OcrJobs, active_job.id) is not None
    assert db_session.get(OcrJobs, user_job.id) is not None
    assert db_session.get(Prescriptions, fresh_guest_rx.id).original_file_url == "1" * 32
    assert db_session.get(Prescriptions, active_guest_rx.id).original_file_url == "2" * 32
    assert db_session.get(Prescriptions, user_rx.id).original_file_url == "3" * 32
    assert db_session.query(BackgroundJob).filter_by(kind="DELETE_FILE").count() == 0

