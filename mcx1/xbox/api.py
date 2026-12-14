from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, TypeVar
from urllib.parse import quote

import httpx

from .auth import Session, safe_json

# Minecraft: Xbox One Edition (Legacy Console Edition)
MINECRAFT_XBOX_ONE_TITLE_ID = "345903534"
MINECRAFT_XBOX_ONE_NAME = "Minecraft: Xbox One Edition"
# Fallback if title not found
FALLBACK_SCID = "05c20100-6e60-45d5-878a-4903149e11ae"
FALLBACK_PFN = "Microsoft.ArthurProduct_8wekyb3d8bbwe"

TITLEHUB_URL = (
    "https://titlehub.xboxlive.com/users/xuid({xuid})/titles/titlehistory/decoration/scid,detail"
)
TITLESTORAGE_URL = "https://titlestorage.xboxlive.com/connectedstorage/users/xuid({xuid})/scids/{scid}"

RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 4
MAX_RETRY_WAIT = 30.0
STREAM_BLOCK = 256 * 1024


T = TypeVar("T")


class XboxApiError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class GameTitle:
    title_id: str
    name: str
    scid: str
    pfn: str | None
    found_in_history: bool


@dataclass(frozen=True)
class World:
    file_name: str
    display_name: str
    size: int
    client_file_time: str | None
    etag: str | None


@dataclass(frozen=True)
class WorldList:
    title: GameTitle
    worlds: list[World]
    refreshed_at: str  # ISO-8601 UTC
    gamertag: str


def find_minecraft_title(client: httpx.Client, session: Session) -> GameTitle:
    resp = client.get(
        TITLEHUB_URL.format(xuid=session.xuid),
        headers={
            "Authorization": session.xsts.authorization_header(),
            "x-xbl-contract-version": "2",
            "Accept": "application/json",
            "Accept-Language": "en-US",
        },
    )
    if resp.status_code != 200:
        raise XboxApiError(f"Title Hub lookup failed (HTTP {resp.status_code}).", status_code=resp.status_code)

    titles = resp.json().get("titles") or []
    for item in titles:
        if not isinstance(item, dict):
            continue
        if str(item.get("titleId")) == MINECRAFT_XBOX_ONE_TITLE_ID and item.get("serviceConfigId"):
            return GameTitle(
                title_id=MINECRAFT_XBOX_ONE_TITLE_ID,
                name=str(item.get("name") or MINECRAFT_XBOX_ONE_NAME),
                scid=str(item["serviceConfigId"]),
                pfn=str(item["pfn"]) if item.get("pfn") else FALLBACK_PFN,
                found_in_history=True,
            )

    return GameTitle(
        title_id=MINECRAFT_XBOX_ONE_TITLE_ID,
        name=MINECRAFT_XBOX_ONE_NAME,
        scid=FALLBACK_SCID,
        pfn=FALLBACK_PFN,
        found_in_history=False,
    )


def _storage_url(session: Session, title: GameTitle, name: str = "") -> str:
    url = TITLESTORAGE_URL.format(xuid=session.xuid, scid=title.scid)
    return url + "/" + quote(name, safe=",._-") if name else url


def _storage_headers(session: Session, title: GameTitle, accept: str) -> dict[str, str]:
    headers = {
        "Authorization": session.xsts.authorization_header(),
        "x-xbl-contract-version": "107",
        "Accept": accept,
        "Accept-Language": "en-US",
    }
    if title.pfn:
        headers["x-xbl-pfn"] = title.pfn
    return headers


def _error_detail(payload: dict[str, Any]) -> str:
    detail = payload.get("description") or payload.get("message") or ""
    return f": {detail}" if detail else ""


def list_worlds(
    client: httpx.Client,
    session: Session,
    title: GameTitle,
    on_step: Callable[[str], None] = lambda _msg: None,
) -> list[World]:
    base_url = _storage_url(session, title)
    headers = _storage_headers(session, title, "application/json")

    worlds: list[World] = []
    token: str | None = None
    for page in range(1, 101):
        on_step("Fetching world list..." if page == 1 else f"Fetching world list (page {page}, {len(worlds)} so far)...")
        url = base_url + (f"?continuationToken={quote(token, safe='')}" if token else "")
        resp = client.get(url, headers=headers)
        payload = safe_json(resp)

        if resp.status_code == 404 and payload.get("code") == 2005:
            return []  # no cloud saves
        if resp.status_code != 200:
            hint = {
                401: " Your sign-in expired: log out and sign in again.",
                403: " Access denied for this account.",
                429: " Too many requests: wait a bit before refreshing.",
            }.get(resp.status_code, "")
            raise XboxApiError(
                f"Listing worlds failed (HTTP {resp.status_code}){_error_detail(payload)}.{hint}",
                status_code=resp.status_code,
            )

        for blob in payload.get("blobs") or []:
            if not isinstance(blob, dict):
                continue
            size = blob.get("size")
            worlds.append(
                World(
                    file_name=str(blob.get("fileName") or ""),
                    display_name=str(blob.get("displayName") or blob.get("fileName") or "?"),
                    size=int(size) if isinstance(size, (int, float)) else 0,
                    client_file_time=blob.get("clientFileTime"),
                    etag=blob.get("etag"),
                )
            )

        paging = payload.get("pagingInfo") or {}
        next_token = paging.get("continuationToken") if isinstance(paging, dict) else None
        if not next_token or next_token == token:
            break
        token = next_token
    return worlds


# --- blob manifest + atoms ---


@dataclass(frozen=True)
class BlobManifest:
    file_name: str
    atoms: dict[str, str]
    raw: dict[str, Any]


class Cancelled(Exception):
    # Imagine cancelling
    pass


def _storage_get(
    client: httpx.Client,
    url: str,
    headers: dict[str, str],
    what: str,
    on_success: Callable[[httpx.Response], T],
    is_cancelled: Callable[[], bool] = lambda: False,
) -> T:
    delay = 2.0
    for attempt in range(1, MAX_ATTEMPTS + 1):
        with client.stream("GET", url, headers=headers) as resp:
            if resp.status_code == 200:
                return on_success(resp)
            status = resp.status_code
            retry_after = resp.headers.get("retry-after")
            resp.read()
            payload = safe_json(resp)
        if status in RETRYABLE_STATUS and attempt < MAX_ATTEMPTS and not is_cancelled():
            try:
                wait = float(retry_after or delay)
            except ValueError:
                wait = delay
            time.sleep(min(wait, MAX_RETRY_WAIT))
            delay *= 2
            continue
        raise XboxApiError(f"{what} failed (HTTP {status}){_error_detail(payload)}.", status_code=status)
    raise AssertionError("unreachable")


def _read_json(resp: httpx.Response) -> dict[str, Any]:
    resp.read()
    return safe_json(resp)


def get_blob_manifest(
    client: httpx.Client,
    session: Session,
    title: GameTitle,
    file_name: str,
    is_cancelled: Callable[[], bool] = lambda: False,
) -> BlobManifest:
    payload = _storage_get(client, _storage_url(session, title, file_name),
                           _storage_headers(session, title, "application/json"),
                           f"Fetching the manifest of {file_name!r}", _read_json, is_cancelled)
    raw_atoms = payload.get("atoms")
    atoms = {str(k): str(v) for k, v in raw_atoms.items()} if isinstance(raw_atoms, dict) else {}
    return BlobManifest(file_name=file_name, atoms=atoms, raw=payload)


def download_atom(
    client: httpx.Client,
    session: Session,
    title: GameTitle,
    atom_id: str,
    is_cancelled: Callable[[], bool] = lambda: False,
) -> bytes:
    return _storage_get(client, _storage_url(session, title, atom_id), _storage_headers(session, title, "*/*"),
                        f"Downloading atom {atom_id!r}", lambda resp: resp.read(), is_cancelled)


def download_atom_to_stream(
    client: httpx.Client,
    session: Session,
    title: GameTitle,
    atom_id: str,
    out: Any,
    on_bytes: Callable[[int], None] = lambda _n: None,
    is_cancelled: Callable[[], bool] = lambda: False,
) -> int:

    def copy(resp: httpx.Response) -> int:
        written = 0
        for chunk in resp.iter_bytes(STREAM_BLOCK):
            if is_cancelled():
                raise Cancelled()
            out.write(chunk)
            written += len(chunk)
            on_bytes(len(chunk))
        return written

    return _storage_get(client, _storage_url(session, title, atom_id), _storage_headers(session, title, "*/*"),
                        f"Downloading atom {atom_id!r}", copy, is_cancelled)


def fetch_world_list(
    client: httpx.Client,
    session: Session,
    on_step: Callable[[str], None] = lambda _msg: None,
) -> WorldList:
    on_step("Searching your Xbox history for Minecraft: Xbox One Edition...")
    title = find_minecraft_title(client, session)
    worlds = list_worlds(client, session, title, on_step)
    return WorldList(
        title=title,
        worlds=worlds,
        refreshed_at=datetime.now(timezone.utc).isoformat(),
        gamertag=session.gamertag,
    )
