"""Small isolated Immich API client for uploads and album assignment."""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from .models import ScreenshotCandidate


logger = logging.getLogger("steam2immich.immich_client")

DEVICE_ID = "steam2immich"
REQUEST_TIMEOUT_SECONDS = 30
ALBUM_SEARCH_PAGE_SIZE = 1000


@dataclass(frozen=True)
class UploadResult:
    """Result returned by Immich after an asset upload."""

    asset_id: str
    duplicate: bool = False


class ImmichClient:
    """Wrapper around the Immich API calls used by steam2immich."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        timeout: int = REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        self.base_url = _normalize_base_url(base_url)
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Accept": "application/json",
                "x-api-key": api_key,
            }
        )
        self._album_cache: dict[str, str] = {}
        self._album_membership_cache: dict[str, set[str]] = {}
        self._tag_cache: dict[str, str] = {}
        self._tag_cache_loaded = False

    def require_v4(self) -> None:
        """Verify the connected Immich server is running v4."""

        try:
            response = self.session.get(self._url("/server/version"), timeout=self.timeout)
        except requests.RequestException as error:
            raise ImmichClientError(f"Immich server version request failed: {error}") from error

        payload = self._json_response(response, "server version")
        if not isinstance(payload, dict):
            raise ImmichClientError(f"Server version response was not an object: {payload}")

        if not _is_v4(payload):
            raise ImmichClientError(
                f"Unsupported Immich server version {payload}. steam2immich requires Immich v4"
            )

    def upload_asset(self, candidate: ScreenshotCandidate, device_asset_id: str) -> UploadResult:
        """Upload one source asset read-only and return the Immich upload result."""

        path = candidate.chosen_path
        data = {
            "fileCreatedAt": _file_created_at(path, candidate),
            "fileModifiedAt": _file_modified_at(path),
            "filename": path.name,
        }

        try:
            with path.open("rb") as file:
                response = self.session.post(
                    self._url("/assets"),
                    data=data,
                    files={"assetData": (path.name, file)},
                    timeout=self.timeout,
                )
        except requests.RequestException as error:
            raise ImmichClientError(f"Immich upload asset request failed: {error}") from error

        payload = self._json_response(response, "upload asset")
        asset_id = payload.get("id")
        if not asset_id:
            raise ImmichClientError(f"Upload response did not include an asset id: {payload}")

        return UploadResult(
            asset_id=str(asset_id),
            duplicate=payload.get("status") == "duplicate",
        )

    def get_or_create_album(self, name: str) -> str:
        """Return an existing album ID by name, or create the album."""

        album_id = self.get_album(name)
        if album_id is not None:
            return album_id

        try:
            response = self.session.post(
                self._url("/albums"),
                json={"albumName": name},
                timeout=self.timeout,
            )
        except requests.RequestException as error:
            raise ImmichClientError(f"Immich create album request failed: {error}") from error

        payload = self._json_response(response, "create album")
        album_id = payload.get("id")
        if not album_id:
            raise ImmichClientError(f"Create album response did not include an id: {payload}")

        self._album_cache[name] = str(album_id)
        return str(album_id)

    def add_asset_to_album(self, album_id: str, asset_id: str) -> None:
        """Add one uploaded asset to an Immich album."""

        failures = self.add_assets_to_album(album_id, [asset_id])
        if asset_id in failures:
            raise ImmichClientError(f"Album assignment failed for {asset_id}: {failures[asset_id]}")

    def add_assets_to_album(self, album_id: str, asset_ids: list[str]) -> dict[str, str]:
        """Return errors keyed by asset ID for unconfirmed album assignments."""

        return self._assign_assets(f"/albums/{album_id}/assets", asset_ids)

    def get_asset(self, asset_id: str) -> dict[str, Any] | None:
        """Return one Immich asset, or None when it no longer exists."""

        try:
            response = self.session.get(
                self._url(f"/assets/{asset_id}"),
                timeout=self.timeout,
            )
        except requests.RequestException as error:
            raise ImmichClientError(f"Immich get asset request failed: {error}") from error

        if _is_missing_asset_response(response):
            return None

        payload = self._json_response(response, "get asset")
        if not isinstance(payload, dict):
            raise ImmichClientError(f"Get asset response was not an object: {payload}")
        return payload

    def album_contains_asset(self, album_name: str, asset_id: str) -> bool:
        """Return whether an album exists and contains an asset."""

        album_id = self.get_album(album_name)
        if album_id is None:
            return False

        return asset_id in self._album_asset_ids(album_id)

    def _album_asset_ids(self, album_id: str) -> set[str]:
        """Return all asset IDs in an album using Immich v4 metadata search."""

        if album_id in self._album_membership_cache:
            return self._album_membership_cache[album_id]

        asset_ids: set[str] = set()
        cursor = None
        seen_cursors: set[str] = set()
        logger.info("Loading Immich album membership album_id=%s", album_id)
        while True:
            payload = self._search_album_assets_page(album_id, cursor)
            assets = payload.get("assets")
            if not isinstance(assets, dict):
                raise ImmichClientError(
                    f"Search metadata response did not include assets for album {album_id!r}"
                )

            items = assets.get("items")
            if not isinstance(items, list):
                raise ImmichClientError(
                    f"Search metadata assets response did not include items for album {album_id!r}"
                )

            for item in items:
                item_id = item.get("id") if isinstance(item, dict) else None
                if not isinstance(item_id, str) or not item_id.strip():
                    raise ImmichClientError(f"Invalid asset in search results for album {album_id!r}")
                asset_ids.add(item_id)

            logger.info(
                "Loading Immich album membership album_id=%s page=%s assets_so_far=%d",
                album_id,
                len(seen_cursors) + 1,
                len(asset_ids),
            )
            if "nextCursor" not in assets:
                raise ImmichClientError(f"Missing nextCursor for album {album_id!r}")
            cursor = assets["nextCursor"]
            if cursor is None:
                break
            if not isinstance(cursor, str) or not cursor.strip() or cursor in seen_cursors:
                raise ImmichClientError(f"Invalid or repeated nextCursor for album {album_id!r}")
            seen_cursors.add(cursor)

        self._album_membership_cache[album_id] = asset_ids
        logger.info(
            "Loaded Immich album membership album_id=%s asset_count=%d",
            album_id,
            len(asset_ids),
        )
        return asset_ids

    def _search_album_assets_page(self, album_id: str, cursor: str | None) -> dict[str, Any]:
        """Fetch one page of assets scoped to an Immich album."""

        query: dict[str, Any] = {
            "filter": {"albumIds": {"any": [album_id]}},
            "size": ALBUM_SEARCH_PAGE_SIZE,
        }
        if cursor is not None:
            query["cursor"] = cursor
        try:
            response = self.session.post(
                self._url("/search/metadata"),
                json=query,
                timeout=self.timeout,
            )
        except requests.RequestException as error:
            raise ImmichClientError(
                f"Immich search album assets request failed: {error}"
            ) from error

        payload = self._json_response(response, "search album assets")
        if not isinstance(payload, dict):
            raise ImmichClientError(f"Search metadata response was not an object: {payload}")
        return payload

    def asset_has_tags(self, asset: dict[str, Any], tag_names: list[str]) -> bool:
        """Return whether an asset response includes all desired tag names."""

        tag_values = asset.get("tags")
        if not isinstance(tag_values, list):
            raise ImmichClientError("Get asset response did not include tag membership")

        actual_names: set[str] = set()
        for tag in tag_values:
            if isinstance(tag, dict):
                actual_names.update(
                    _normalize_tag_name(tag_name) for tag_name in _tag_name_candidates(tag)
                )
            elif isinstance(tag, str):
                actual_names.add(_normalize_tag_name(tag))

        desired_names = {_normalize_tag_name(tag_name) for tag_name in tag_names}
        return desired_names.issubset(actual_names)

    def get_album(self, name: str) -> str | None:
        """Return an existing album ID by name without creating it."""

        if name in self._album_cache:
            return self._album_cache[name]

        for album in self._list_albums():
            album_name = album.get("albumName") or album.get("title")
            album_id = album.get("id")
            if album_name == name and album_id:
                self._album_cache[name] = str(album_id)
                return str(album_id)

        return None

    def get_tag(self, name: str) -> str | None:
        """Return an existing tag ID by name, if Immich already has it."""

        normalized = _normalize_tag_name(name)
        if normalized in self._tag_cache:
            return self._tag_cache[normalized]

        if not self._tag_cache_loaded:
            self._refresh_tag_cache()

        return self._tag_cache.get(normalized)

    def create_tag(self, name: str) -> str:
        """Upsert a complete tag path, creating missing parents on the server."""

        path = _normalize_tag_name(name)
        try:
            response = self.session.put(
                self._url("/tags"),
                json={"tags": [path]},
                timeout=self.timeout,
            )
        except requests.RequestException as error:
            raise ImmichClientError(f"Immich upsert tag request failed: {error}") from error

        payload = self._json_response(response, "upsert tag")
        if isinstance(payload, list):
            for tag in payload:
                if not isinstance(tag, dict) or tag.get("value") != path:
                    continue
                tag_id = tag.get("id")
                if isinstance(tag_id, str) and tag_id.strip():
                    self._tag_cache[path] = tag_id
                    return tag_id
        raise ImmichClientError(f"Upsert response did not include an ID for tag {path!r}")

    def get_or_create_tag(self, name: str) -> str:
        """Return an existing tag ID by name, or create the tag."""

        tag_id = self.get_tag(name)
        if tag_id is not None:
            return tag_id
        return self.create_tag(name)

    def tag_asset(self, tag_id: str, asset_id: str) -> None:
        """Apply one tag to one uploaded asset."""

        failures = self.tag_assets(tag_id, [asset_id])
        if asset_id in failures:
            raise ImmichClientError(f"Tag assignment failed for {asset_id}: {failures[asset_id]}")

    def tag_assets(self, tag_id: str, asset_ids: list[str]) -> dict[str, str]:
        """Return errors keyed by asset ID for unconfirmed tag assignments."""

        return self._assign_assets(f"/tags/{tag_id}/assets", asset_ids)

    def _assign_assets(self, path: str, asset_ids: list[str]) -> dict[str, str]:
        """Check each result, even when Immich returns HTTP 200 for the batch."""

        if not asset_ids:
            return {}

        try:
            response = self.session.put(
                self._url(path),
                json={"ids": asset_ids},
                timeout=self.timeout,
            )
        except requests.RequestException as error:
            raise ImmichClientError(f"Immich assignment request failed: {error}") from error

        results = self._json_response(response, "assign assets")
        if not isinstance(results, list):
            raise ImmichClientError("Assignment response was not a list")

        failures = dict.fromkeys(asset_ids, "missing result")
        seen: set[str] = set()
        for result in results:
            if not isinstance(result, dict):
                continue
            asset_id = result.get("id")
            if not isinstance(asset_id, str):
                continue
            if asset_id in seen:
                failures[asset_id] = "multiple results for the same asset"
                continue
            if asset_id not in failures:
                continue
            seen.add(asset_id)
            success = result.get("success")
            error = result.get("error")
            if (success is True and error is None) or (success is False and error == "duplicate"):
                del failures[asset_id]
            else:
                failures[asset_id] = error if isinstance(error, str) and error else "invalid result"
        return failures

    def _list_albums(self) -> list[dict[str, Any]]:
        """Fetch albums visible to the API key owner."""

        try:
            response = self.session.get(self._url("/albums"), timeout=self.timeout)
        except requests.RequestException as error:
            raise ImmichClientError(f"Immich list albums request failed: {error}") from error

        payload = self._json_response(response, "list albums")
        if not isinstance(payload, list):
            raise ImmichClientError(f"List albums response was not a list: {payload}")
        return [album for album in payload if isinstance(album, dict)]

    def _list_tags(self) -> list[dict[str, Any]]:
        """Fetch tags visible to the API key owner."""

        try:
            response = self.session.get(self._url("/tags"), timeout=self.timeout)
        except requests.RequestException as error:
            raise ImmichClientError(f"Immich list tags request failed: {error}") from error

        payload = self._json_response(response, "list tags")
        if not isinstance(payload, list):
            raise ImmichClientError(f"List tags response was not a list: {payload}")
        return [tag for tag in payload if isinstance(tag, dict)]

    def _refresh_tag_cache(self) -> None:
        """Load Immich tags into the local name-to-ID cache."""

        for tag in self._list_tags():
            tag_id = tag.get("id")
            if not isinstance(tag_id, str) or not tag_id.strip():
                continue

            for tag_name in _tag_name_candidates(tag):
                self._tag_cache[_normalize_tag_name(tag_name)] = str(tag_id)

        self._tag_cache_loaded = True

    def _url(self, path: str) -> str:
        """Build a full Immich API URL for an endpoint path."""

        return f"{self.base_url}{path}"

    def _json_response(self, response: requests.Response, action: str) -> Any:
        """Validate a response and decode JSON."""

        self._raise_for_status(response, action)
        try:
            return response.json()
        except ValueError as error:
            raise ImmichClientError(f"Could not decode Immich {action} response") from error

    def _raise_for_status(self, response: requests.Response, action: str) -> None:
        """Raise a readable client error for non-success responses."""

        if 200 <= response.status_code < 300:
            return

        raise ImmichClientError(
            f"Immich {action} failed with HTTP {response.status_code}: {response.text}"
        )


class ImmichClientError(RuntimeError):
    """Raised when an Immich API request fails."""


def build_device_asset_id(candidate: ScreenshotCandidate) -> str:
    """Build the stable local identity used for upload idempotency."""

    identity = f"{candidate.app_id}:{candidate.chosen_path.resolve()}"
    digest = hashlib.sha1(identity.encode("utf-8")).hexdigest()
    return f"{DEVICE_ID}:{digest}"


def album_name_for_candidate(candidate: ScreenshotCandidate, album_mode: str, single_name: str, prefix: str) -> str:
    """Resolve the target Immich album name for a screenshot candidate."""

    if album_mode == "per-game":
        return f"{prefix} {candidate.game_name}".strip()
    return single_name


def tag_names_for_candidate(candidate: ScreenshotCandidate) -> list[str]:
    """Return the fixed Steam tag set for a screenshot candidate."""

    return [
        "Steam",
        f"Steam/{candidate.game_name}",
        f"Steam App/{candidate.app_id}",
    ]


def _normalize_base_url(base_url: str) -> str:
    """Normalize user-configured Immich URLs to the API root."""

    normalized = base_url.strip().rstrip("/")
    if normalized.endswith("/api"):
        return normalized
    return f"{normalized}/api"


def _tag_name_candidates(tag: dict[str, Any]) -> list[str]:
    """Return possible names for a tag from known Immich response shapes."""

    # In v4 "name" is only the leaf. Never alias Other/Steam to the root Steam tag.
    for key in ("value", "path", "fullPath", "fullName"):
        value = tag.get(key)
        if isinstance(value, str) and value:
            return [value]

    name = tag.get("name")
    if not isinstance(name, str) or not name:
        return []
    parent = tag.get("parent")
    if isinstance(parent, dict):
        return [f"{prefix}/{name}" for prefix in _tag_name_candidates(parent)]
    return [] if tag.get("parentId") else [name]


def _normalize_tag_name(name: str) -> str:
    """Normalize tag names for exact cache lookup while preserving case."""

    return "/".join(part.strip() for part in name.strip().split("/") if part.strip())


def _is_missing_asset_response(response: requests.Response) -> bool:
    if response.status_code == 404:
        return True

    if response.status_code != 400:
        return False

    message = _response_message(response)
    normalized_message = message.lower()
    return "not found" in normalized_message and "asset.read" in normalized_message


def _response_message(response: requests.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text

    if isinstance(payload, dict):
        return str(payload.get("message", ""))
    return str(payload)


def _is_v4(payload: dict[str, Any]) -> bool:
    """Prefer the server's major field and accept an explicit v4 version string."""

    if "major" in payload:
        major = payload["major"]
        return (isinstance(major, int) and major == 4) or major == "4"

    version = payload.get("version")
    return isinstance(version, str) and re.fullmatch(
        r"v?4(?:\.[0-9]+){0,2}(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", version
    ) is not None


def _file_created_at(path: Path, candidate: ScreenshotCandidate) -> str:
    """Return the upload creation timestamp for Immich."""

    if candidate.timestamp is not None:
        timestamp = candidate.timestamp
        if timestamp.tzinfo is None:
            timestamp = timestamp.astimezone()
        return timestamp.isoformat()

    return _file_modified_at(path)


def _file_modified_at(path: Path) -> str:
    """Return the source file modification time as an ISO timestamp."""

    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
