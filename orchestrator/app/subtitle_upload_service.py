"""Source-bound, best-effort admission for stock Bazarr subtitle uploads."""

import hashlib
import re
from pathlib import Path

from app.bazarr import (
    BazarrError,
    BazarrSubtitleService,
    _find_mapped_target,
    _resolve_series_values,
    _target,
)
from app.bazarr_collision import (
    CollisionResult,
    check_candidates,
    stock_filename_candidates,
)
from app.config import Config
from app.logging_config import get_logger
from app.models.account import Account
from app.subtitle_pending import SubtitlePendingWrites, subtitle_destination
from fastapi import HTTPException

logger = get_logger("subtitle_upload")


def _profile_matches(profile, language, forced, hi):
    for item in profile.get("items", []):
        if not isinstance(item, dict) or item.get("language") != language:
            continue
        # Missing or unknown variant fields are not proof of permission to
        # write a particular stock output name.
        flags = (str(item.get("forced")).lower(), str(item.get("hi")).lower())
        if flags == (str(forced).lower(), str(hi).lower()):
            return True
    return False


def _source_profile(service, target, resolution, client):
    media = service._fresh_matched_media(target, resolution, client)
    if target.media_type == "episode":
        series = client.fresh_series(resolution["seriesId"])
        media = _resolve_series_values(
            target.bazarr_root_path,
            target.series_relative_path,
            target.series_provider_ids,
            [series],
        )
    return service._fresh_media_profile(media, client)


def upload_options(user_id, entity_id, source_id):
    target = _target(user_id, entity_id, source_id)
    resolution = _find_mapped_target(target)
    service = BazarrSubtitleService()
    client = service._client(target)
    try:
        profile = _source_profile(service, target, resolution, client)
    finally:
        client.close()
    languages = {
        item["language"]
        for item in profile.get("items", [])
        if isinstance(item, dict)
        and isinstance(item.get("language"), str)
        and re.fullmatch(r"[a-z]{2}", item["language"])
    }
    return {
        "options": [
            {"language": language, "forced": forced, "hi": hi}
            for language in sorted(languages)
            for forced, hi in (
                (False, False),
                (True, False),
                (False, True),
                (True, True),
            )
            if _profile_matches(profile, language, forced, hi)
        ],
    }


def upload(
    user_id, entity_id, source_id, language, forced, hi, filename, content, replace
):
    target = _target(user_id, entity_id, source_id)
    destination = subtitle_destination(target)
    pending = SubtitlePendingWrites(Config().database)
    if pending.get(destination):
        upload_status(user_id, entity_id, source_id, _recover_other=True)
    operation = pending.reserve(destination, "upload")
    service = BazarrSubtitleService()
    client = None
    submitted = False
    try:
        resolution = _find_mapped_target(target)
        client = service._client(target)
        profile = _source_profile(service, target, resolution, client)
        if not _profile_matches(profile, language, forced, hi):
            raise HTTPException(
                409,
                "The requested subtitle language or variant is not in this source's language profile.",
            )
        settings = client.request("GET", "/system/settings")
        general = settings.get("general") if isinstance(settings, dict) else None
        subsync = settings.get("subsync") if isinstance(settings, dict) else None
        if not isinstance(general, dict) or not isinstance(subsync, dict):
            raise HTTPException(503, "Subtitle destination settings are unavailable.")
        if (
            general.get("use_m49_language_tag") is not False
            and general.get("single_language") is not True
        ):
            raise HTTPException(
                503, "Subtitle language naming settings are unavailable."
            )
        original = profile.get("originalFormat")
        if original not in (0, 1, False, True):
            raise HTTPException(503, "Subtitle format settings are unavailable.")
        candidates = stock_filename_candidates(
            Path(target.relative_path).name,
            filename,
            language,
            forced=forced,
            hi=hi,
            single_language=general.get("single_language"),
            original_format=bool(original),
            postprocessing_enabled=general.get("use_postprocessing"),
            automatic_sync_enabled=subsync.get("use_subsync"),
            hi_extension=general.get("hi_extension"),
        )
        collision = check_candidates(
            target.library_directory, target.relative_path, general, candidates
        )
        if collision is CollisionResult.INDETERMINATE:
            raise HTTPException(
                503, "The subtitle destination could not be checked safely."
            )
        permissions = Account().subtitle_permissions(user_id)
        if not permissions["allowSubtitleUploads"]:
            raise HTTPException(403, "Subtitle upload is not permitted.")
        replacing = collision is CollisionResult.CONFLICT
        if replacing and not permissions["allowSubtitleReplacement"]:
            raise HTTPException(403, "Subtitle replacement is not permitted.")
        if replacing and not replace:
            raise HTTPException(
                409,
                {
                    "code": "SUBTITLE_EXISTS",
                    "message": "A subtitle already exists; replacement confirmation is required.",
                },
            )
        # Recheck the source and collision after acquiring the durable lock.
        fresh_target = _target(user_id, entity_id, source_id)
        identity_fields = (
            "media_file_id",
            "relative_path",
            "library_id",
            "library_directory",
            "size",
            "modified_ns",
            "quick_fingerprint",
            "bazarr_root_path",
            "target_path",
        )
        if any(
            getattr(fresh_target, field) != getattr(target, field)
            for field in identity_fields
        ):
            raise HTTPException(409, "The playback source changed; retry the upload.")
        service._fresh_matched_media(fresh_target, resolution, client)
        if (
            check_candidates(
                target.library_directory, target.relative_path, general, candidates
            )
            is not collision
        ):
            raise HTTPException(
                409, "The subtitle destination changed; retry the upload."
            )
        status = client.request("GET", "/system/status")
        start = (
            status.get("data", {}).get("start_time")
            if isinstance(status, dict)
            else None
        )
        if (
            isinstance(start, bool)
            or not isinstance(start, (str, int, float))
            or not str(start)
        ):
            raise HTTPException(
                503, "The subtitle service instance cannot be identified."
            )
        unique_filename = operation + Path(filename).suffix.lower()
        permissions = Account().subtitle_permissions(user_id)
        if not permissions["allowSubtitleUploads"] or (
            replacing and not permissions["allowSubtitleReplacement"]
        ):
            raise HTTPException(403, "Subtitle upload is not permitted.")
        pending.submitted(
            operation,
            {
                "jobName": "Uploading " + unique_filename,
                "startTime": str(start),
                "sha256": hashlib.sha256(content).hexdigest(),
                "sourceId": source_id,
                "entityId": entity_id,
                "candidates": sorted(candidates),
                "subfolder": general.get("subfolder"),
                "subfolderCustom": general.get("subfolder_custom"),
            },
        )
        submitted = True
        try:
            client.upload_subtitle(
                target.media_type,
                resolution,
                language,
                forced,
                hi,
                unique_filename,
                content,
            )
        except BazarrError:
            logger.warning(
                "subtitle %s outcome uncertain for operation %s by user %s on item %s",
                "replacement" if replacing else "upload",
                operation,
                user_id,
                entity_id,
            )
            return {
                "state": "uncertain",
                "operationId": operation,
                "sourceId": source_id,
            }
        logger.info(
            "subtitle %s accepted for operation %s by user %s on item %s",
            "replacement" if replacing else "upload",
            operation,
            user_id,
            entity_id,
        )
        return {"state": "processing", "operationId": operation, "sourceId": source_id}
    finally:
        if client is not None:
            client.close()
        if not submitted:
            pending.release_before_submission(operation)


def upload_status(user_id, entity_id, source_id, *, _recover_other=False):
    """Report a known job without treating a missing queue entry as success."""
    target = _target(user_id, entity_id, source_id)
    pending = SubtitlePendingWrites(Config().database)
    recovered = pending.recover_expired()
    record = pending.get(subtitle_destination(target))
    if not record:
        if (entity_id, source_id) in recovered:
            from app.library import runtime

            runtime.request_reconcile(
                target.library_id,
                str(Path(target.library_directory) / target.relative_path),
            )
        return {
            "state": pending.latest_outcome(entity_id, source_id) or "idle",
            "sourceId": source_id,
        }
    metadata = record["metadata"]
    is_current = (
        metadata.get("sourceId") == source_id and metadata.get("entityId") == entity_id
    )
    if not is_current and not _recover_other:
        return {"state": "busy", "sourceId": source_id}
    if record["state"] != "submitted":
        return {"state": "uncertain", "sourceId": source_id}
    if record["kind"] == "download":
        # Stock Bazarr discards the enqueued job ID. Keep the outcome uncertain
        # and never infer success from a generic queue entry. The persisted
        # lease is reaped by recover_expired after its bounded recovery window.
        return {"state": "uncertain", "sourceId": source_id}
    service = BazarrSubtitleService()
    client = service._client(target)
    try:
        status = client.request("GET", "/system/status")
        current = (
            status.get("data", {}).get("start_time")
            if isinstance(status, dict)
            else None
        )
        if current is None or str(current) != metadata.get("startTime"):
            return {"state": "uncertain", "sourceId": source_id}
        response = client.request("GET", "/system/jobs")
        jobs = response.get("data") if isinstance(response, dict) else None
        if not isinstance(jobs, list):
            return {"state": "uncertain", "sourceId": source_id}
        if record["kind"] == "upload":
            matches = [
                job
                for job in jobs
                if isinstance(job, dict)
                and job.get("job_name") == metadata.get("jobName")
            ]
        if len(matches) != 1:
            return {"state": "uncertain", "sourceId": source_id}
        job_state = matches[0].get("status")
        if job_state in {"pending", "running"}:
            return {"state": "processing", "sourceId": source_id}
        if job_state not in {"completed", "failed", "canceled"}:
            return {"state": "uncertain", "sourceId": source_id}
        settings = client.request("GET", "/system/settings")
        general = settings.get("general") if isinstance(settings, dict) else None
        sync = settings.get("subsync") if isinstance(settings, dict) else None
        if (
            not isinstance(general, dict)
            or not isinstance(sync, dict)
            or general.get("use_postprocessing") is not False
            or sync.get("use_subsync") is not False
        ):
            return {"state": "uncertain", "sourceId": source_id}
        # Terminal worker means no more direct upload writes. A completed worker
        # may still have swallowed a save error, so report unconfirmed until a
        # later targeted track refresh verifies availability.
        outcome = "unconfirmed" if job_state == "completed" else "failed"
        pending.release_terminal(record["id"], outcome)
        if outcome == "failed":
            return {"state": outcome, "sourceId": source_id}
        if is_current:
            from app.library import runtime

            runtime.request_reconcile(
                target.library_id,
                str(Path(target.library_directory) / target.relative_path),
            )
        return {"state": "unconfirmed", "sourceId": source_id}
    except BazarrError:
        return {"state": "uncertain", "sourceId": source_id}
    finally:
        client.close()
