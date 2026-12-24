"""The Immich API, as one user sees it through one of their API keys."""

from collections.abc import Iterator, Sequence
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self

import httpx

from immich_icloud_sync.immich.errors import ImmichRefused, ImmichUnreachable
from immich_icloud_sync.immich.models import (
    Asset,
    AssetChanges,
    Destination,
    ServerVersion,
    Upload,
    User,
    Visibility,
)

TIMEOUT = httpx.Timeout(60.0)
MESSAGE_LENGTH = 300
BATCH = 500  # assets named per request
UNAVAILABLE = frozenset({502, 503, 504})
SEARCH_PAGE = 1000  # assets listed per request, the most Immich gives
BAD_REQUEST = 400


class ImmichClient:
    def __init__(
        self, url: str, api_key: str, *, transport: httpx.BaseTransport | None = None
    ) -> None:
        self.url = url
        self._http = httpx.Client(
            base_url=f"{url}/api",
            headers={"x-api-key": api_key, "Accept": "application/json"},
            timeout=TIMEOUT,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def version(self) -> ServerVersion:
        """The Immich version of the server; Noodle Gallery reports the Immich it is built on."""
        return ServerVersion.model_validate(self._call("GET", "/server/version"))

    def me(self) -> User:
        return User.model_validate(self._call("GET", "/users/me"))

    def permissions(self) -> frozenset[str]:
        return frozenset(self._call("GET", "/api-keys/me")["permissions"])

    def upload(
        self,
        file: Path,
        *,
        filename: str,
        taken_at: datetime,
        visibility: Visibility = Visibility.TIMELINE,
        favorite: bool = False,
        live_video: str | None = None,
        sidecar: bytes | None = None,
    ) -> Upload:
        """Upload one file, streamed from disk, with an XMP sidecar Immich reads before the file.

        A file Immich already holds is not copied, and its sidecar is not read. The file name is
        the one of its part: a `filename` field would also name the sidecar, which Immich refuses.
        """
        fields = {
            "fileCreatedAt": taken_at.isoformat(),
            "fileModifiedAt": taken_at.isoformat(),
            "visibility": visibility.value,
            "isFavorite": "true" if favorite else "false",
        }
        if live_video is not None:
            fields["livePhotoVideoId"] = live_video
        with file.open("rb") as content:
            parts: dict[str, Any] = {"assetData": (filename, content, "application/octet-stream")}
            if sidecar is not None:
                parts["sidecarData"] = ("sidecar.xmp", sidecar, "application/xml")
            answer = self._call("POST", "/assets", data=fields, files=parts)
        return Upload(id=answer["id"], duplicate=answer["status"] == "duplicate")

    def update(self, asset_ids: Sequence[str], changes: AssetChanges) -> None:
        self._call("PATCH", "/assets", json={"ids": list(asset_ids), **changes.as_json()})

    def find_destination(self, kind: Literal["space", "album"], name: str) -> Destination | None:
        """The space or album of that name the user is a member of, if there is exactly one."""
        if kind == "space":
            found = [
                Destination("space", str(space["id"]), str(space["name"]))
                for space in self._call("GET", "/shared-spaces")
                if space["name"] == name
            ]
        else:
            found = [
                Destination("album", str(album["id"]), str(album["albumName"]))
                for album in self._call("GET", "/albums")  # owned, and shared with the user
                if album["albumName"] == name
            ]
        return found[0] if len(found) == 1 else None

    def publish(self, destination: Destination, asset_ids: Sequence[str]) -> dict[str, str]:
        """Add assets to a space or an album; one already there stays as it is.

        Returns the assets refused, and why. An album answers asset by asset; a space refuses a
        whole batch for one asset (400), which is then asked for one by one. Any other refusal is
        the destination's, and raises.
        """
        refused: dict[str, str] = {}
        for start in range(0, len(asset_ids), BATCH):
            batch = list(asset_ids[start : start + BATCH])
            if destination.kind == "album":
                path = f"/albums/{destination.id}/assets"
                for result in self._call("PUT", path, json={"ids": batch}) or []:
                    if not result.get("success") and result.get("error") != "duplicate":
                        refused[str(result["id"])] = str(result.get("error", "refused"))
                continue
            try:
                self._add_to_space(destination, batch)
            except ImmichRefused as error:
                if error.status != BAD_REQUEST:
                    raise
                for asset in batch:
                    try:
                        self._add_to_space(destination, [asset])
                    except ImmichRefused as alone:
                        if alone.status != BAD_REQUEST:
                            raise
                        refused[asset] = alone.message
        return refused

    def _add_to_space(self, destination: Destination, asset_ids: list[str]) -> None:
        path = f"/shared-spaces/{destination.id}/assets"
        self._call("POST", path, json={"assetIds": asset_ids})

    def assets(self) -> Iterator[Asset]:
        """Every asset of the user an API key can reach: the timeline, the archive, and hidden
        ones such as the videos of Live Photos, the trash included. The locked folder is out of
        reach (design R5). The search also gives the assets of a partner the user shows in their
        timeline, which the user cannot change: they are left out."""
        user = self.me().id
        for visibility in (Visibility.TIMELINE, Visibility.ARCHIVE, Visibility.HIDDEN):
            search = {
                "filter": {"visibility": {"eq": visibility.value}},
                "size": SEARCH_PAGE,
                "withExif": True,
            }
            page: dict[str, Any] | None = search
            while page is not None:
                found = self._call("POST", "/search/metadata", json=page)["assets"]
                own = (item for item in found["items"] if item["ownerId"] == user)
                yield from (_asset(item, visibility) for item in own)
                following = found["nextCursor"]
                page = search | {"cursor": following} if following else None

    def trash_days(self) -> int | None:
        """How long the server's trash keeps an asset; None when the trash is off."""
        if not self._call("GET", "/server/features").get("trash"):
            return None
        return int(self._call("GET", "/server/config")["trashDays"])

    def trash(self, asset_ids: Sequence[str]) -> None:
        """Move assets to the trash, never further: `force` stays off."""
        for start in range(0, len(asset_ids), BATCH):
            batch = list(asset_ids[start : start + BATCH])
            self._call("DELETE", "/assets", json={"ids": batch, "force": False})

    def restore(self, asset_ids: Sequence[str]) -> None:
        """Take assets out of the trash."""
        for start in range(0, len(asset_ids), BATCH):
            batch = list(asset_ids[start : start + BATCH])
            self._call("POST", "/trash/restore/assets", json={"ids": batch})

    def link_live_video(self, still: str, video: str) -> None:
        """Make `video` the motion of the Live Photo `still`, uploaded before it."""
        self._call("PATCH", f"/assets/{still}", json={"livePhotoVideoId": video})

    def stack(self, asset_ids: Sequence[str]) -> str:
        """Stack assets with the first one on top; returns the stack's id."""
        answer = self._call("POST", "/stacks", json={"assetIds": list(asset_ids)})
        return str(answer["id"])

    def _call(self, method: str, path: str, **request: Any) -> Any:
        try:
            response = self._http.request(method, path, **request)
        except httpx.TransportError as error:
            reason = str(error) or type(error).__name__
            raise ImmichUnreachable(f"cannot reach Immich at {self.url}: {reason}") from error
        if response.status_code in UNAVAILABLE:  # a proxy in front of a server that restarts
            reason = f"HTTP {response.status_code}"
            raise ImmichUnreachable(f"cannot reach Immich at {self.url}: {reason}")
        if response.is_error:
            raise ImmichRefused(method, path, response.status_code, _explanation(response))
        return response.json() if response.content else None


def _explanation(response: httpx.Response) -> str:
    try:
        answer = response.json()
    except ValueError:
        answer = None
    message = answer.get("message") if isinstance(answer, dict) else response.text
    if isinstance(message, list):
        message = "; ".join(str(part) for part in message)
    return (str(message or "").strip() or "no explanation")[:MESSAGE_LENGTH]


def _asset(item: dict[str, Any], visibility: Visibility) -> Asset:
    exif = item.get("exifInfo") or {}
    size = exif.get("fileSizeInByte")
    return Asset(
        id=str(item["id"]),
        filename=str(item.get("originalFileName") or ""),
        size=int(size) if size is not None else None,
        taken_at=datetime.fromisoformat(item["fileCreatedAt"]),
        visibility=visibility,
        trashed=bool(item.get("isTrashed")),
    )
