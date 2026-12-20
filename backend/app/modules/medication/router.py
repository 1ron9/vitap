"""Router endpoints for Medication and Prescription OCR."""
from datetime import date
from typing import Annotated
from uuid import UUID
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile, status
from pydantic import StringConstraints
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.modules.medication import prescriptions
from app.modules.medication.catalog_schemas import CatalogPage, DrugDetail, DrugSummary, Ingredient
from app.modules.medication.catalog_search import CatalogSearch
from app.modules.medication.interaction_schemas import InteractionCheck, InteractionReport
from app.modules.medication.interactions import check_interactions
from app.modules.medication.models import Ingredients
from app.modules.medication.prescription_schemas import PrescriptionDetail, PrescriptionMetadata, PrescriptionPage
from app.modules.medication.schemas import OcrJobResponse, OcrReviewRequest, OcrReviewResponse, PrescriptionUploadResponse
from app.modules.medication.service import MAX_UPLOAD_BYTES, MedicationOcrService
from app.shared.principal import Principal, get_principal
from app.shared.quota import enforce_ocr_daily_quota
from app.shared.rate_limit import get_client_ip, limit_interaction_check, limit_ocr_upload

router = APIRouter(tags=["F2/M2 - Số hóa Đơn thuốc & Dược phẩm"])
ocr_service = MedicationOcrService()
_READ_CHUNK_BYTES = 64 * 1024
CatalogQuery = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255), Query()]
CatalogPageNumber = Annotated[int, Query(ge=1, le=2_147_483_647)]
CatalogPageSize = Annotated[int, Query(ge=1, le=100)]


@router.get("/drugs", response_model=CatalogPage[DrugSummary])
def search_drugs(
    q: CatalogQuery,
    ingredient_id: UUID | None = None,
    page: CatalogPageNumber = 1,
    page_size: CatalogPageSize = 20,
    db: Session = Depends(get_db),
):
    try:
        return CatalogSearch(db).drugs(q, ingredient_id, page, page_size)
    except SQLAlchemyError:
        raise HTTPException(503, "Dữ liệu danh mục thuốc tạm thời không khả dụng") from None


@router.get("/drugs/{drug_id}", response_model=DrugDetail)
def get_drug(drug_id: UUID, db: Session = Depends(get_db)):
    try:
        result = CatalogSearch(db).drug(drug_id)
    except SQLAlchemyError:
        raise HTTPException(503, "Dữ liệu danh mục thuốc tạm thời không khả dụng") from None
    if result is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy thuốc")
    return result


@router.get("/ingredients", response_model=CatalogPage[Ingredient])
def search_ingredients(
    q: CatalogQuery,
    page: CatalogPageNumber = 1,
    page_size: CatalogPageSize = 20,
    db: Session = Depends(get_db),
):
    try:
        return CatalogSearch(db).ingredients(q, page, page_size)
    except SQLAlchemyError:
        raise HTTPException(503, "Dữ liệu hoạt chất tạm thời không khả dụng") from None


@router.get("/ingredients/{ingredient_id}", response_model=Ingredient)
def get_ingredient(ingredient_id: UUID, db: Session = Depends(get_db)):
    try:
        result = db.get(Ingredients, ingredient_id)
    except SQLAlchemyError:
        raise HTTPException(503, "Dữ liệu hoạt chất tạm thời không khả dụng") from None
    if result is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy hoạt chất")
    return result


@router.post(
    "/interactions/check",
    response_model=InteractionReport,
    responses={429: {"description": "Quá nhiều yêu cầu kiểm tra tương tác"}},
)
def check_medication_interactions(
    request: InteractionCheck,
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
    _: None = Depends(limit_interaction_check),
):
    try:
        return check_interactions(db, request, principal)
    except SQLAlchemyError:
        raise HTTPException(503, "Dữ liệu tương tác tạm thời không khả dụng") from None


@router.get("/prescriptions", response_model=PrescriptionPage)
def list_prescriptions(
    start: Annotated[date | None, Query(alias="from")] = None,
    end: Annotated[date | None, Query(alias="to")] = None,
    page: Annotated[int, Query(ge=1, le=2_147_483_647)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
):
    return prescriptions.history(db, principal, start, end, page, page_size)


@router.post(
    "/prescriptions/ocr",
    response_model=PrescriptionUploadResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Upload ảnh đơn thuốc và chạy nhận dạng OCR/VLM",
    responses={429: {"description": "Quá nhiều yêu cầu OCR"}},
)
def upload_prescription_ocr(
    http_request: Request,
    response: Response,
    image_file: UploadFile = File(..., description="Tệp ảnh đơn thuốc JPEG/PNG (tối đa 10 MiB)"),
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
    _: None = Depends(limit_ocr_upload),
):
    ocr_service.verify_ocr_consent(principal, db)
    enforce_ocr_daily_quota(principal, db)

    if image_file.size is not None and image_file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Tệp quá lớn, tối đa 10 MiB")

    buf = bytearray()
    while chunk := image_file.file.read(_READ_CHUNK_BYTES):
        buf.extend(chunk)
        if len(buf) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="Tệp quá lớn, tối đa 10 MiB")

    if not buf:
        raise HTTPException(
            status_code=422,
            detail="INVALID_IMAGE: Tệp ảnh tải lên bị rỗng",
        )

    result = ocr_service.process_prescription_upload(
        image_bytes=bytes(buf),
        principal=principal,
        db=db,
        ip_address=get_client_ip(http_request),
    )
    response.headers["Location"] = f"/api/v1/ocr-jobs/{result.job_id}"
    return result


@router.get(
    "/ocr-jobs/{job_id}",
    response_model=OcrJobResponse,
    summary="Lấy kết quả bóc tách từng dòng thuốc của tác vụ OCR",
)
def get_ocr_job_status(
    job_id: UUID,
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
):
    if principal.kind.upper() not in ("USER", "GUEST"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Cần đăng nhập hoặc cung cấp phiên Guest để xem kết quả OCR",
        )

    return ocr_service.get_ocr_job(job_id=job_id, principal=principal, db=db)


@router.post(
    "/ocr-jobs/{job_id}/review",
    response_model=OcrReviewResponse,
    summary="Lưu các dòng thuốc người dùng đã xác nhận hoặc chỉnh sửa",
)
def save_ocr_review(
    job_id: UUID,
    request: OcrReviewRequest,
    http_request: Request,
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
):
    return ocr_service.save_ocr_review(
        job_id, principal, request, db, ip_address=get_client_ip(http_request)
    )


@router.get("/prescriptions/{prescription_id}", response_model=PrescriptionDetail)
def get_prescription(
    prescription_id: UUID,
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
):
    return prescriptions.detail(db, prescriptions.owned_prescription(db, principal, prescription_id))


@router.post("/prescriptions/{prescription_id}/save", response_model=PrescriptionDetail)
def save_prescription(
    prescription_id: UUID,
    request: PrescriptionMetadata | None = None,
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
):
    return prescriptions.save(db, principal, prescription_id, request or PrescriptionMetadata())


@router.get(
    "/prescriptions/{prescription_id}/image",
    response_class=Response,
    responses={200: {"content": {
        "image/jpeg": {"schema": {"type": "string", "format": "binary"}},
        "image/png": {"schema": {"type": "string", "format": "binary"}},
    }}},
)
def get_prescription_image(
    prescription_id: UUID,
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_db),
):
    prescription = prescriptions.owned_prescription(db, principal, prescription_id)
    if prescription.file_type not in {"image/jpeg", "image/png"} or not prescription.original_file_url:
        raise HTTPException(404, "Không tìm thấy ảnh đơn thuốc")
    try:
        content = ocr_service.storage.read(prescription.original_file_url)
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "Không tìm thấy ảnh đơn thuốc") from None
    return Response(
        content=content,
        media_type=prescription.file_type,
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )
