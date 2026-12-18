"""Durable worker. Run with ``python -m app.workers.runner``."""
import argparse
from datetime import datetime, timezone
import logging
from datetime import datetime, timezone
import time
from uuid import UUID
from sqlalchemy import or_, select, text
from app.core.database import engine, SessionLocal
from app.core.config import settings
from app.integrations.storage import LocalPrivateStorage
from app.modules.auth.router import AuthError
from app.modules.medication.models import OcrJobItems, OcrJobs, PrescriptionItems, Prescriptions
from app.workers.models import BackgroundJob
from app.modules.medication.service import MedicationOcrService

logger = logging.getLogger(__name__)
_PERMANENT_ERROR_TYPES = (ValueError, AuthError)


def _process_ocr(payload):
    db = SessionLocal()
    try:
        MedicationOcrService().process_ocr_job(UUID(payload["ocr_job_id"]), db)
    finally:
        db.close()


def _record_failure(job, retry):
    with engine.begin() as db:
        if retry:
            db.execute(text("""UPDATE background_jobs SET status='PENDING',
              available_at=now()+interval '30 seconds',locked_at=NULL,error_code='JOB_FAILED'
              WHERE id=:id AND attempts=:attempt"""),
              {"id": job["id"], "attempt": job["attempts"]})
        else:
            db.execute(text("""UPDATE background_jobs SET status='FAILED',locked_at=NULL,error_code='JOB_FAILED'
              WHERE id=:id AND attempts=:attempt"""),
              {"id": job["id"], "attempt": job["attempts"]})
        if job["kind"] == "PROCESS_OCR":
            ocr_job_id = job["payload"].get("ocr_job_id")
            row = db.execute(text("""SELECT prescription_id,status FROM ocr_jobs WHERE id=:id"""),
                             {"id": ocr_job_id}).mappings().first()
            if row:
                if row["status"] == "COMPLETED":
                    db.execute(text("""UPDATE background_jobs SET status='COMPLETED',completed_at=now(),
                      locked_at=NULL,error_code=NULL WHERE id=:id"""), {"id": job["id"]})
                    return
                if retry:
                    db.execute(text("""UPDATE ocr_jobs SET status='PENDING',started_at=NULL
                      WHERE id=:id AND status!='COMPLETED'"""), {"id": ocr_job_id})
                else:
                    db.execute(text("""UPDATE ocr_jobs SET status='FAILED',error_message='OCR_PROCESSING_FAILED',
                      completed_at=now() WHERE id=:id AND status!='COMPLETED'"""), {"id": ocr_job_id})
                    prescription = db.execute(text("""UPDATE prescriptions SET status='FAILED',updated_at=now()
                      WHERE id=:id RETURNING original_file_url"""),
                      {"id": row["prescription_id"]}).mappings().first()
                    if prescription and prescription["original_file_url"]:
                        db.execute(BackgroundJob.__table__.insert().values(
                            kind="DELETE_FILE",
                            payload={"storage_key": prescription["original_file_url"]},
                            status="PENDING",
                        ))
                        db.execute(text("UPDATE prescriptions SET original_file_url=NULL WHERE id=:id"),
                                   {"id": row["prescription_id"]})


def _queue_expired_prescription_files():
    """PV-03: Purge expired Guest OCR records and enqueue private-image deletion."""
    db = SessionLocal()
    try:
        active_prescriptions = select(OcrJobs.prescription_id).where(
            OcrJobs.status.in_(("PENDING", "PROCESSING"))
        )
        prescriptions_with_ocr_jobs = select(OcrJobs.prescription_id)
        expired = (
            db.query(Prescriptions)
            .filter(
                Prescriptions.is_guest.is_(True),
                Prescriptions.expires_at.isnot(None),
                Prescriptions.expires_at <= datetime.now(timezone.utc),
                ~Prescriptions.id.in_(active_prescriptions),
                or_(
                    Prescriptions.original_file_url.isnot(None),
                    Prescriptions.status != "DELETED",
                    Prescriptions.id.in_(prescriptions_with_ocr_jobs),
                ),
            )
            .order_by(Prescriptions.expires_at, Prescriptions.id)
            .with_for_update(skip_locked=True)
            .limit(50)
            .all()
        )
        now = datetime.now(timezone.utc)
        for prescription in expired:
            if prescription.original_file_url:
                db.add(BackgroundJob(
                    kind="DELETE_FILE",
                    payload={"storage_key": prescription.original_file_url},
                    status="PENDING",
                ))
                prescription.original_file_url = None

            # FK-safe purge order: prescription_items -> ocr_job_items -> ocr_jobs
            db.query(PrescriptionItems).filter(
                PrescriptionItems.prescription_id == prescription.id
            ).delete(synchronize_session=False)

            ocr_job_ids = select(OcrJobs.id).where(OcrJobs.prescription_id == prescription.id)
            db.query(OcrJobItems).filter(
                OcrJobItems.ocr_job_id.in_(ocr_job_ids)
            ).delete(synchronize_session=False)

            db.query(OcrJobs).filter(
                OcrJobs.prescription_id == prescription.id
            ).delete(synchronize_session=False)

            prescription.raw_ocr_text = None
            prescription.prescriber_name = None
            prescription.healthcare_facility = None
            prescription.status = "DELETED"
            prescription.updated_at = now
        if expired:
            db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

def run_once():
    _queue_expired_prescription_files()
    with engine.begin() as db:
        # Recover leases after a process restart (5 min > worst-case local 25s + text_llm 12s + VLM 25s).
        expired = db.execute(text("""UPDATE background_jobs SET status = CASE WHEN attempts >= max_attempts THEN 'FAILED' ELSE 'PENDING' END,
          error_code='LEASE_EXPIRED', locked_at=NULL
          WHERE status='PROCESSING' AND locked_at < now() - interval '5 minutes'
          RETURNING kind,payload,status""")).mappings().all()
        for stale in expired:
            if stale["kind"] != "PROCESS_OCR":
                continue
            ocr_job_id = stale["payload"].get("ocr_job_id")
            ocr_state = db.execute(text("SELECT status FROM ocr_jobs WHERE id=:id"),
                                    {"id": ocr_job_id}).scalar()
            if ocr_state == "COMPLETED":
                db.execute(text("""UPDATE background_jobs SET status='COMPLETED',completed_at=now(),
                  error_code=NULL WHERE kind='PROCESS_OCR' AND payload->>'ocr_job_id'=:id"""),
                  {"id": ocr_job_id})
                continue
            if stale["status"] == "FAILED":
                row = db.execute(text("""SELECT prescription_id FROM ocr_jobs WHERE id=:id"""),
                                 {"id": ocr_job_id}).mappings().first()
                if row:
                    db.execute(text("""UPDATE ocr_jobs SET status='FAILED',error_message='OCR_PROCESSING_FAILED',
                      completed_at=now() WHERE id=:id AND status!='COMPLETED'"""), {"id": ocr_job_id})
                    prescription = db.execute(text("""UPDATE prescriptions SET status='FAILED',updated_at=now()
                      WHERE id=:id RETURNING original_file_url"""),
                      {"id": row["prescription_id"]}).mappings().first()
                    if prescription and prescription["original_file_url"]:
                        db.execute(BackgroundJob.__table__.insert().values(
                            kind="DELETE_FILE",
                            payload={"storage_key": prescription["original_file_url"]},
                            status="PENDING",
                        ))
                        db.execute(text("UPDATE prescriptions SET original_file_url=NULL WHERE id=:id"),
                                   {"id": row["prescription_id"]})
            else:
                db.execute(text("""UPDATE ocr_jobs SET status='PENDING',started_at=NULL
                  WHERE id=:id AND status!='COMPLETED'"""), {"id": ocr_job_id})
        job = db.execute(text("""UPDATE background_jobs SET status='PROCESSING', locked_at=now(), attempts=attempts+1
          WHERE id=(SELECT id FROM background_jobs WHERE status='PENDING' AND available_at<=now()
            ORDER BY available_at,id FOR UPDATE SKIP LOCKED LIMIT 1)
          RETURNING id,kind,payload,attempts,max_attempts""")).mappings().first()
    if job is None:
        return False
    try:
        if job['kind'] == 'DELETE_FILE':
            LocalPrivateStorage(settings.STORAGE_ROOT).delete(job['payload']['storage_key'])
        elif job['kind'] == 'PROCESS_OCR':
            _process_ocr(job['payload'])
        else:
            raise ValueError('UNSUPPORTED_JOB_KIND')
    except Exception as exc:
        logger.error(
            "Background job failed (id=%s, kind=%s, attempt=%s, error_type=%s)",
            job["id"], job["kind"], job["attempts"], type(exc).__name__,
        )
        is_permanent = isinstance(exc, _PERMANENT_ERROR_TYPES)
        _record_failure(job, retry=(not is_permanent) and (job['attempts'] < job['max_attempts']))
    else:
        with engine.begin() as db:
            db.execute(text("UPDATE background_jobs SET status='COMPLETED',completed_at=now(),locked_at=NULL WHERE id=:id AND attempts=:attempt"), {'id':job['id'],'attempt':job['attempts']})
    return True

def _warmup_ocr_models() -> None:
    """Preload PaddleOCR mobile det/rec and VietOCR weights on worker startup to eliminate cold-start latency."""
    if not getattr(settings, "OCR_WARMUP_ON_START", False):
        return
    mode = (settings.OCR_MODE or "").lower()
    if mode not in {"printed", "hybrid"}:
        return
    try:
        from app.services.ocr.extraction import run_on_ocr_thread
        from app.services.ocr.ocr import HAS_PADDLE, PrintedOCREngine

        if not HAS_PADDLE:
            logger.info("Skipping OCR warmup: PaddleOCR not installed.")
            return
        t0 = time.perf_counter()

        def _do_warmup() -> None:
            eng = PrintedOCREngine(
                lang=settings.OCR_LANG,
                device=settings.OCR_PADDLE_DEVICE,
                use_mock=False,
                det_model_name=getattr(settings, "OCR_DET_MODEL", None)
                if not settings.OCR_PADDLE_DEVICE.startswith("gpu")
                else None,
                rec_model_name=getattr(settings, "OCR_REC_MODEL", None)
                if not settings.OCR_PADDLE_DEVICE.startswith("gpu")
                else None,
                cpu_threads=getattr(settings, "OCR_CPU_THREADS", None),
            )
            eng._init_paddle()
            eng._init_vietocr()

        # Initialize Paddle/VietOCR on the same persistent OCR thread used by extract_prescription
        run_on_ocr_thread(_do_warmup)
        logger.info("OCR worker warmup completed in %.2fs", time.perf_counter() - t0)
    except Exception as exc:
        logger.warning("OCR worker warmup failed (will retry lazily per job): %s", exc)


if __name__ == '__main__':
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser=argparse.ArgumentParser()
    parser.add_argument('--once',action='store_true')
    args=parser.parse_args()
    if not args.once:
        _warmup_ocr_models()
    backoff = 2
    while True:
        try:
            found = run_once()
            backoff = 2
        except Exception:
            logger.exception("Worker loop failed; retrying in %ss", backoff)
            if args.once:
                raise
            time.sleep(backoff)
            backoff = min(backoff * 2, 30)
            continue
        if args.once:
            break
        if not found:
            time.sleep(0.3)
