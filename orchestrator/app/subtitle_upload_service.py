"""Source-bound, best-effort admission for stock Bazarr subtitle uploads."""

import hashlib
import posixpath
import re
import time
from pathlib import Path

from app.bazarr import (
    BazarrError,
    BazarrSubtitleService,
    _find_mapped_target,
    _path_key,
    _resolve_series_values,
    _target,
)
from app.bazarr_collision import (
    CollisionResult,
    check_candidates,
    stock_filename_candidates,
    stock_sync_filenames,
)
from app.bazarr_languages import bazarr_language_tag
from app.config import Config
from app.logging_config import get_logger
from app.models.account import Account
from app.subtitle_pending import (
    UNCERTAIN_OUTCOME_RECOVERY_SECONDS,
    SubtitlePendingWrites,
    subtitle_destination,
)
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


def _sync_job_paths(target, general, candidates):
    """Possible Bazarr-side paths used in its synchronization job names."""
    media_dir = posixpath.dirname(str(target.target_path).replace("\\", "/"))
    directories = {media_dir}
    custom = (general.get("subfolder_custom") or "").strip().replace("\\", "/")
    if custom and general.get("subfolder") == "relative":
        directories.add(posixpath.join(media_dir, custom))
    elif custom and general.get("subfolder") == "absolute":
        directories.add(custom)
    return sorted(
        {
            _path_key(posixpath.join(directory, name))
            for directory in directories
            for name in candidates
        }
    )


def _sync_job_state(jobs, paths):
    """Find the exact follow-up sync job, including its terminal name."""
    prefixes = ("Syncing ", "Synced ", "Sync failed ", "Sync canceled ")
    matches = [
        job
        for job in jobs
        if isinstance(job, dict)
        and isinstance(job.get("job_name"), str)
        and any(
            job["job_name"].startswith(prefix)
            and _path_key(job["job_name"][len(prefix) :]) in paths
            for prefix in prefixes
        )
    ]
    if len(matches) > 1:
        return "ambiguous"
    return matches[0].get("status") if matches else None


def _sync_expired(metadata):
    submitted_at = metadata.get("submittedAt")
    return (
        metadata.get("syncEnabled") is True
        and type(submitted_at) is int
        and time.time() - submitted_at >= UNCERTAIN_OUTCOME_RECOVERY_SECONDS
    )


def _destination_settings(settings):
    """Select the settings that can affect an upload's destination."""
    if not isinstance(settings, dict):
        return None
    general, sync = settings.get("general"), settings.get("subsync")
    if not isinstance(general, dict) or not isinstance(sync, dict):
        return None
    return (
        tuple(
            general.get(key)
            for key in (
                "single_language",
                "use_m49_language_tag",
                "use_postprocessing",
                "hi_extension",
                "subfolder",
                "subfolder_custom",
            )
        ),
        tuple(sync.get(key) for key in ("use_subsync", "debug", "engine")),
    )


def upload_options(user_id, entity_id, source_id):
    target = _target(user_id, entity_id, source_id)
    resolution = _find_mapped_target(target)
    service = BazarrSubtitleService()
    client = service._client(target)
    try:
        profile = _source_profile(service, target, resolution, client)
        try:
            names = {
                item["code2"]: item["name"]
                for item in client.languages()
                if isinstance(item.get("code2"), str)
                and isinstance(item.get("name"), str)
                and item["name"].strip()
            }
        except BazarrError:
            # Profiles still contain the allowed codes when the language list
            # endpoint is unavailable. The client can use the language tag.
            names = {}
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
            {
                "language": language,
                "languageTag": bazarr_language_tag(language),
                "languageName": names.get(language),
                "forced": forced,
                "hi": hi,
            }
            for language in sorted(languages)
            if bazarr_language_tag(language) is not None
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
        if not isinstance(general.get("use_m49_language_tag"), bool):
            raise HTTPException(
                503, "Subtitle language naming settings are unavailable."
            )
        if general.get("use_postprocessing") is True:
            raise HTTPException(
                503,
                {
                    "code": "SUBTITLE_POSTPROCESSING_UNSAFE",
                    "message": "Subtitle post-processing can write outside the checked destination.",
                },
            )
        if (
            subsync.get("use_subsync") is True
            and subsync.get("debug", False) is not False
        ):
            raise HTTPException(
                503,
                {
                    "code": "SUBTITLE_SYNC_DEBUG_UNSAFE",
                    "message": "Subtitle synchronization debug output cannot be checked safely.",
                },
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
            m49_language_tag=general.get("use_m49_language_tag"),
        )

        def check(names):
            return check_candidates(
                target.library_directory,
                target.relative_path,
                general,
                names,
                bazarr_root_path=target.bazarr_root_path,
            )

        collision = check(candidates)
        if collision is CollisionResult.INDETERMINATE:
            raise HTTPException(
                503, "The subtitle destination could not be checked safely."
            )
        sync_enabled = subsync.get("use_subsync") is True
        sync_candidates = (
            stock_sync_filenames(candidates) if sync_enabled else frozenset()
        )
        if sync_enabled:
            sync_collision = check(sync_candidates)
            if sync_collision is CollisionResult.INDETERMINATE:
                raise HTTPException(
                    503,
                    "The subtitle synchronization destination could not be checked safely.",
                )
            if sync_collision is CollisionResult.CONFLICT:
                raise HTTPException(
                    409,
                    {
                        "code": "SUBTITLE_SYNC_DESTINATION_EXISTS",
                        "message": "The subtitle synchronization destination is already occupied.",
                    },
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
        if _destination_settings(
            client.request("GET", "/system/settings")
        ) != _destination_settings(settings):
            raise HTTPException(
                409,
                {
                    "code": "SUBTITLE_SETTINGS_CHANGED",
                    "message": "Subtitle destination settings changed; retry the upload.",
                },
            )
        if check(candidates) is not collision or (
            sync_enabled and check(sync_candidates) is not CollisionResult.CLEAR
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
                "syncEnabled": sync_enabled,
                "syncJobPaths": _sync_job_paths(target, general, candidates)
                if sync_enabled
                else [],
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

    def finish_unconfirmed():
        pending.release_terminal(record["id"], "unconfirmed")
        if is_current:
            from app.library import runtime

            runtime.request_reconcile(
                target.library_id,
                str(Path(target.library_directory) / target.relative_path),
            )
        return {"state": "unconfirmed", "sourceId": source_id}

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
            if current is not None and _sync_expired(metadata):
                return finish_unconfirmed()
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
            if not matches and _sync_expired(metadata):
                paths = metadata.get("syncJobPaths")
                if not isinstance(paths, list) or not paths:
                    return {"state": "uncertain", "sourceId": source_id}
                sync_state = _sync_job_state(jobs, paths)
                if sync_state in {"pending", "running"}:
                    return {"state": "processing", "sourceId": source_id}
                if sync_state != "ambiguous":
                    return finish_unconfirmed()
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
            or not isinstance(sync.get("use_subsync"), bool)
        ):
            return {"state": "uncertain", "sourceId": source_id}
        # Uploads can enqueue a separate synchronization job. Keep the
        # reservation until the exact follow-up job has finished.
        if metadata.get("syncEnabled") is True:
            paths = metadata.get("syncJobPaths")
            if not isinstance(paths, list) or not paths:
                return {"state": "uncertain", "sourceId": source_id}
            sync_state = _sync_job_state(jobs, paths)
            if sync_state in {"pending", "running"}:
                return {"state": "processing", "sourceId": source_id}
            if sync_state not in {"completed", "failed", "canceled"}:
                if sync_state is None and _sync_expired(metadata):
                    return finish_unconfirmed()
                return {"state": "uncertain", "sourceId": source_id}
        elif sync.get("use_subsync") is True:
            # Older reservations do not record the expected follow-up paths.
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
