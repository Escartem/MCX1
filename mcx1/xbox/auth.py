# Annoying microslop stuff, may break (i hope not)
from __future__ import annotations

import base64
import json
import os
import struct
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from .. import app_data_dir

MSA_CONNECT_URL = "https://login.live.com/oauth20_connect.srf"
MSA_TOKEN_URL = "https://login.live.com/oauth20_token.srf"
CLIENT_ID = "0000000048183522"
XBOX_LIVE_SCOPE = "service::user.auth.xboxlive.com::MBI_SSL"

DEVICE_AUTH_URL = "https://device.auth.xboxlive.com/device/authenticate"
USER_AUTH_URL = "https://user.auth.xboxlive.com/user/authenticate"
XSTS_AUTH_URL = "https://xsts.auth.xboxlive.com/xsts/authorize"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
)

KNOWN_XERR = {
    2148916233: "This Microsoft account does not have an Xbox profile.",
    2148916235: "Xbox Live is unavailable in this account's region.",
    2148916236: "The account needs adult verification on xbox.com.",
    2148916237: "The account needs adult verification on xbox.com.",
    2148916238: "Child account: needs Family Safety approval.",
}


class AuthError(RuntimeError):
    # Skill issue
    pass


def default_session_path() -> Path:
    return app_data_dir() / "session.json"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(raw: str | None) -> datetime:
    if not raw:
        return _utc_now()
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def safe_json(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


# --- tokens ---


@dataclass(frozen=True)
class MsaToken:
    access_token: str
    refresh_token: str | None
    expires_at: datetime

    def is_expired(self, leeway: int = 120) -> bool:
        return _utc_now() >= self.expires_at - timedelta(seconds=leeway)

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "MsaToken":
        return cls(d["access_token"], d.get("refresh_token"), _parse_dt(d.get("expires_at")))

    @classmethod
    def from_response(cls, payload: dict[str, Any]) -> "MsaToken":
        return cls(
            payload["access_token"],
            payload.get("refresh_token"),
            _utc_now() + timedelta(seconds=int(payload.get("expires_in", 3600))),
        )


@dataclass(frozen=True)
class XboxToken:
    token: str
    not_after: datetime
    display_claims: dict[str, Any]

    def is_expired(self, leeway: int = 120) -> bool:
        return _utc_now() >= self.not_after - timedelta(seconds=leeway)

    @property
    def _xui(self) -> dict[str, Any]:
        xui = self.display_claims.get("xui")
        return xui[0] if isinstance(xui, list) and xui and isinstance(xui[0], dict) else {}

    @property
    def user_hash(self) -> str | None:
        return self._xui.get("uhs")

    @property
    def xuid(self) -> str | None:
        return self._xui.get("xid")

    @property
    def gamertag(self) -> str | None:
        return self._xui.get("gtg") or self._xui.get("mgt")

    def authorization_header(self) -> str:
        return f"XBL3.0 x={self.user_hash};{self.token}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "not_after": self.not_after.isoformat(),
            "display_claims": self.display_claims,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "XboxToken":
        return cls(d["token"], _parse_dt(d.get("not_after")), dict(d.get("display_claims") or {}))

    @classmethod
    def from_response(cls, payload: dict[str, Any]) -> "XboxToken":
        return cls(
            payload["Token"],
            _parse_dt(payload.get("NotAfter")),
            dict(payload.get("DisplayClaims") or {}),
        )


# --- PoP signing ---


class RequestSigner:
    # ECDSA P-256

    def __init__(self, key: ec.EllipticCurvePrivateKey | None = None) -> None:
        self._key = key or ec.generate_private_key(ec.SECP256R1())

    @classmethod
    def from_pem(cls, pem: str) -> "RequestSigner":
        key = serialization.load_pem_private_key(pem.encode(), password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise AuthError("Cached device key is not an EC key.")
        return cls(key)

    def to_pem(self) -> str:
        return self._key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()

    @property
    def proof_key(self) -> dict[str, str]:
        nums = self._key.public_key().public_numbers()

        def b64(n: int) -> str:
            return base64.urlsafe_b64encode(n.to_bytes(32, "big")).rstrip(b"=").decode()

        return {"crv": "P-256", "alg": "ES256", "use": "sig", "kty": "EC", "x": b64(nums.x), "y": b64(nums.y)}

    def sign(self, method: str, url: str, body: bytes, authorization: str = "") -> str:
        filetime = (int(time.time()) + 11644473600) * 10_000_000
        parts = urlsplit(url)
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        payload = b"".join(
            [
                struct.pack(">I", 1), b"\x00",
                struct.pack(">Q", filetime), b"\x00",
                method.upper().encode(), b"\x00",
                path.encode(), b"\x00",
                authorization.encode(), b"\x00",
                body, b"\x00",
            ]
        )
        r, s = decode_dss_signature(self._key.sign(payload, ec.ECDSA(hashes.SHA256())))
        raw = struct.pack(">IQ", 1, filetime) + r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return base64.b64encode(raw).decode()


# --- MSA OAuth ---


@dataclass(frozen=True)
class DeviceCode:
    user_code: str
    device_code: str
    verification_uri: str
    expires_in: int
    interval: int


def request_device_code(client: httpx.Client) -> DeviceCode:
    resp = client.post(
        MSA_CONNECT_URL,
        data={"client_id": CLIENT_ID, "scope": XBOX_LIVE_SCOPE, "response_type": "device_code"},
        headers={"User-Agent": USER_AGENT},
    )
    payload = safe_json(resp)
    if resp.status_code != 200:
        raise AuthError(f"Could not start Microsoft sign-in: {payload.get('error_description') or resp.status_code}")
    return DeviceCode(
        user_code=payload["user_code"],
        device_code=payload["device_code"],
        verification_uri=payload.get("verification_uri") or "https://www.microsoft.com/link",
        expires_in=int(payload.get("expires_in", 900)),
        interval=max(1, int(payload.get("interval", 5))),
    )


def poll_device_code(
    client: httpx.Client,
    code: DeviceCode,
    *,
    is_cancelled: Callable[[], bool] = lambda: False,
) -> MsaToken:
    interval = code.interval
    deadline = time.monotonic() + code.expires_in
    while time.monotonic() < deadline:
        wake = time.monotonic() + interval
        while time.monotonic() < wake:
            if is_cancelled():
                raise AuthError("Sign-in cancelled.")
            time.sleep(0.25)
        resp = client.post(
            MSA_TOKEN_URL,
            data={
                "client_id": CLIENT_ID,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "device_code": code.device_code,
            },
            headers={"User-Agent": USER_AGENT},
        )
        payload = safe_json(resp)
        if resp.status_code == 200:
            return MsaToken.from_response(payload)
        err = payload.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        raise AuthError(f"Microsoft sign-in failed: {payload.get('error_description') or err or resp.status_code}")
    raise AuthError("The sign-in code expired. Click Log in to try again.")


def refresh_msa_token(client: httpx.Client, refresh_token: str) -> MsaToken:
    resp = client.post(
        MSA_TOKEN_URL,
        data={
            "client_id": CLIENT_ID,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "scope": XBOX_LIVE_SCOPE,
        },
        headers={"User-Agent": USER_AGENT},
    )
    payload = safe_json(resp)
    if resp.status_code != 200:
        raise AuthError(f"Token refresh failed: {payload.get('error') or resp.status_code}")
    token = MsaToken.from_response(payload)
    if not token.refresh_token:
        token = MsaToken(token.access_token, refresh_token, token.expires_at)
    return token


# --- Xbox tokens ---


def _xbox_post(client: httpx.Client, url: str, body: dict[str, Any], signer: RequestSigner) -> XboxToken:
    raw = json.dumps(body, separators=(",", ":")).encode()
    resp = client.post(
        url,
        content=raw,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "x-xbl-contract-version": "1",
            "Signature": signer.sign("POST", url, raw),
        },
    )
    payload = safe_json(resp)
    if resp.status_code != 200:
        xerr_raw = payload.get("XErr") or resp.headers.get("X-Err")
        try:
            xerr = int(xerr_raw) if xerr_raw is not None else None
        except ValueError:
            xerr = None
        hint = KNOWN_XERR.get(xerr) if xerr else None
        raise AuthError(f"Xbox sign-in step failed (HTTP {resp.status_code}{f', XErr {xerr}' if xerr else ''})"
                        + (f": {hint}" if hint else ""))
    return XboxToken.from_response(payload)


def _xbox_tokens(client: httpx.Client, signer: RequestSigner, msa: MsaToken) -> tuple[XboxToken, XboxToken, XboxToken]:
    device = _xbox_post(client, DEVICE_AUTH_URL, {
        "RelyingParty": "http://auth.xboxlive.com",
        "TokenType": "JWT",
        "Properties": {
            "AuthMethod": "ProofOfPossession",
            "Id": f"{{{uuid.uuid4()}}}",
            "DeviceType": "Win32",
            "SerialNumber": f"{{{uuid.uuid4()}}}",
            "Version": "0.0.0",
            "ProofKey": signer.proof_key,
        },
    }, signer)
    user = _xbox_post(client, USER_AUTH_URL, {
        "RelyingParty": "http://auth.xboxlive.com",
        "TokenType": "JWT",
        "Properties": {
            "AuthMethod": "RPS",
            "SiteName": "user.auth.xboxlive.com",
            "RpsTicket": f"t={msa.access_token}",
        },
    }, signer)
    xsts = _xbox_post(client, XSTS_AUTH_URL, {
        "RelyingParty": "http://xboxlive.com",
        "TokenType": "JWT",
        "Properties": {"SandboxId": "RETAIL", "UserTokens": [user.token], "DeviceToken": device.token},
    }, signer)
    return device, user, xsts


# --- session ---


@dataclass(frozen=True)
class Session:
    device_key_pem: str
    msa: MsaToken
    xsts: XboxToken

    @property
    def xuid(self) -> str:
        return self.xsts.xuid or ""

    @property
    def gamertag(self) -> str:
        return self.xsts.gamertag or "<unknown>"

    def to_dict(self) -> dict[str, Any]:
        return {"version": 1, "device_key_pem": self.device_key_pem, "msa": self.msa.to_dict(), "xsts": self.xsts.to_dict()}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Session":
        return cls(d["device_key_pem"], MsaToken.from_dict(d["msa"]), XboxToken.from_dict(d["xsts"]))


def load_session(path: Path | None = None) -> Session | None:
    path = path or default_session_path()
    try:
        return Session.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_session(session: Session, path: Path | None = None) -> None:
    path = path or default_session_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(session.to_dict(), indent=2), encoding="utf-8")
    os.replace(tmp, path)


def delete_session(path: Path | None = None) -> None:
    path = path or default_session_path()
    path.unlink(missing_ok=True)


def sign_in(
    client: httpx.Client,
    *,
    on_device_code: Callable[[DeviceCode], None],
    is_cancelled: Callable[[], bool] = lambda: False,
    allow_interactive: bool = True,
    path: Path | None = None,
    on_step: Callable[[str], None] = lambda _msg: None,
) -> Session:
    on_step("Checking saved sign-in...")
    cached = load_session(path)
    if cached and not cached.xsts.is_expired() and cached.xsts.user_hash and cached.xuid:
        return cached

    signer = RequestSigner.from_pem(cached.device_key_pem) if cached else RequestSigner()

    msa: MsaToken | None = None
    if cached:
        if not cached.msa.is_expired():
            msa = cached.msa
        elif cached.msa.refresh_token:
            on_step("Refreshing Microsoft sign-in...")
            try:
                msa = refresh_msa_token(client, cached.msa.refresh_token)
            except AuthError:
                msa = None

    if msa is None:
        if not allow_interactive:
            raise AuthError("Not signed in.")
        on_step("Requesting a sign-in code from Microsoft...")
        code = request_device_code(client)
        on_device_code(code)
        on_step("Waiting for you to sign in in your browser...")
        msa = poll_device_code(client, code, is_cancelled=is_cancelled)

    on_step("Getting Xbox Live tokens...")
    _device, _user, xsts = _xbox_tokens(client, signer, msa)
    if not xsts.user_hash or not xsts.xuid:
        raise AuthError("Xbox token did not include an XUID. Log out and sign in again.")

    session = Session(signer.to_pem(), msa, xsts)
    save_session(session, path)
    return session
