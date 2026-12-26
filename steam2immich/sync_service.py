import logging
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Literal

from .config import Config
from .immich_client import (
    ImmichClient,
    ImmichClientError,
    UploadResult,
    album_name_for_candidate,
    build_device_asset_id,
    tag_names_for_candidate,
)
from .matcher import build_screenshot_candidates
from .models import ScreenshotCandidate, SyncSummary
from .report_writer import write_dry_run_report
from .scanner import extract_app_id_from_path, find_normal_screenshots
from .audit_state import audit_upload_state
from .steam_apps import resolve_app_names
from .upload_state import UploadState
from .vdf_parser import parse_screenshots_vdf, parse_shortcut_names


logger = logging.getLogger("steam2immich")
FOLLOWUP_BATCH_SIZE = 200
PROGRESS_LOG_INTERVAL = 100


@dataclass(frozen=True)
class PendingUpload:
    candidate: ScreenshotCandidate
    device_asset_id: str
    album_name: str
    tag_names: list[str]


@dataclass(frozen=True)
class CompletedUpload:
    pending: PendingUpload
    upload_result: UploadResult | None = None
    error: Exception | None = None


@dataclass(frozen=True)
class PendingFollowup:
    device_asset_id: str
    asset_id: str
    album_name: str
    tag_names: list[str]


def _should_log_progress(done: int, total: int) -> bool:
    return done == 1 or done == total or done % PROGRESS_LOG_INTERVAL == 0


def run_sync(config: Config) -> int:
    """Run Steam2Immich sync using an already-loaded configuration."""

    if not config.steam_user_id:
        logger.error(
            "Steam user ID is required. Set STEAM2IMMICH_STEAM_USER_ID or pass --steam-user-id."
        )
        return 2

    immich_client = None
    if not config.dry_run:
        immich_client = _build_verified_immich_client(config)
        if immich_client is None:
            return 2
        if config.audit_state:
            upload_state = UploadState(config.output_dir / "upload_state.sqlite")
            audit_upload_state(upload_state, immich_client)

    candidates, summary = _discover_candidates(config)

    if config.dry_run:
        _run_dry_run(candidates, config)
    else:
        upload_exit_code = _run_uploads(candidates, config, summary, immich_client)
        if upload_exit_code != 0:
            return upload_exit_code

    logger.info("Discovered %d Steam screenshot(s).", summary.found)
    print_summary(summary)
    return 0


def _discover_candidates(config: Config) -> tuple[list[ScreenshotCandidate], SyncSummary]:
    """Discover screenshots, enrich them, and build the initial sync summary."""

    logger.info("Parsing Steam screenshots.vdf metadata.")
    vdf_screenshots = parse_screenshots_vdf(config.steam_root, config.steam_user_id)
    logger.info("Parsed %d screenshot metadata entries from VDF.", len(vdf_screenshots))

    logger.info("Discovering normal Steam screenshots under %s", config.steam_root)
    screenshots = find_normal_screenshots(config.steam_root, config.steam_user_id)
    logger.info("Found %d normal Steam screenshot file(s).", len(screenshots))

    app_ids = {screenshot.app_id for screenshot in vdf_screenshots if screenshot.app_id}
    for screenshot in screenshots:
        app_id = extract_app_id_from_path(screenshot)
        if app_id:
            app_ids.add(app_id)

    logger.info("Resolving game names for %d Steam app id(s).", len(app_ids))
    app_name_resolution = resolve_app_names(
        app_ids=app_ids,
        steam_root=config.steam_root,
        cache_path=config.output_dir / "app_names_cache.json",
        overrides_path=config.app_names_overrides_path,
        shortcut_names=parse_shortcut_names(config.steam_root, config.steam_user_id),
    )
    logger.info(
        "Resolved game names: overrides=%d local=%d cache=%d remote=%d fallback=%d",
        app_name_resolution.override_hits,
        app_name_resolution.local_hits,
        app_name_resolution.cache_hits,
        app_name_resolution.remote_hits,
        app_name_resolution.fallbacks,
    )
    if app_name_resolution.unknown_app_ids:
        logger.warning(
            "Unknown Steam app ids: %s",
            ", ".join(app_name_resolution.unknown_app_ids),
        )

    logger.info("Building screenshot candidates.")
    candidates = build_screenshot_candidates(
        screenshots,
        uncompressed_dir=config.steam_uncompressed_dir,
        vdf_screenshots=vdf_screenshots,
        app_names=app_name_resolution.names,
    )
    candidates = _filter_candidates(candidates, config.app_id_filter, config.limit)
    using_uncompressed = sum(1 for candidate in candidates if candidate.uncompressed_path)
    summary = SyncSummary(
        found=len(candidates),
        using_uncompressed=using_uncompressed,
        using_normal=len(candidates) - using_uncompressed,
        app_ids_total=len(app_ids),
        app_ids_identified=len(app_ids) - app_name_resolution.fallbacks,
        app_ids_unknown=app_name_resolution.fallbacks,
    )

    for candidate in candidates:
        logger.debug(
            "Screenshot candidate app_id=%s game_name=%s timestamp=%s normal_path=%s uncompressed_path=%s chosen_path=%s",
            candidate.app_id,
            candidate.game_name,
            candidate.timestamp,
            candidate.normal_path,
            candidate.uncompressed_path,
            candidate.chosen_path,
        )

    return candidates, summary


def _run_dry_run(candidates: list[ScreenshotCandidate], config: Config) -> None:
    """Write the dry-run report without preparing files or contacting Immich."""

    logger.info("Dry run enabled. No uploads or file changes will be performed.")
    report_path = write_dry_run_report(candidates, config.output_dir / "reports")
    if report_path is not None:
        logger.info("Wrote dry-run report to %s", report_path)


def _run_uploads(
    candidates: list[ScreenshotCandidate],
    config: Config,
    summary: SyncSummary,
    immich_client: ImmichClient,
) -> int:
    """Upload all candidates to Immich and update the shared sync summary."""

    upload_state = UploadState(config.output_dir / "upload_state.sqlite")
    candidate_asset_ids = [
        (candidate, build_device_asset_id(candidate)) for candidate in candidates
    ]

    logger.info("Uploading selected source files to Immich.")
    pending_uploads: list[PendingUpload] = []
    pending_followups: list[PendingFollowup] = []
    for candidate, device_asset_id in candidate_asset_ids:
        pending_upload, pending_followup = _prepare_candidate_upload(
            candidate,
            device_asset_id,
            config,
            summary,
            immich_client,
            upload_state,
        )
        if pending_upload is not None:
            pending_uploads.append(pending_upload)
        if pending_followup is not None:
            pending_followups.append(pending_followup)

    pending_followups.extend(
        _upload_new_assets(pending_uploads, config, summary, immich_client, upload_state)
    )
    _complete_batched_followups(pending_followups, immich_client, upload_state)
    return 0


def _prepare_candidate_upload(
    candidate: ScreenshotCandidate,
    device_asset_id: str,
    config: Config,
    summary: SyncSummary,
    immich_client: ImmichClient,
    upload_state: UploadState,
) -> tuple[PendingUpload | None, PendingFollowup | None]:
    """Prepare one candidate for upload or retry existing follow-ups."""

    album_name = album_name_for_candidate(
        candidate,
        config.album_mode,
        config.single_album_name,
        config.album_prefix,
    )
    tag_names = tag_names_for_candidate(candidate)

    try:
        if upload_state.has(device_asset_id):
            asset_id = upload_state.get_asset_id(device_asset_id)
            if asset_id is None:
                message = "Local upload record is missing Immich asset_id"
                upload_state.record_error(device_asset_id, message)
                upload_state.save()
                summary.failed += 1
                logger.warning(
                    "Could not resume locally-recorded asset device_asset_id=%s path=%s: %s",
                    device_asset_id,
                    candidate.chosen_path,
                    message,
                )
                return None, None

            upload_state.prepare_followups(device_asset_id, album_name, tag_names)
            if upload_state.is_complete(device_asset_id, album_name, tag_names):
                summary.skipped += 1
                logger.debug(
                    "Skipping completed local asset device_asset_id=%s path=%s",
                    device_asset_id,
                    candidate.chosen_path,
                )
                return None, None

            logger.info(
                "Queued incomplete Immich follow-ups asset_id=%s app_id=%s album=%s",
                asset_id,
                candidate.app_id,
                album_name,
            )
            pending_followup = PendingFollowup(
                device_asset_id=device_asset_id,
                asset_id=asset_id,
                album_name=album_name,
                tag_names=tag_names,
            )
            upload_state.save()
            summary.skipped += 1
            return None, pending_followup

        logger.debug(
            "Queued source asset for upload app_id=%s path=%s",
            candidate.app_id,
            candidate.chosen_path,
        )
        return PendingUpload(candidate, device_asset_id, album_name, tag_names), None
    except (OSError, ImmichClientError) as error:
        summary.failed += 1
        logger.warning("Could not upload %s: %s", candidate.chosen_path, error)
        return None, None


def _upload_candidate(
    candidate: ScreenshotCandidate,
    device_asset_id: str,
    config: Config,
    summary: SyncSummary,
    immich_client: ImmichClient,
    upload_state: UploadState,
) -> None:
    """Upload one candidate, including album and tag follow-ups."""

    pending_upload, pending_followup = _prepare_candidate_upload(
        candidate,
        device_asset_id,
        config,
        summary,
        immich_client,
        upload_state,
    )
    pending_followups = [pending_followup] if pending_followup is not None else []
    if pending_upload is not None:
        pending_followups.extend(
            _upload_new_assets([pending_upload], config, summary, immich_client, upload_state)
        )
    _complete_batched_followups(pending_followups, immich_client, upload_state)


def _upload_new_assets(
    pending_uploads: list[PendingUpload],
    config: Config,
    summary: SyncSummary,
    immich_client: ImmichClient,
    upload_state: UploadState,
) -> list[PendingFollowup]:
    """Upload new assets, optionally in parallel, and return follow-up work."""

    if not pending_uploads:
        return []

    worker_count = min(config.upload_workers, len(pending_uploads))
    logger.info(
        "Uploading %d new source asset(s) with %d worker(s).",
        len(pending_uploads),
        worker_count,
    )

    if worker_count == 1:
        pending_followups: list[PendingFollowup] = []
        for processed_count, pending_upload in enumerate(pending_uploads, start=1):
            completed_upload = _upload_pending_asset(immich_client, pending_upload)
            pending_followup = _record_completed_upload(
                completed_upload, summary, upload_state
            )
            if pending_followup is not None:
                pending_followups.append(pending_followup)
            _log_upload_progress(processed_count, len(pending_uploads))
        return pending_followups

    pending_followups: list[PendingFollowup] = []
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = [
            executor.submit(_upload_pending_asset_with_new_client, config, pending_upload)
            for pending_upload in pending_uploads
        ]
        for processed_count, future in enumerate(as_completed(futures), start=1):
            pending_followup = _record_completed_upload(
                future.result(), summary, upload_state
            )
            if pending_followup is not None:
                pending_followups.append(pending_followup)
            _log_upload_progress(processed_count, len(pending_uploads))

    return pending_followups


def _log_upload_progress(processed_count: int, total_count: int) -> None:
    if _should_log_progress(processed_count, total_count):
        logger.info(
            "Upload progress: %d/%d asset(s) processed",
            processed_count,
            total_count,
        )


def _upload_pending_asset_with_new_client(
    config: Config, pending_upload: PendingUpload
) -> CompletedUpload:
    """Upload one pending asset using a worker-owned Immich client."""

    immich_client = ImmichClient(config.immich_base_url, config.immich_api_key)
    return _upload_pending_asset(immich_client, pending_upload)


def _upload_pending_asset(
    immich_client: ImmichClient, pending_upload: PendingUpload
) -> CompletedUpload:
    """Upload one pending asset and capture success or failure."""

    try:
        upload_result = immich_client.upload_asset(
            pending_upload.candidate,
            pending_upload.device_asset_id,
        )
        return CompletedUpload(pending_upload, upload_result=upload_result)
    except (OSError, ImmichClientError) as error:
        return CompletedUpload(pending_upload, error=error)


def _record_completed_upload(
    completed_upload: CompletedUpload,
    summary: SyncSummary,
    upload_state: UploadState,
) -> PendingFollowup | None:
    """Record an upload result and return it for later follow-ups."""

    pending_upload = completed_upload.pending
    candidate = pending_upload.candidate
    if completed_upload.error is not None:
        summary.failed += 1
        logger.warning("Could not upload %s: %s", candidate.chosen_path, completed_upload.error)
        return None

    upload_result = completed_upload.upload_result
    if upload_result is None:
        summary.failed += 1
        logger.warning("Could not upload %s: upload did not return a result", candidate.chosen_path)
        return None

    asset_id = upload_result.asset_id
    upload_state.record(
        pending_upload.device_asset_id,
        asset_id,
        candidate,
        pending_upload.album_name,
        pending_upload.tag_names,
    )
    upload_state.save()

    if upload_result.duplicate:
        summary.skipped += 1
        logger.info(
            "Immich reported duplicate asset app_id=%s album=%s asset_id=%s",
            candidate.app_id,
            pending_upload.album_name,
            asset_id,
        )
    else:
        summary.uploaded += 1
        logger.info(
            "Uploaded asset app_id=%s album=%s asset_id=%s",
            candidate.app_id,
            pending_upload.album_name,
            asset_id,
        )
    return PendingFollowup(
        device_asset_id=pending_upload.device_asset_id,
        asset_id=asset_id,
        album_name=pending_upload.album_name,
        tag_names=pending_upload.tag_names,
    )


def _complete_batched_followups(
    pending_followups: list[PendingFollowup],
    immich_client: ImmichClient,
    upload_state: UploadState,
) -> None:
    """Complete album/tag follow-ups in grouped Immich requests."""

    if not pending_followups:
        return

    logger.info(
        "Completing Immich album/tag follow-ups for %d asset(s).",
        len(pending_followups),
    )
    by_album: dict[str, list[PendingFollowup]] = {}
    by_tag: dict[str, list[PendingFollowup]] = {}
    remaining_tags: dict[str, set[str]] = {}
    for followup in pending_followups:
        if upload_state.needs_album(followup.device_asset_id):
            by_album.setdefault(followup.album_name, []).append(followup)
        if upload_state.needs_tags(followup.device_asset_id):
            remaining_tags[followup.device_asset_id] = set(followup.tag_names)
            for name in followup.tag_names:
                by_tag.setdefault(name, []).append(followup)

    for name, followups in by_album.items():
        for device_id in _assign_followups("album", name, followups, immich_client, upload_state):
            upload_state.mark_album_added(device_id)

    for name, followups in by_tag.items():
        for device_id in _assign_followups("tag", name, followups, immich_client, upload_state):
            remaining_tags[device_id].discard(name)

    for device_id, missing in remaining_tags.items():
        if not missing:
            upload_state.mark_tags_added(device_id)
    upload_state.save()


def _assign_followups(
    kind: Literal["album", "tag"],
    name: str,
    followups: list[PendingFollowup],
    immich_client: ImmichClient,
    upload_state: UploadState,
) -> Iterator[str]:
    """Yield the local IDs confirmed for one album or tag, retrying failures once."""

    if kind == "album":
        resolve = immich_client.get_or_create_album
        assign_batch = immich_client.add_assets_to_album
        assign_one = immich_client.add_asset_to_album
    else:
        resolve = immich_client.get_or_create_tag
        assign_batch = immich_client.tag_assets
        assign_one = immich_client.tag_asset

    # Duplicate uploads can give distinct local screenshots the same Immich ID.
    local_ids: dict[str, list[str]] = {}
    for followup in followups:
        local_ids.setdefault(followup.asset_id, []).append(followup.device_asset_id)

    asset_ids = list(local_ids)
    total = (len(asset_ids) + FOLLOWUP_BATCH_SIZE - 1) // FOLLOWUP_BATCH_SIZE
    for start in range(0, len(asset_ids), FOLLOWUP_BATCH_SIZE):
        chunk = asset_ids[start : start + FOLLOWUP_BATCH_SIZE]
        try:
            target_id = resolve(name)
            failures = assign_batch(target_id, chunk)
        except ImmichClientError as error:
            logger.warning("Could not batch assign %s %s: %s", kind, name, error)
            failures = dict.fromkeys(chunk, str(error))

        for asset_id in chunk:
            if asset_id in failures:
                try:
                    assign_one(resolve(name), asset_id)
                except ImmichClientError as error:
                    logger.warning("Could not assign %s %s to %s: %s", kind, name, asset_id, error)
                    prefix = "album" if kind == "album" else "tags"
                    for device_id in local_ids[asset_id]:
                        upload_state.record_error(device_id, f"{prefix}: {error}")
                    continue
            yield from local_ids[asset_id]

        processed = start // FOLLOWUP_BATCH_SIZE + 1
        if _should_log_progress(processed, total):
            logger.info(
                "%s follow-up progress for %s: %d/%d chunk(s) processed",
                kind.capitalize(),
                name,
                processed,
                total,
            )


def _build_verified_immich_client(config: Config) -> ImmichClient | None:
    """Create an Immich client and verify the server is supported."""

    if not config.immich_base_url or not config.immich_api_key:
        logger.error(
            "Immich base URL and API key are required for non-dry-run uploads. "
            "Set STEAM2IMMICH_IMMICH_BASE_URL and STEAM2IMMICH_IMMICH_API_KEY."
        )
        return None

    try:
        immich_client = ImmichClient(config.immich_base_url, config.immich_api_key)
        immich_client.require_v4()
    except ImmichClientError as error:
        logger.error("Could not verify Immich v4 server: %s", error)
        return None

    return immich_client


def print_summary(summary: SyncSummary) -> None:
    """Print the human-readable sync summary shown at the end of a run."""

    print("Summary")
    print(f"  Found: {summary.found}")
    print(f"  Using uncompressed: {summary.using_uncompressed}")
    print(f"  Using normal: {summary.using_normal}")
    print(f"  App IDs total: {summary.app_ids_total}")
    print(f"  App IDs identified: {summary.app_ids_identified}")
    print(f"  App IDs unknown: {summary.app_ids_unknown}")
    print(f"  Uploaded: {summary.uploaded}")
    print(f"  Skipped: {summary.skipped}")
    print(f"  Failed: {summary.failed}")


def _filter_candidates(
    candidates: list[ScreenshotCandidate], app_id: str | None, limit: int | None
) -> list[ScreenshotCandidate]:
    """Apply optional app ID and limit filters to discovered candidates."""

    before = len(candidates)
    filtered = candidates

    if app_id:
        filtered = [candidate for candidate in filtered if candidate.app_id == app_id]

    if limit is not None:
        filtered = filtered[:limit]

    if app_id or limit is not None:
        logger.info(
            "Filtered candidates: before=%d after=%d app_id=%s limit=%s",
            before,
            len(filtered),
            app_id or "",
            limit or "",
        )

    return filtered
