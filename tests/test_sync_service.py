import logging
from pathlib import Path

import pytest
from conftest import FakeResponse, FakeSession

from steam2immich import sync_service
from steam2immich.config import Config
from steam2immich.immich_client import (
    ImmichClient,
    ImmichClientError,
    UploadResult,
    build_device_asset_id,
    tag_names_for_candidate,
)
from steam2immich.models import ScreenshotCandidate, SyncSummary
from steam2immich.sync_service import (
    _discover_candidates,
    _run_uploads,
    _upload_candidate,
    run_sync,
)
from steam2immich.upload_state import UploadState


def _config(tmp_path, steam_root: Path, **overrides) -> Config:
    values = {
        "immich_base_url": "",
        "immich_api_key": "",
        "steam_root": steam_root,
        "steam_user_id": "test-user",
        "steam_uncompressed_dir": None,
        "output_dir": tmp_path,
        "app_names_overrides_path": tmp_path / "app_names_overrides.json",
        "dry_run": True,
        "album_mode": "single",
        "single_album_name": "Steam Screenshots",
        "album_prefix": "Steam -",
        "log_level": "INFO",
        "limit": None,
        "app_id_filter": None,
        "audit_state": False,
        "upload_workers": 1,
    }
    values.update(overrides)
    return Config(**values)


def test_run_sync_returns_error_when_steam_user_id_is_missing(tmp_path, steam_root) -> None:
    # The service should preserve the CLI error code for missing required Steam user IDs.
    config = _config(tmp_path, steam_root, steam_user_id="")

    assert run_sync(config) == 2


def test_run_sync_dry_run_writes_report(tmp_path, steam_root, capsys, monkeypatch) -> None:
    # A dry run should complete without Immich credentials and write a CSV report.
    def unexpected_call(*args):
        raise AssertionError("Dry run accessed Immich or SQLite")

    monkeypatch.setattr(sync_service, "ImmichClient", unexpected_call)
    monkeypatch.setattr(sync_service, "UploadState", unexpected_call)
    config = _config(tmp_path, steam_root, dry_run=True, audit_state=True)

    assert run_sync(config) == 0

    reports = list((tmp_path / "reports").glob("steam2immich-report-*.csv"))
    assert len(reports) == 1
    assert "Summary" in capsys.readouterr().out


def test_run_sync_upload_requires_immich_config(tmp_path, steam_root) -> None:
    # Non-dry-run uploads should keep returning code 2 when Immich credentials are missing.
    config = _config(tmp_path, steam_root, dry_run=False)

    assert run_sync(config) == 2


def test_run_sync_validates_immich_before_discovery(tmp_path, steam_root, monkeypatch) -> None:
    # Non-dry-run sync should verify Immich v4 before doing Steam discovery work.
    fake_client = FakeImmichClient()
    monkeypatch.setattr(sync_service, "ImmichClient", lambda *_args: fake_client)
    monkeypatch.setattr(
        sync_service,
        "_discover_candidates",
        lambda *_args: ([], SyncSummary()),
    )

    def fake_run_uploads(*_args) -> int:
        assert fake_client.version_checked is True
        return 0

    monkeypatch.setattr(sync_service, "_run_uploads", fake_run_uploads)

    config = _config(
        tmp_path,
        steam_root,
        dry_run=False,
        immich_base_url="https://immich.example",
        immich_api_key="key",
    )

    assert run_sync(config) == 0
    assert fake_client.version_checked is True


def test_run_sync_returns_error_for_non_v4_immich(
    tmp_path, steam_root, monkeypatch
) -> None:
    # Unsupported Immich versions should fail closed before discovery.
    fake_client = FakeImmichClient(version_error=ImmichClientError("requires Immich v4"))
    monkeypatch.setattr(sync_service, "ImmichClient", lambda *_args: fake_client)
    monkeypatch.setattr(
        sync_service,
        "_discover_candidates",
        lambda *_args: (_ for _ in ()).throw(AssertionError("should not discover")),
    )

    config = _config(
        tmp_path,
        steam_root,
        audit_state=True,
        dry_run=False,
        immich_base_url="https://immich.example",
        immich_api_key="key",
    )

    assert run_sync(config) == 2
    assert fake_client.version_checked is True
    assert not (tmp_path / "upload_state.sqlite").exists()


def test_run_sync_audits_state_before_discovery(tmp_path, steam_root, monkeypatch) -> None:
    fake_client = FakeImmichClient()
    calls: list[str] = []
    monkeypatch.setattr(sync_service, "ImmichClient", lambda *_args: fake_client)
    monkeypatch.setattr(sync_service, "UploadState", lambda *_args: "upload-state")
    monkeypatch.setattr(
        sync_service,
        "audit_upload_state",
        lambda *_args: calls.append("audit"),
    )

    def fake_discover(*_args):
        calls.append("discover")
        return [], SyncSummary()

    monkeypatch.setattr(sync_service, "_discover_candidates", fake_discover)

    config = _config(
        tmp_path,
        steam_root,
        dry_run=False,
        immich_base_url="https://immich.example",
        immich_api_key="key",
        audit_state=True,
    )

    assert run_sync(config) == 0
    assert calls == ["audit", "discover"]


def test_discover_candidates_applies_app_id_and_limit_filters(tmp_path, steam_root) -> None:
    # Discovery should apply the configured app ID and limit filters before summarizing.
    config = _config(tmp_path, steam_root, app_id_filter="1086940", limit=1)

    candidates, summary = _discover_candidates(config)

    assert len(candidates) == 1
    assert candidates[0].app_id == "1086940"
    assert summary.found == 1


class FakeUploadState:
    def __init__(self, records: dict[str, dict] | None = None) -> None:
        self.records = records or {}
        self.record_calls: list[tuple[str, str, ScreenshotCandidate]] = []
        self.album_added: list[str] = []
        self.tags_added: list[str] = []
        self.errors: list[tuple[str, str]] = []
        self.save_count = 0

    def has(self, device_asset_id: str) -> bool:
        return device_asset_id in self.records

    def get_record(self, device_asset_id: str) -> dict | None:
        return self.records.get(device_asset_id)

    def get_asset_id(self, device_asset_id: str) -> str | None:
        record = self.get_record(device_asset_id)
        if record is None:
            return None
        asset_id = record.get("asset_id")
        return str(asset_id) if asset_id else None

    def record(
        self,
        device_asset_id: str,
        asset_id: str,
        candidate: ScreenshotCandidate,
        album_name: str | None = None,
        tag_names: list[str] | None = None,
    ) -> None:
        self.record_calls.append((device_asset_id, asset_id, candidate))
        self.records[device_asset_id] = {
            "asset_id": asset_id,
            "chosen_path": str(candidate.chosen_path),
            "album_name": album_name,
            "album_added": False,
            "tag_names": tag_names or [],
            "tags_added": False,
        }

    def prepare_followups(
        self, device_asset_id: str, album_name: str, tag_names: list[str]
    ) -> None:
        record = self.records.get(device_asset_id)
        if record is None:
            return
        if record.get("album_name") != album_name:
            record["album_name"] = album_name
            record["album_added"] = False
        if record.get("tag_names") != tag_names:
            record["tag_names"] = tag_names
            record["tags_added"] = False

    def is_complete(
        self, device_asset_id: str, album_name: str, tag_names: list[str]
    ) -> bool:
        record = self.records.get(device_asset_id)
        return (
            record is not None
            and record.get("asset_id") is not None
            and record.get("album_name") == album_name
            and record.get("tag_names") == tag_names
            and record.get("album_added") is True
            and record.get("tags_added") is True
        )

    def needs_album(self, device_asset_id: str) -> bool:
        record = self.records.get(device_asset_id)
        return record is not None and record.get("album_added") is not True

    def needs_tags(self, device_asset_id: str) -> bool:
        record = self.records.get(device_asset_id)
        return record is not None and record.get("tags_added") is not True

    def save(self) -> None:
        self.save_count += 1

    def mark_album_added(self, device_asset_id: str) -> None:
        self.album_added.append(device_asset_id)
        self.records[device_asset_id]["album_added"] = True

    def mark_tags_added(self, device_asset_id: str) -> None:
        self.tags_added.append(device_asset_id)
        self.records[device_asset_id]["tags_added"] = True

    def record_error(self, device_asset_id: str, message: str) -> None:
        self.errors.append((device_asset_id, message))
        self.records.setdefault(device_asset_id, {})["last_error"] = message


class FakeImmichClient:
    def __init__(
        self,
        upload_results: list[UploadResult] | None = None,
        version_error: ImmichClientError | None = None,
        album_error: ImmichClientError | None = None,
        tag_error: ImmichClientError | None = None,
    ) -> None:
        self.upload_results = upload_results or []
        self.version_error = version_error
        self.album_error = album_error
        self.tag_error = tag_error
        self.version_checked = False
        self.uploaded_candidates: list[ScreenshotCandidate] = []
        self.added_albums: list[tuple[str, str]] = []
        self.added_album_batches: list[tuple[str, list[str]]] = []
        self.tags: dict[str, str] = {}
        self.created_tags: list[str] = []
        self.tagged_assets: list[tuple[str, str]] = []
        self.tagged_asset_batches: list[tuple[str, list[str]]] = []

    def require_v4(self) -> None:
        self.version_checked = True
        if self.version_error is not None:
            raise self.version_error

    def upload_asset(
        self, candidate: ScreenshotCandidate, device_asset_id: str
    ) -> UploadResult:
        self.uploaded_candidates.append(candidate)
        if self.upload_results:
            return self.upload_results.pop(0)
        return UploadResult(f"asset-{len(self.uploaded_candidates)}")

    def get_or_create_album(self, name: str) -> str:
        return "album-id"

    def add_asset_to_album(self, album_id: str, asset_id: str) -> None:
        self.add_assets_to_album(album_id, [asset_id])

    def add_assets_to_album(self, album_id: str, asset_ids: list[str]) -> dict[str, str]:
        if self.album_error is not None:
            raise self.album_error
        self.added_album_batches.append((album_id, asset_ids))
        for asset_id in asset_ids:
            self.added_albums.append((album_id, asset_id))
        return {}

    def get_or_create_tag(self, name: str) -> str:
        return self.get_tag(name) or self.create_tag(name)

    def get_tag(self, name: str) -> str | None:
        return self.tags.get(name)

    def create_tag(self, name: str) -> str:
        self.created_tags.append(name)
        self.tags[name] = f"tag-{name}"
        return f"tag-{name}"

    def tag_asset(self, tag_id: str, asset_id: str) -> None:
        self.tag_assets(tag_id, [asset_id])

    def tag_assets(self, tag_id: str, asset_ids: list[str]) -> dict[str, str]:
        if self.tag_error is not None:
            raise self.tag_error
        self.tagged_asset_batches.append((tag_id, asset_ids))
        for asset_id in asset_ids:
            self.tagged_assets.append((tag_id, asset_id))
        return {}


def test_upload_candidate_skips_completed_locally_recorded_asset(
    tmp_path, steam_root, candidate_factory, monkeypatch
) -> None:
    # Fully completed local records should skip upload and follow-ups.
    candidate = candidate_factory()
    device_asset_id = build_device_asset_id(candidate)
    summary = SyncSummary()
    upload_state = FakeUploadState(
        {
            device_asset_id: {
                "asset_id": "asset-existing",
                "album_name": "Steam Screenshots",
                "album_added": True,
                "tag_names": tag_names_for_candidate(candidate),
                "tags_added": True,
            }
        }
    )
    immich_client = FakeImmichClient()

    _upload_candidate(
        candidate,
        device_asset_id,
        _config(tmp_path, steam_root),
        summary,
        immich_client,
        upload_state,
    )

    assert summary.skipped == 1
    assert immich_client.uploaded_candidates == []
    assert immich_client.added_albums == []
    assert immich_client.tagged_assets == []


def test_upload_candidate_uploads_when_not_known_locally(
    tmp_path, steam_root, candidate_factory, monkeypatch
) -> None:
    # New assets should upload from the selected source, record, album, and tag.
    candidate = candidate_factory()
    device_asset_id = build_device_asset_id(candidate)
    summary = SyncSummary()
    upload_state = FakeUploadState()
    immich_client = FakeImmichClient()

    _upload_candidate(
        candidate,
        device_asset_id,
        _config(tmp_path, steam_root),
        summary,
        immich_client,
        upload_state,
    )

    assert summary.uploaded == 1
    assert immich_client.uploaded_candidates == [candidate]
    assert upload_state.record_calls[0][0] == device_asset_id
    assert upload_state.record_calls[0][2] == candidate
    assert upload_state.records[device_asset_id]["asset_id"] == "asset-1"
    assert upload_state.records[device_asset_id]["album_name"] == "Steam Screenshots"
    assert upload_state.records[device_asset_id]["tag_names"] == tag_names_for_candidate(candidate)
    assert upload_state.album_added == [device_asset_id]
    assert upload_state.tags_added == [device_asset_id]
    assert not (tmp_path / "prepared").exists()


def test_upload_candidate_records_duplicate_upload_as_skipped(
    tmp_path, steam_root, candidate_factory, monkeypatch
) -> None:
    # Immich v4 reports duplicates from the upload response after receiving the asset.
    candidate = candidate_factory()
    device_asset_id = build_device_asset_id(candidate)
    summary = SyncSummary()
    upload_state = FakeUploadState()
    immich_client = FakeImmichClient([UploadResult("asset-duplicate", duplicate=True)])

    _upload_candidate(
        candidate,
        device_asset_id,
        _config(tmp_path, steam_root),
        summary,
        immich_client,
        upload_state,
    )

    assert summary.uploaded == 0
    assert summary.skipped == 1
    assert summary.failed == 0
    assert upload_state.record_calls == [(device_asset_id, "asset-duplicate", candidate)]
    assert upload_state.records[device_asset_id]["asset_id"] == "asset-duplicate"
    assert upload_state.album_added == [device_asset_id]
    assert upload_state.tags_added == [device_asset_id]


def test_upload_candidate_retries_missing_album_only(
    tmp_path, steam_root, candidate_factory
) -> None:
    # Existing uploads with incomplete album assignment should retry only album work.
    candidate = candidate_factory()
    device_asset_id = build_device_asset_id(candidate)
    upload_state = FakeUploadState(
        {
            device_asset_id: {
                "asset_id": "asset-existing",
                "album_name": "Steam Screenshots",
                "album_added": False,
                "tag_names": tag_names_for_candidate(candidate),
                "tags_added": True,
            }
        }
    )
    immich_client = FakeImmichClient()
    summary = SyncSummary()

    _upload_candidate(
        candidate,
        device_asset_id,
        _config(tmp_path, steam_root),
        summary,
        immich_client,
        upload_state,
    )

    assert summary.skipped == 1
    assert immich_client.uploaded_candidates == []
    assert immich_client.added_albums == [("album-id", "asset-existing")]
    assert immich_client.tagged_assets == []
    assert upload_state.records[device_asset_id]["album_added"] is True


def test_upload_candidate_retries_missing_tags_only(
    tmp_path, steam_root, candidate_factory
) -> None:
    # Existing uploads with incomplete tags should retry only tag work.
    candidate = candidate_factory()
    device_asset_id = build_device_asset_id(candidate)
    upload_state = FakeUploadState(
        {
            device_asset_id: {
                "asset_id": "asset-existing",
                "album_name": "Steam Screenshots",
                "album_added": True,
                "tag_names": tag_names_for_candidate(candidate),
                "tags_added": False,
            }
        }
    )
    immich_client = FakeImmichClient()
    summary = SyncSummary()

    _upload_candidate(
        candidate,
        device_asset_id,
        _config(tmp_path, steam_root),
        summary,
        immich_client,
        upload_state,
    )

    assert summary.skipped == 1
    assert immich_client.uploaded_candidates == []
    assert immich_client.added_albums == []
    assert len(immich_client.tagged_assets) == 3
    assert upload_state.records[device_asset_id]["tags_added"] is True


def test_upload_candidate_retries_when_album_name_changes(
    tmp_path, steam_root, candidate_factory
) -> None:
    # A target album change should reset and retry album assignment.
    candidate = candidate_factory()
    device_asset_id = build_device_asset_id(candidate)
    upload_state = FakeUploadState(
        {
            device_asset_id: {
                "asset_id": "asset-existing",
                "album_name": "Old Album",
                "album_added": True,
                "tag_names": tag_names_for_candidate(candidate),
                "tags_added": True,
            }
        }
    )
    immich_client = FakeImmichClient()
    summary = SyncSummary()

    _upload_candidate(
        candidate,
        device_asset_id,
        _config(tmp_path, steam_root),
        summary,
        immich_client,
        upload_state,
    )

    assert summary.skipped == 1
    assert upload_state.records[device_asset_id]["album_name"] == "Steam Screenshots"
    assert immich_client.added_albums == [("album-id", "asset-existing")]
    assert immich_client.tagged_assets == []


def test_upload_candidate_retries_when_tag_names_change(
    tmp_path, steam_root, candidate_factory
) -> None:
    # A desired tag change should reset and retry tag assignment.
    candidate = candidate_factory()
    device_asset_id = build_device_asset_id(candidate)
    upload_state = FakeUploadState(
        {
            device_asset_id: {
                "asset_id": "asset-existing",
                "album_name": "Steam Screenshots",
                "album_added": True,
                "tag_names": ["Steam"],
                "tags_added": True,
            }
        }
    )
    immich_client = FakeImmichClient()
    summary = SyncSummary()

    _upload_candidate(
        candidate,
        device_asset_id,
        _config(tmp_path, steam_root),
        summary,
        immich_client,
        upload_state,
    )

    assert summary.skipped == 1
    assert upload_state.records[device_asset_id]["tag_names"] == tag_names_for_candidate(candidate)
    assert immich_client.added_albums == []
    assert len(immich_client.tagged_assets) == 3


def test_upload_candidate_keeps_failed_followup_pending(
    tmp_path, steam_root, candidate_factory
) -> None:
    # Failed follow-ups should remain pending and record the error for next-run retry.
    candidate = candidate_factory()
    device_asset_id = build_device_asset_id(candidate)
    upload_state = FakeUploadState()
    immich_client = FakeImmichClient(album_error=ImmichClientError("album boom"))
    summary = SyncSummary()

    _upload_candidate(
        candidate,
        device_asset_id,
        _config(tmp_path, steam_root),
        summary,
        immich_client,
        upload_state,
    )

    assert summary.uploaded == 1
    assert upload_state.records[device_asset_id]["album_added"] is False
    assert upload_state.records[device_asset_id]["tags_added"] is True
    assert upload_state.records[device_asset_id]["last_error"] == "album: album boom"


def test_upload_candidate_does_not_reupload_malformed_local_record(
    tmp_path, steam_root, candidate_factory
) -> None:
    # Malformed local records should fail closed instead of risking a duplicate upload.
    candidate = candidate_factory()
    device_asset_id = build_device_asset_id(candidate)
    upload_state = FakeUploadState({device_asset_id: {"chosen_path": str(candidate.chosen_path)}})
    immich_client = FakeImmichClient()
    summary = SyncSummary()

    _upload_candidate(
        candidate,
        device_asset_id,
        _config(tmp_path, steam_root),
        summary,
        immich_client,
        upload_state,
    )

    assert summary.failed == 1
    assert immich_client.uploaded_candidates == []
    assert "missing Immich asset_id" in upload_state.records[device_asset_id]["last_error"]


def test_upload_candidate_reuses_existing_tags_without_creating(
    tmp_path, steam_root, candidate_factory
) -> None:
    # Existing Immich tags should be applied without duplicate create attempts.
    candidate = candidate_factory()
    device_asset_id = build_device_asset_id(candidate)
    upload_state = FakeUploadState(
        {
            device_asset_id: {
                "asset_id": "asset-id",
                "album_name": "Steam Screenshots",
                "album_added": True,
                "tag_names": tag_names_for_candidate(candidate),
                "tags_added": False,
            }
        }
    )
    immich_client = FakeImmichClient()
    immich_client.tags = {
        "Steam": "tag-steam",
        "Steam/Baldur's Gate 3": "tag-game",
        "Steam App/1086940": "tag-app",
    }

    _upload_candidate(
        candidate, device_asset_id, _config(tmp_path, steam_root), SyncSummary(),
        immich_client, upload_state,
    )

    assert immich_client.created_tags == []
    assert immich_client.tagged_assets == [
        ("tag-steam", "asset-id"),
        ("tag-game", "asset-id"),
        ("tag-app", "asset-id"),
    ]
    assert upload_state.tags_added == [device_asset_id]


def test_run_uploads_does_not_check_server_existing_assets(
    tmp_path, steam_root, candidate_factory, monkeypatch, caplog
) -> None:
    # Upload orchestration should rely on local state and v4 upload responses only.
    caplog.set_level(logging.INFO, logger="steam2immich")
    candidate = candidate_factory()
    fake_client = FakeImmichClient()
    monkeypatch.setattr(sync_service, "UploadState", lambda *_args: FakeUploadState())

    exit_code = _run_uploads(
        [candidate],
        _config(
            tmp_path,
            steam_root,
            dry_run=False,
            immich_base_url="https://immich.example",
            immich_api_key="key",
        ),
        SyncSummary(),
        fake_client,
    )

    assert exit_code == 0
    assert fake_client.uploaded_candidates == [candidate]
    assert "Upload progress: 1/1 asset(s) processed" in caplog.text


def test_run_uploads_uses_worker_clients_for_parallel_new_uploads(
    tmp_path, steam_root, candidate_factory, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.INFO, logger="steam2immich")
    state = FakeUploadState()
    uploaded_paths: list[str] = []

    class WorkerImmichClient:
        def __init__(self, *_args) -> None:
            pass

        def upload_asset(
            self, candidate: ScreenshotCandidate, device_asset_id: str
        ) -> UploadResult:
            uploaded_paths.append(str(candidate.chosen_path))
            return UploadResult(f"asset-{candidate.chosen_path.stem}")

    candidate_one = candidate_factory(chosen_path=tmp_path / "one.png")
    candidate_two = candidate_factory(chosen_path=tmp_path / "two.png")
    main_client = FakeImmichClient()
    monkeypatch.setattr(sync_service, "UploadState", lambda *_args: state)
    monkeypatch.setattr(sync_service, "ImmichClient", WorkerImmichClient)

    exit_code = _run_uploads(
        [candidate_one, candidate_two],
        _config(
            tmp_path,
            steam_root,
            dry_run=False,
            immich_base_url="https://immich.example",
            immich_api_key="key",
            upload_workers=2,
        ),
        SyncSummary(),
        main_client,
    )

    assert exit_code == 0
    assert sorted(uploaded_paths) == sorted(
        [str(candidate_one.chosen_path), str(candidate_two.chosen_path)]
    )
    assert main_client.uploaded_candidates == []
    assert sorted(record["asset_id"] for record in state.records.values()) == [
        "asset-one",
        "asset-two",
    ]
    assert len(main_client.added_albums) == 2
    assert "Upload progress: 1/2 asset(s) processed" in caplog.text
    assert "Upload progress: 2/2 asset(s) processed" in caplog.text


def test_run_uploads_completes_new_uploads_before_followups(
    tmp_path, steam_root, candidate_factory, monkeypatch
) -> None:
    state = FakeUploadState()
    events: list[str] = []

    class EventImmichClient(FakeImmichClient):
        def upload_asset(
            self, candidate: ScreenshotCandidate, device_asset_id: str
        ) -> UploadResult:
            events.append(f"upload:{candidate.chosen_path.stem}")
            return UploadResult(f"asset-{candidate.chosen_path.stem}")

        def add_assets_to_album(self, album_id: str, asset_ids: list[str]) -> dict[str, str]:
            events.append(f"album:{','.join(asset_ids)}")
            return super().add_assets_to_album(album_id, asset_ids)

        def tag_assets(self, tag_id: str, asset_ids: list[str]) -> dict[str, str]:
            events.append(f"tag:{','.join(asset_ids)}")
            return super().tag_assets(tag_id, asset_ids)

    candidate_one = candidate_factory(chosen_path=tmp_path / "one.png")
    candidate_two = candidate_factory(chosen_path=tmp_path / "two.png")
    monkeypatch.setattr(sync_service, "UploadState", lambda *_args: state)

    exit_code = _run_uploads(
        [candidate_one, candidate_two],
        _config(
            tmp_path,
            steam_root,
            dry_run=False,
            immich_base_url="https://immich.example",
            immich_api_key="key",
        ),
        SyncSummary(),
        EventImmichClient(),
    )

    assert exit_code == 0
    first_followup_index = min(
        index
        for index, event in enumerate(events)
        if event.startswith(("album:", "tag:"))
    )
    assert events[:first_followup_index] == ["upload:one", "upload:two"]


def test_run_uploads_batches_album_and_tag_followups(
    tmp_path, steam_root, candidate_factory, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.INFO, logger="steam2immich")
    state = FakeUploadState()
    candidate_one = candidate_factory(chosen_path=tmp_path / "one.png")
    candidate_two = candidate_factory(chosen_path=tmp_path / "two.png")
    immich_client = FakeImmichClient()
    monkeypatch.setattr(sync_service, "UploadState", lambda *_args: state)

    exit_code = _run_uploads(
        [candidate_one, candidate_two],
        _config(
            tmp_path,
            steam_root,
            dry_run=False,
            immich_base_url="https://immich.example",
            immich_api_key="key",
        ),
        SyncSummary(),
        immich_client,
    )

    assert exit_code == 0
    assert immich_client.added_album_batches == [("album-id", ["asset-1", "asset-2"])]
    assert sorted(immich_client.tagged_asset_batches) == sorted(
        [
            ("tag-Steam", ["asset-1", "asset-2"]),
            ("tag-Steam/Baldur's Gate 3", ["asset-1", "asset-2"]),
            ("tag-Steam App/1086940", ["asset-1", "asset-2"]),
        ]
    )
    assert sorted(state.album_added) == sorted(state.records)
    assert sorted(state.tags_added) == sorted(state.records)
    assert (
        "Album follow-up progress for Steam Screenshots: 1/1 chunk(s) processed"
        in caplog.text
    )
    assert "Tag follow-up progress for Steam: 1/1 chunk(s) processed" in caplog.text


def test_run_uploads_chunks_large_album_and_tag_batches(
    tmp_path, steam_root, candidate_factory, monkeypatch
) -> None:
    state = FakeUploadState()
    candidates = [
        candidate_factory(chosen_path=tmp_path / f"shot-{index}.png")
        for index in range(sync_service.FOLLOWUP_BATCH_SIZE + 1)
    ]
    immich_client = FakeImmichClient()
    monkeypatch.setattr(sync_service, "UploadState", lambda *_args: state)

    exit_code = _run_uploads(
        candidates,
        _config(
            tmp_path,
            steam_root,
            dry_run=False,
            immich_base_url="https://immich.example",
            immich_api_key="key",
        ),
        SyncSummary(),
        immich_client,
    )

    assert exit_code == 0
    assert [len(asset_ids) for _album_id, asset_ids in immich_client.added_album_batches] == [
        sync_service.FOLLOWUP_BATCH_SIZE,
        1,
    ]

    tag_batch_sizes_by_tag: dict[str, list[int]] = {}
    for tag_id, asset_ids in immich_client.tagged_asset_batches:
        tag_batch_sizes_by_tag.setdefault(tag_id, []).append(len(asset_ids))

    assert tag_batch_sizes_by_tag == {
        "tag-Steam": [sync_service.FOLLOWUP_BATCH_SIZE, 1],
        "tag-Steam/Baldur's Gate 3": [sync_service.FOLLOWUP_BATCH_SIZE, 1],
        "tag-Steam App/1086940": [sync_service.FOLLOWUP_BATCH_SIZE, 1],
    }
    assert sorted(state.album_added) == sorted(state.records)
    assert sorted(state.tags_added) == sorted(state.records)


def test_run_uploads_falls_back_when_album_batch_fails(
    tmp_path, steam_root, candidate_factory, monkeypatch
) -> None:
    state = FakeUploadState()

    class AlbumBatchFailsClient(FakeImmichClient):
        def add_assets_to_album(self, album_id: str, asset_ids: list[str]) -> dict[str, str]:
            if len(asset_ids) > 1:
                raise ImmichClientError("album batch boom")
            return super().add_assets_to_album(album_id, asset_ids)

    candidate_one = candidate_factory(chosen_path=tmp_path / "one.png")
    candidate_two = candidate_factory(chosen_path=tmp_path / "two.png")
    immich_client = AlbumBatchFailsClient()
    monkeypatch.setattr(sync_service, "UploadState", lambda *_args: state)

    exit_code = _run_uploads(
        [candidate_one, candidate_two],
        _config(
            tmp_path,
            steam_root,
            dry_run=False,
            immich_base_url="https://immich.example",
            immich_api_key="key",
        ),
        SyncSummary(),
        immich_client,
    )

    assert exit_code == 0
    assert immich_client.added_albums == [("album-id", "asset-1"), ("album-id", "asset-2")]
    assert sorted(state.album_added) == sorted(state.records)


def test_run_uploads_falls_back_only_for_failed_album_chunk(
    tmp_path, steam_root, candidate_factory, monkeypatch
) -> None:
    state = FakeUploadState()

    class OneAlbumChunkFailsClient(FakeImmichClient):
        def __init__(self) -> None:
            super().__init__()
            self.fallback_album_assets: list[str] = []

        def add_assets_to_album(self, album_id: str, asset_ids: list[str]) -> dict[str, str]:
            if asset_ids == ["asset-3", "asset-4"]:
                raise ImmichClientError("album chunk boom")
            return super().add_assets_to_album(album_id, asset_ids)

        def add_asset_to_album(self, album_id: str, asset_id: str) -> None:
            self.fallback_album_assets.append(asset_id)
            super().add_asset_to_album(album_id, asset_id)

    candidates = [
        candidate_factory(chosen_path=tmp_path / f"shot-{index}.png")
        for index in range(5)
    ]
    immich_client = OneAlbumChunkFailsClient()
    monkeypatch.setattr(sync_service, "FOLLOWUP_BATCH_SIZE", 2)
    monkeypatch.setattr(sync_service, "UploadState", lambda *_args: state)

    exit_code = _run_uploads(
        candidates,
        _config(
            tmp_path,
            steam_root,
            dry_run=False,
            immich_base_url="https://immich.example",
            immich_api_key="key",
        ),
        SyncSummary(),
        immich_client,
    )

    assert exit_code == 0
    assert immich_client.fallback_album_assets == ["asset-3", "asset-4"]
    assert [asset_ids for _album_id, asset_ids in immich_client.added_album_batches] == [
        ["asset-1", "asset-2"],
        ["asset-3"],
        ["asset-4"],
        ["asset-5"],
    ]
    assert sorted(state.album_added) == sorted(state.records)


def test_run_uploads_falls_back_when_tag_batch_fails(
    tmp_path, steam_root, candidate_factory, monkeypatch
) -> None:
    state = FakeUploadState()

    class TagBatchFailsClient(FakeImmichClient):
        def tag_assets(self, tag_id: str, asset_ids: list[str]) -> dict[str, str]:
            if len(asset_ids) > 1:
                raise ImmichClientError("tag batch boom")
            return super().tag_assets(tag_id, asset_ids)

    candidate_one = candidate_factory(chosen_path=tmp_path / "one.png")
    candidate_two = candidate_factory(chosen_path=tmp_path / "two.png")
    immich_client = TagBatchFailsClient()
    monkeypatch.setattr(sync_service, "UploadState", lambda *_args: state)

    exit_code = _run_uploads(
        [candidate_one, candidate_two],
        _config(
            tmp_path,
            steam_root,
            dry_run=False,
            immich_base_url="https://immich.example",
            immich_api_key="key",
        ),
        SyncSummary(),
        immich_client,
    )

    assert exit_code == 0
    assert len(immich_client.tagged_assets) == 6
    assert sorted(state.tags_added) == sorted(state.records)


def test_run_uploads_falls_back_only_for_failed_tag_chunk(
    tmp_path, steam_root, candidate_factory, monkeypatch
) -> None:
    state = FakeUploadState()

    class OneTagChunkFailsClient(FakeImmichClient):
        def __init__(self) -> None:
            super().__init__()
            self.fallback_tag_assets: list[tuple[str, str]] = []

        def tag_assets(self, tag_id: str, asset_ids: list[str]) -> dict[str, str]:
            if asset_ids == ["asset-3", "asset-4"]:
                raise ImmichClientError("tag chunk boom")
            return super().tag_assets(tag_id, asset_ids)

        def tag_asset(self, tag_id: str, asset_id: str) -> None:
            self.fallback_tag_assets.append((tag_id, asset_id))
            super().tag_asset(tag_id, asset_id)

    candidates = [
        candidate_factory(chosen_path=tmp_path / f"shot-{index}.png")
        for index in range(5)
    ]
    immich_client = OneTagChunkFailsClient()
    monkeypatch.setattr(sync_service, "FOLLOWUP_BATCH_SIZE", 2)
    monkeypatch.setattr(sync_service, "UploadState", lambda *_args: state)

    exit_code = _run_uploads(
        candidates,
        _config(
            tmp_path,
            steam_root,
            dry_run=False,
            immich_base_url="https://immich.example",
            immich_api_key="key",
        ),
        SyncSummary(),
        immich_client,
    )

    assert exit_code == 0
    assert sorted(immich_client.fallback_tag_assets) == sorted(
        [
            ("tag-Steam", "asset-3"),
            ("tag-Steam", "asset-4"),
            ("tag-Steam/Baldur's Gate 3", "asset-3"),
            ("tag-Steam/Baldur's Gate 3", "asset-4"),
            ("tag-Steam App/1086940", "asset-3"),
            ("tag-Steam App/1086940", "asset-4"),
        ]
    )
    assert sorted(state.tags_added) == sorted(state.records)


def test_run_uploads_batches_existing_incomplete_records_with_new_uploads(
    tmp_path, steam_root, candidate_factory, monkeypatch
) -> None:
    existing_candidate = candidate_factory(chosen_path=tmp_path / "existing.png")
    new_candidate = candidate_factory(chosen_path=tmp_path / "new.png")
    existing_device_asset_id = build_device_asset_id(existing_candidate)
    state = FakeUploadState(
        {
            existing_device_asset_id: {
                "asset_id": "asset-existing",
                "album_name": "Steam Screenshots",
                "album_added": False,
                "tag_names": tag_names_for_candidate(existing_candidate),
                "tags_added": False,
            }
        }
    )
    immich_client = FakeImmichClient()
    monkeypatch.setattr(sync_service, "UploadState", lambda *_args: state)

    exit_code = _run_uploads(
        [existing_candidate, new_candidate],
        _config(
            tmp_path,
            steam_root,
            dry_run=False,
            immich_base_url="https://immich.example",
            immich_api_key="key",
        ),
        SyncSummary(),
        immich_client,
    )

    assert exit_code == 0
    assert immich_client.uploaded_candidates == [new_candidate]
    assert immich_client.added_album_batches == [
        ("album-id", ["asset-existing", "asset-1"])
    ]
    assert sorted(state.album_added) == sorted(state.records)
    assert sorted(state.tags_added) == sorted(state.records)


@pytest.mark.parametrize("failed_target", ["album", "tag"])
def test_partial_assignment_retries_only_unconfirmed_ids_and_resumes_from_sqlite(
    tmp_path, steam_root, candidate_factory, failed_target
) -> None:
    config = _config(tmp_path, steam_root, dry_run=False)
    candidates = [candidate_factory(chosen_path=tmp_path / f"{n}.png") for n in range(5)]
    local_ids = [build_device_asset_id(candidate) for candidate in candidates]
    tags = tag_names_for_candidate(candidates[0])
    path = tmp_path / "upload_state.sqlite"
    state = UploadState(path)
    for index, asset_id in enumerate(["complete", "new", "present", "shared"]):
        state.record(local_ids[index], asset_id, candidates[index], config.single_album_name, tags)
    state.mark_album_added(local_ids[0])
    state.mark_tags_added(local_ids[0])

    # The fifth screenshot gets the same remote ID as the fourth on upload.
    albums = FakeResponse([{"albumName": config.single_album_name, "id": "album"}])
    tag_list = FakeResponse([{"value": name, "id": f"tag-{i}"} for i, name in enumerate(tags)])
    success = {"id": "new", "success": True}
    present = {"id": "present", "success": False, "error": "duplicate"}
    denied = {"id": "shared", "success": False, "error": "no_permission"}
    ok = FakeResponse([present, {"id": "shared", "success": True}, success])
    mixed = FakeResponse([denied, present, success])
    put_results = [ok, ok, ok, ok]
    failed_index = 0 if failed_target == "album" else 2
    put_results[failed_index:failed_index + 1] = [mixed, FakeResponse([denied])]
    client = ImmichClient("https://immich.example", "key")
    client.session = FakeSession({
        "get": [albums, tag_list],
        "post": [FakeResponse({"id": "shared", "status": "duplicate"})],
        "put": put_results,
    })

    assert _run_uploads(candidates, config, SyncSummary(), client) == 0
    puts = [(url, kw["json"]["ids"]) for method, url, kw in client.session.calls if method == "put"]
    assert len(puts) == 5
    retry = puts.pop(failed_index + 1)
    assert retry == (puts[failed_index][0], ["shared"])
    assert all(ids == ["new", "present", "shared"] for _, ids in puts)

    records = UploadState(path).records
    for local_id in local_ids[:3]:
        assert records[local_id]["album_added"] and records[local_id]["tags_added"]
    for local_id in local_ids[3:]:
        assert records[local_id]["asset_id"] == "shared"
        assert records[local_id]["album_added"] == (failed_target != "album")
        assert records[local_id]["tags_added"] == (failed_target != "tag")
        assert "no_permission" in records[local_id]["last_error"]

    # Reopen state with a fresh client. No upload or completed target should be retried.
    client = ImmichClient("https://immich.example", "key")
    already_applied = FakeResponse([{"id": "shared", "success": False, "error": "duplicate"}])
    applied = FakeResponse([{"id": "shared", "success": True}])
    client.session = FakeSession({
        "get": [albums if failed_target == "album" else tag_list],
        "put": [applied] if failed_target == "album" else [already_applied, applied, already_applied],
    })
    assert _run_uploads(candidates, config, SyncSummary(), client) == 0
    assert all(not remaining for remaining in client.session.responses.values())
    for method, _, kwargs in client.session.calls:
        if method == "put":
            assert kwargs["json"] == {"ids": ["shared"]}
    for record in UploadState(path).records.values():
        assert record["album_added"] and record["tags_added"]
        assert record["last_error"] is None


def test_unconfirmed_tag_creation_leaves_tags_pending(tmp_path, steam_root, candidate_factory):
    candidate = candidate_factory()
    state = FakeUploadState()
    client = ImmichClient("https://immich.example", "key")
    client.session = FakeSession({
        "post": [FakeResponse({"id": "asset", "status": "created"})],
        "get": [
            FakeResponse([{"albumName": "Steam Screenshots", "id": "album"}]),
            FakeResponse([]),
        ],
        "put": [FakeResponse([{"id": "asset", "success": True}])] + [FakeResponse([])] * 6,
    })
    local_id = build_device_asset_id(candidate)
    _upload_candidate(candidate, local_id, _config(tmp_path, steam_root), SyncSummary(), client, state)
    assert state.records[local_id]["album_added"]
    assert not state.records[local_id]["tags_added"]
    assert "ID for tag" in state.records[local_id]["last_error"]
