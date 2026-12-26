"""Built-in ACME v2 (Let's Encrypt) + Cloudflare DNS-01 TLS issuer, renewer, & hot SSLContext."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import datetime as dt
import hashlib
import json
import os
import re
import ssl
import threading
import time
from pathlib import Path
from typing import Any

import anyio
import httpx2 as httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.x509.oid import NameOID

from .core import config as paths
from .core.utils import atomic_write

LETSENCRYPT_DIRECTORY = "https://acme-v02.api.letsencrypt.org/directory"
LETSENCRYPT_STAGING_DIRECTORY = "https://acme-staging-v02.api.letsencrypt.org/directory"


class TlsError(Exception):
    """Raised when ACME DNS-01 certificate issuance or loading fails."""


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def load_cloudflare_api_token(token_file: str | Path) -> str:
    path = Path(os.path.expanduser(str(token_file))).absolute()
    if not path.is_file():
        raise TlsError(f"Cloudflare API token file not found: {path}")
    raw = path.read_text(encoding="utf-8", errors="ignore").strip()
    if m := re.search(r"Bearer\s+([A-Za-z0-9_-]{20,})", raw):
        return m.group(1).strip()
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if "=" in s:
            s = s.split("=", 1)[1].strip().strip("\"'")
        if len(s) >= 20 and " " not in s:
            return s
    raise TlsError(f"No valid Cloudflare API token found inside {path}")


def cert_expiry_info(cert_path: Path) -> dict[str, Any] | None:
    if not cert_path.is_file():
        return None
    try:
        pem = cert_path.read_bytes()
        cert = x509.load_pem_x509_certificate(pem)
    except Exception:
        return None
    not_after = cert.not_valid_after_utc
    now = dt.datetime.now(dt.UTC)
    rem_days = (not_after - now).total_seconds() / 86400.0
    sans: list[str] = []
    with contextlib.suppress(x509.ExtensionNotFound):
        ext = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        sans = list(ext.value.get_values_for_type(x509.DNSName))
    return {
        "domains": sans,
        "not_after": not_after.isoformat(),
        "not_after_ts": not_after.timestamp(),
        "days_remaining": round(rem_days, 1),
    }


def _load_or_create_ec_key(path: Path) -> ec.EllipticCurvePrivateKey:
    if path.is_file():
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        if isinstance(key, ec.EllipticCurvePrivateKey):
            return key
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, pem.decode("ascii"), mode=0o600)
    return key


def _ec_jwk(key: ec.EllipticCurvePrivateKey) -> dict[str, str]:
    nums = key.public_key().public_numbers()
    return {
        "crv": "P-256",
        "kty": "EC",
        "x": _b64u(nums.x.to_bytes(32, "big")),
        "y": _b64u(nums.y.to_bytes(32, "big")),
    }


def _jwk_thumbprint(jwk: dict[str, str]) -> str:
    canonical = json.dumps(jwk, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _b64u(hashlib.sha256(canonical).digest())


def _sign_es256(key: ec.EllipticCurvePrivateKey, protected_b64: str, payload_b64: str) -> str:
    signing_input = f"{protected_b64}.{payload_b64}".encode("ascii")
    der = key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    return _b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


class _CloudflareDns01:
    def __init__(self, api_token: str):
        self._tok = api_token
        self._headers = {
            "Authorization": f"Bearer {self._tok}",
            "Content-Type": "application/json",
        }

    def _find_zone_id(self, client: httpx.Client, domain: str) -> str:
        labels = domain.rstrip(".").split(".")
        for i in range(len(labels) - 1):
            candidate = ".".join(labels[i:])
            r = client.get(
                "https://api.cloudflare.com/client/v4/zones",
                params={"name": candidate, "status": "active"},
                headers=self._headers,
            )
            if r.status_code == 200:
                res = (r.json() or {}).get("result") or []
                if res and res[0].get("id"):
                    return str(res[0]["id"])
        raise TlsError(f"Could not locate active Cloudflare zone for domain {domain!r}")

    def create_txt(self, domain: str, value: str) -> tuple[str, str]:
        record_name = f"_acme-challenge.{domain.rstrip('.')}"
        with httpx.Client(timeout=20.0) as client:
            zone_id = self._find_zone_id(client, domain)
            r = client.post(
                f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records",
                headers=self._headers,
                json={"type": "TXT", "name": record_name, "content": value, "ttl": 60},
            )
            body = r.json() if r.content else {}
            if r.status_code not in (200, 201) or not body.get("success"):
                raise TlsError(
                    f"Cloudflare TXT create failed ({r.status_code}): {body.get('errors')}"
                )
            rec_id = str(body["result"]["id"])
            return zone_id, rec_id

    def delete_txt(self, zone_id: str, record_id: str) -> None:
        with contextlib.suppress(Exception), httpx.Client(timeout=15.0) as client:
            client.delete(
                f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records/{record_id}",
                headers=self._headers,
            )

    @staticmethod
    def wait_propagation(domain: str, expected_txt: str, timeout: float = 45.0) -> None:
        qname = f"_acme-challenge.{domain.rstrip('.')}"
        resolvers = (
            "https://cloudflare-dns.com/dns-query",
            "https://dns.google/resolve",
        )
        deadline = time.monotonic() + timeout
        with httpx.Client(timeout=5.0) as client:
            while time.monotonic() < deadline:
                seen_all = True
                for doh in resolvers:
                    ok_one = False
                    with contextlib.suppress(Exception):
                        r = client.get(
                            doh,
                            params={"name": qname, "type": "TXT"},
                            headers={"Accept": "application/dns-json"},
                        )
                        if r.status_code == 200:
                            ans = (r.json() or {}).get("Answer") or []
                            for item in ans:
                                data = str(item.get("data") or "").strip().strip('"')
                                if expected_txt in data:
                                    ok_one = True
                                    break
                    if not ok_one:
                        seen_all = False
                        break
                if seen_all:
                    return
                time.sleep(2.0)


def issue_dns01_certificate(
    *,
    domain: str,
    cloudflare_token_file: str | Path,
    cert_path: Path | None = None,
    key_path: Path | None = None,
    account_key_path: Path | None = None,
    email: str = "",
    directory_url: str = LETSENCRYPT_DIRECTORY,
) -> dict[str, Any]:
    """Obtain or renew a TLS certificate for `domain` via ACME v2 Cloudflare DNS-01."""
    clean_domain = domain.strip().lower().rstrip(".")
    if not clean_domain or "." not in clean_domain:
        raise TlsError(f"Invalid TLS domain: {domain!r}")

    cf_tok = load_cloudflare_api_token(cloudflare_token_file)
    cf = _CloudflareDns01(cf_tok)
    out_cert = cert_path or (paths.tls_dir() / "fullchain.pem")
    out_key = key_path or (paths.tls_dir() / "privkey.pem")
    acct_file = account_key_path or (paths.tls_dir() / "acme-account.pem")
    out_cert.parent.mkdir(parents=True, exist_ok=True)
    out_key.parent.mkdir(parents=True, exist_ok=True)

    acct_key = _load_or_create_ec_key(acct_file)
    jwk = _ec_jwk(acct_key)
    thumbprint = _jwk_thumbprint(jwk)

    with httpx.Client(timeout=25.0) as client:
        dir_resp = client.get(directory_url)
        dir_resp.raise_for_status()
        directory = dir_resp.json()
        nonce: str | None = None
        kid: str | None = None

        def _get_nonce() -> str:
            nonlocal nonce
            if nonce:
                n, nonce = nonce, None
                return n
            nr = client.head(directory["newNonce"])
            return str(nr.headers["Replay-Nonce"])

        def _signed_post(
            url: str, payload: dict[str, Any] | None, *, use_jwk: bool = False
        ) -> httpx.Response:
            nonlocal nonce
            for attempt in range(3):
                protected: dict[str, Any] = {
                    "alg": "ES256",
                    "nonce": _get_nonce(),
                    "url": url,
                }
                if use_jwk:
                    protected["jwk"] = jwk
                else:
                    assert kid is not None
                    protected["kid"] = kid
                prot_b64 = _b64u(json.dumps(protected).encode("utf-8"))
                pay_b64 = (
                    ""
                    if payload is None
                    else _b64u(json.dumps(payload).encode("utf-8"))
                )
                sig_b64 = _sign_es256(acct_key, prot_b64, pay_b64)
                resp = client.post(
                    url,
                    headers={"Content-Type": "application/jose+json"},
                    content=json.dumps(
                        {"protected": prot_b64, "payload": pay_b64, "signature": sig_b64}
                    ).encode("utf-8"),
                )
                if "Replay-Nonce" in resp.headers:
                    nonce = str(resp.headers["Replay-Nonce"])
                if resp.status_code == 400 and attempt < 2:
                    with contextlib.suppress(ValueError):
                        if "badNonce" in str((resp.json() or {}).get("type")):
                            continue
                return resp
            raise TlsError("ACME request failed after badNonce retries")

        # 1. Register or lookup ACME account
        acct_payload: dict[str, Any] = {"termsOfServiceAgreed": True}
        if email.strip():
            acct_payload["contact"] = [f"mailto:{email.strip()}"]
        acct_resp = _signed_post(directory["newAccount"], acct_payload, use_jwk=True)
        if acct_resp.status_code not in (200, 201):
            raise TlsError(f"ACME newAccount failed ({acct_resp.status_code}): {acct_resp.text}")
        kid = str(acct_resp.headers["Location"])

        # 2. Create certificate order
        ord_resp = _signed_post(
            directory["newOrder"],
            {"identifiers": [{"type": "dns", "value": clean_domain}]},
        )
        if ord_resp.status_code not in (200, 201):
            raise TlsError(f"ACME newOrder failed ({ord_resp.status_code}): {ord_resp.text}")
        order_url = str(ord_resp.headers.get("Location") or "")
        order = ord_resp.json()

        # 3. Complete DNS-01 authorization(s)
        for authz_url in order.get("authorizations") or []:
            az_resp = _signed_post(authz_url, None)
            az = az_resp.json()
            if az.get("status") == "valid":
                continue
            chal = next(
                (c for c in (az.get("challenges") or []) if c.get("type") == "dns-01"),
                None,
            )
            if chal is None:
                raise TlsError(f"ACME server offered no dns-01 challenge for {clean_domain}")
            chal_tok = str(chal["token"])
            key_auth = f"{chal_tok}.{thumbprint}".encode("ascii")
            txt_val = _b64u(hashlib.sha256(key_auth).digest())

            zone_id, rec_id = cf.create_txt(clean_domain, txt_val)
            try:
                cf.wait_propagation(clean_domain, txt_val, timeout=45.0)
                trig = _signed_post(str(chal["url"]), {})
                if trig.status_code not in (200, 202):
                    raise TlsError(
                        f"ACME challenge trigger failed ({trig.status_code}): {trig.text}"
                    )
                deadline = time.monotonic() + 60.0
                while time.monotonic() < deadline:
                    time.sleep(2.0)
                    poll = _signed_post(authz_url, None).json()
                    st = poll.get("status")
                    if st == "valid":
                        break
                    if st == "invalid":
                        raise TlsError(f"ACME DNS-01 validation failed: {poll}")
                else:
                    raise TlsError("ACME DNS-01 validation timed out")
            finally:
                cf.delete_txt(zone_id, rec_id)

        # 4. Generate cert private key + CSR and finalize order
        cert_key = ec.generate_private_key(ec.SECP256R1())
        csr = (
            x509.CertificateSigningRequestBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, clean_domain)]))
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(clean_domain)]),
                critical=False,
            )
            .sign(cert_key, hashes.SHA256())
        )
        fin_resp = _signed_post(
            str(order["finalize"]),
            {"csr": _b64u(csr.public_bytes(serialization.Encoding.DER))},
        )
        if fin_resp.status_code not in (200, 202):
            raise TlsError(f"ACME finalize failed ({fin_resp.status_code}): {fin_resp.text}")
        fin_order = fin_resp.json()

        if fin_order.get("status") != "valid" or not fin_order.get("certificate"):
            if not order_url:
                raise TlsError("ACME order pending without Location header")
            deadline = time.monotonic() + 45.0
            while time.monotonic() < deadline:
                time.sleep(2.0)
                fin_order = _signed_post(order_url, None).json()
                if fin_order.get("status") == "valid" and fin_order.get("certificate"):
                    break
                if fin_order.get("status") == "invalid":
                    raise TlsError(f"ACME order invalid: {fin_order}")

        cert_url = str(fin_order.get("certificate") or "")
        if not cert_url:
            raise TlsError("ACME finalized order did not return certificate URL")

        cert_dl = _signed_post(cert_url, None)
        if cert_dl.status_code != 200:
            raise TlsError(f"ACME certificate download failed ({cert_dl.status_code})")

        key_pem = cert_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")
        cert_pem = cert_dl.text.strip() + "\n"
        atomic_write(out_key, key_pem, mode=0o600)
        atomic_write(out_cert, cert_pem, mode=0o600)

    info = cert_expiry_info(out_cert) or {}
    return {"ok": True, "cert_path": str(out_cert), "key_path": str(out_key), **info}


def ensure_certificate(
    *,
    domain: str,
    cloudflare_token_file: str | Path,
    cert_path: Path,
    key_path: Path,
    email: str = "",
    min_days: float = 30.0,
) -> dict[str, Any]:
    """Reuse existing certificate if valid for >= `min_days`; otherwise issue/renew via DNS-01."""
    clean_domain = domain.strip().lower().rstrip(".")
    if cert_path.is_file() and key_path.is_file():
        info = cert_expiry_info(cert_path)
        if (
            info is not None
            and clean_domain in info.get("domains", [])
            and float(info.get("days_remaining") or 0.0) >= min_days
        ):
            return {
                "ok": True,
                "renewed": False,
                "cert_path": str(cert_path),
                "key_path": str(key_path),
                **info,
            }
    issued = issue_dns01_certificate(
        domain=clean_domain,
        cloudflare_token_file=cloudflare_token_file,
        cert_path=cert_path,
        key_path=key_path,
        email=email,
    )
    return {**issued, "renewed": True}


class HotReloadSSLManager:
    """Thread-safe TLS server SSLContext that automatically reloads renewed cert/key files."""

    def __init__(self, cert_path: Path, key_path: Path):
        self.cert_path = cert_path
        self.key_path = key_path
        self._lock = threading.Lock()
        self._stamp = (0, 0)
        self._active_ctx = self._build_inner_ctx()
        self._outer_ctx = self._build_inner_ctx()
        self._outer_ctx.sni_callback = self._on_sni

    def _current_stamp(self) -> tuple[int, int]:
        return (self.cert_path.stat().st_mtime_ns, self.key_path.stat().st_mtime_ns)

    def _build_inner_ctx(self) -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(certfile=str(self.cert_path), keyfile=str(self.key_path))
        self._stamp = self._current_stamp()
        return ctx

    def _on_sni(
        self, ssl_sock: ssl.SSLSocket, _server_name: str | None, _initial_ctx: ssl.SSLContext
    ) -> None:
        with contextlib.suppress(OSError, ssl.SSLError):
            cur = self._current_stamp()
            if cur != self._stamp:
                with self._lock:
                    if cur != self._stamp:
                        self._active_ctx = self._build_inner_ctx()
            ssl_sock.context = self._active_ctx

    @property
    def ssl_context(self) -> ssl.SSLContext:
        return self._outer_ctx


async def auto_renew_loop(
    *,
    domain: str,
    cloudflare_token_file: str,
    cert_path: Path,
    key_path: Path,
    email: str = "",
    stop_event: asyncio.Event,
    check_interval_seconds: float = 12 * 3600.0,
) -> None:
    """Periodic background renewal loop keeping the Tailnet Console TLS cert fresh."""
    while not stop_event.is_set():
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=check_interval_seconds)
        if stop_event.is_set():
            break
        with contextlib.suppress(Exception):
            await anyio.to_thread.run_sync(
                lambda: ensure_certificate(
                    domain=domain,
                    cloudflare_token_file=cloudflare_token_file,
                    cert_path=cert_path,
                    key_path=key_path,
                    email=email,
                    min_days=30.0,
                )
            )
