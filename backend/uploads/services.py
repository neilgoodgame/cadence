import hashlib
import io
import logging
import zipfile
from collections.abc import Iterable
from typing import Any

from django.core.files.storage import default_storage
from django.core.files.uploadedfile import UploadedFile
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request

from gear.models import Shoe

from .models import Upload, UploadBatch
from .tasks import _maybe_finalize_batch
from .tasks import process_upload as process_upload_task

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = {".fit", ".gpx", ".tcx"}
MAX_BATCH_FILES = 50000
MAX_BATCH_BYTES = 200 * 1024 * 1024


def _extension(filename: str) -> str:
    return "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


def _hash_fileobj(file_obj: UploadedFile) -> str:
    file_obj.seek(0)
    digest = hashlib.sha256()
    for chunk in file_obj.chunks():
        digest.update(chunk)
    file_obj.seek(0)
    return digest.hexdigest()


def _existing_ready_upload(athlete_id: str, file_hash: str) -> Upload | None:
    return (
        Upload.objects.filter(athlete_id=athlete_id, file_hash=file_hash, status="ready")
        .exclude(activity__isnull=True)
        .order_by("-received_at")
        .first()
    )


def _to_float(value: Any) -> float | None:
    return float(value) if value not in (None, "") else None


def _to_int(value: Any) -> int | None:
    return int(value) if value not in (None, "") else None


def create_activity_upload(request: Request, athlete_id: str) -> tuple[Upload, int]:
    file_obj = request.FILES.get("file")
    if not file_obj:
        raise ValidationError({"file": "This field is required."})

    if _extension(file_obj.name) not in SUPPORTED_EXTENSIONS:
        raise ValidationError({"file": f"Unsupported file type '{_extension(file_obj.name)}'."})

    shoe_id = request.data.get("shoe_id") or None
    if shoe_id and not Shoe.objects.filter(pk=shoe_id, athlete_id=athlete_id).exists():
        raise ValidationError({"shoe_id": f"Unknown shoe '{shoe_id}'."})

    on_overlap = request.data.get("on_overlap") or ""
    if on_overlap and on_overlap not in dict(UploadBatch.OVERLAP_HANDLING_CHOICES):
        raise ValidationError({"on_overlap": "Must be one of 'off', 'flag', 'mark', 'merge'."})

    file_hash = _hash_fileobj(file_obj)
    existing = _existing_ready_upload(athlete_id, file_hash)

    upload = Upload.objects.create(
        athlete_id=athlete_id,
        filename=file_obj.name,
        file_hash=file_hash,
        weight_before_kg=_to_float(request.data.get("weight_before_kg")),
        weight_after_kg=_to_float(request.data.get("weight_after_kg")),
        fluids_ml=_to_int(request.data.get("fluids_ml")),
        shoe_id=shoe_id,
        on_overlap=on_overlap,
    )

    if existing:
        upload.status = "duplicate"
        upload.activity_id = existing.activity_id
        upload.completed_at = timezone.now()
        upload.save(update_fields=["status", "activity", "completed_at"])
        return upload, 409

    upload.stored_path = default_storage.save(f"uploads/{athlete_id}/{upload.id}_{file_obj.name}", file_obj)
    upload.save(update_fields=["stored_path"])
    process_upload_task.delay(upload.id)
    return upload, 202


def create_activity_batch_upload(request: Request, athlete_id: str) -> tuple[UploadBatch, int]:
    archive = request.FILES.get("file")
    if not archive:
        raise ValidationError({"file": "This field is required."})

    on_duplicate = request.data.get("on_duplicate", "skip")
    if on_duplicate not in ("skip", "replace"):
        raise ValidationError({"on_duplicate": "Must be 'skip' or 'replace'."})

    on_overlap = request.data.get("on_overlap")
    if on_overlap is not None and on_overlap not in ("off", "flag", "mark", "merge"):
        raise ValidationError({"on_overlap": "Must be one of 'off', 'flag', 'mark', 'merge'."})

    if archive.size > MAX_BATCH_BYTES:
        raise ValidationError({"file": "Archive exceeds the 200 MB limit."})

    try:
        zf = zipfile.ZipFile(archive)
        names = [n for n in zf.namelist() if not n.endswith("/") and _extension(n) in SUPPORTED_EXTENSIONS]
    except zipfile.BadZipFile as exc:
        raise ValidationError({"file": "The archive could not be read."}) from exc

    if not names:
        raise ValidationError({"file": "The archive contained no supported files."})
    if len(names) > MAX_BATCH_FILES:
        raise ValidationError({"file": f"Archive exceeds the {MAX_BATCH_FILES}-file limit."})

    files = ((name, zf.read(name)) for name in names)
    batch = create_batch_from_files(athlete_id, archive.name, on_duplicate, files, on_overlap=on_overlap)
    return batch, 202


def _dispatch_and_sweep(batch: UploadBatch, to_process: list[str]) -> None:
    """Dispatch every staged upload and hand the batch to the shared finalizer. A batch whose
    files all settled at staging (e.g. every one a duplicate) queued no tasks, so no task
    completion will ever finalize it - the sweep is what fires upload_batch.completed for that
    path, and after a failed staging pass it is the only finalizer that ever sees the (short)
    batch. Kept out of a bare finally so a cleanup failure cannot replace the staging error
    that is already propagating (PR #658 review, round 3)."""
    for upload_id in to_process:
        process_upload_task.delay(upload_id)
    _maybe_finalize_batch(batch.id)


def create_batch_from_files(
    athlete_id: str,
    filename: str,
    on_duplicate: str,
    files: Iterable[tuple[str, bytes]],
    session: dict[str, Any] | None = None,
    on_overlap: str | None = None,
) -> UploadBatch:
    """Stage and queue each (name, content) as its own upload under one new batch. Takes an
    iterable so a caller unpacking a big archive can stay lazy. Also used by the Garmin sync,
    which already holds the files and so skips the zip round trip. ``session`` (weight_before_kg,
    weight_after_kg, fluids_ml, shoe_id) is applied to every upload, as for a single-file upload.

    ``on_overlap`` (issue #498) overrides the athlete's own ``overlap_handling`` default for this
    batch only - None (no per-request value at all; Garmin sync's scheduled calls have no request
    to carry one) falls back to that default, resolved once here so it's never None past this
    point - see activities.overlap_detection."""
    if on_overlap is None:
        from accounts.models import User

        on_overlap = User.objects.values_list("overlap_handling", flat=True).get(pk=athlete_id)
    session = session or {}
    batch = UploadBatch.objects.create(
        athlete_id=athlete_id,
        filename=filename,
        on_duplicate=on_duplicate,
        on_overlap=on_overlap,
        status="processing",
    )

    # Issue #656: stage every child first, dispatch after. Dispatching inside the staging loop let
    # a fast worker finish a child before later Upload rows even existed; a finalize triggered in
    # that window saw "no queued or processing siblings" for a batch that was only half staged,
    # completed it, and burned the batch's one-shot claim - so a child marked as an overlap after
    # that point lost both finalizes' rebuild coverage (ingest_upload skips the per-file recompute
    # for batch children). Dispatching after the loop means every finalize - whether it runs from
    # a task or from the sweep below - sees all siblings, queued or settled. backend_java's
    # UploadService.createBatchUpload already stages all children before launching any job.
    to_process: list[str] = []

    try:
        for name, content in files:
            file_hash = hashlib.sha256(content).hexdigest()
            short_name = name.rsplit("/", 1)[-1]
            existing = _existing_ready_upload(athlete_id, file_hash)

            upload = Upload.objects.create(
                athlete_id=athlete_id,
                batch=batch,
                filename=short_name,
                file_hash=file_hash,
                weight_before_kg=session.get("weight_before_kg"),
                weight_after_kg=session.get("weight_after_kg"),
                fluids_ml=session.get("fluids_ml"),
                shoe_id=session.get("shoe_id"),
            )

            if existing and on_duplicate == "skip":
                upload.status = "duplicate"
                upload.activity_id = existing.activity_id
                upload.completed_at = timezone.now()
                upload.save(update_fields=["status", "activity", "completed_at"])
                continue

            if existing and on_duplicate == "replace" and existing.activity is not None:
                existing.activity.delete()

            upload.stored_path = default_storage.save(
                f"uploads/{athlete_id}/{upload.id}_{short_name}", io.BytesIO(content)
            )
            upload.save(update_fields=["stored_path"])
            to_process.append(upload.id)
    except Exception:
        # PR #658 review: the loop can die partway through a batch - the (name, content) stream
        # reads zip entries lazily, so a BadZipFile/CRC error on entry N lands here, as can a
        # storage.save failure. Without help, the children staged so far would sit queued with
        # nobody left to dispatch them (the request is failing, so the normal dispatch below
        # never runs) and the batch would stay processing forever. Fail the staged children no
        # task will ever pick up - they have no usable stored file - then dispatch the healthy
        # ones and finalize. The cleanup is guarded (round-3 review): a cleanup failure - a
        # dead broker or database, most likely, since staging just failed - is logged on its
        # own, never allowed to replace the staging error as the reported cause. A batch whose
        # cleanup dies mid-way can indeed stall; that is accepted, the alternative is a wrong
        # reported cause. backend_java's UploadService.createBatchUpload does the same.
        # Issue #661: the guard now covers BOTH cleanup steps, each with its own try. When the
        # database is what broke staging, the mark-failed update is as likely to raise as the
        # dispatch was, and its unguarded throw - running before the try - still replaced the
        # staging error as the cause the caller sees. The dispatch is not skipped when the
        # update fails: when storage died mid-staging the database is fine, and the healthy
        # children must still reach the workers even though their stale queued siblings are
        # left behind - the stall this comment already accepts. If the database really is
        # down, dispatch and sweep fail there too and get logged by their own guard.
        try:
            Upload.objects.filter(batch=batch, status="queued").exclude(id__in=to_process).update(
                status="failed",
                error_code="staging_failed",
                error_message="The batch failed to stage completely.",
                completed_at=timezone.now(),
            )
        except Exception:
            logger.exception("Could not mark staged children failed for batch %s", batch.id)
        try:
            _dispatch_and_sweep(batch, to_process)
        except Exception:
            logger.exception("Staging cleanup failed for batch %s (the staging error follows)", batch.id)
        raise

    _dispatch_and_sweep(batch, to_process)
    batch.refresh_from_db()
    return batch
