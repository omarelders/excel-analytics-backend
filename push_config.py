import base64
import ipaddress
import json
import logging
import os
import socket
import tempfile
from urllib.parse import urlsplit

import requests
from dotenv import load_dotenv
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

load_dotenv()

logger = logging.getLogger(__name__)

VAPID_FILE = "vapid_keys.json"
WEBPUSH_TIMEOUT_SECONDS = 10


class _NoRedirectSession(requests.Session):
    """Requests session that refuses HTTP redirects to prevent redirect-based SSRF."""

    def send(self, request, **kwargs):
        kwargs["allow_redirects"] = False
        return super().send(request, **kwargs)


def _is_disallowed_ip(addr) -> bool:
    """True if an IP address is non-public (loopback, private, link-local, reserved, etc.)."""
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or not addr.is_global
    )


def _try_parse_ip(host: str):
    """Parse strict or legacy IPv4/IPv6 literals; return None for normal DNS hostnames."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        try:
            return ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return None


def validate_push_endpoint(url: str, resolve_dns: bool = False) -> str:
    """Validate a Web Push subscription endpoint against SSRF and malformed URLs.

    Requires https, a valid non-local hostname, no userinfo, and no fragment.
    Rejects private/loopback/link-local/reserved/multicast/unspecified IP literals,
    and when resolve_dns=True also verifies all resolved DNS records are public IPs.
    """
    if not isinstance(url, str):
        raise ValueError("Push endpoint must be a string")

    cleaned = url.strip()
    if not cleaned or cleaned != url or any(ch.isspace() for ch in cleaned):
        raise ValueError("Push endpoint must not contain whitespace")

    if "#" in cleaned:
        raise ValueError("Push endpoint must not contain a URL fragment")

    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError("Push endpoint must use the https scheme")

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("Push endpoint must not contain userinfo")

    if parsed.fragment:
        raise ValueError("Push endpoint must not contain a URL fragment")

    raw_host = parsed.hostname
    if not raw_host:
        raise ValueError("Push endpoint must include a valid hostname")

    host = raw_host.lower().rstrip(".")
    if not host:
        raise ValueError("Push endpoint must include a valid hostname")

    if (
        host == "localhost"
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".internal")
    ):
        raise ValueError("Push endpoint hostname is not allowed")

    ip_literal = _try_parse_ip(host)
    if ip_literal is not None:
        if _is_disallowed_ip(ip_literal):
            raise ValueError("Push endpoint IP address is not allowed")
    elif "." not in host:
        raise ValueError("Push endpoint hostname must be a fully qualified domain name")

    if resolve_dns:
        port = parsed.port or 443
        try:
            addrinfo = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError(f"Push endpoint hostname could not be resolved: {exc}") from exc

        if not addrinfo:
            raise ValueError("Push endpoint hostname resolved to no addresses")

        for _family, _type, _proto, _canon, sockaddr in addrinfo:
            resolved_ip = ipaddress.ip_address(sockaddr[0])
            if _is_disallowed_ip(resolved_ip):
                raise ValueError("Push endpoint resolves to a disallowed IP address")

    return cleaned


def _load_vapid_private_key(key_str):
    """Load a VAPID private key from PEM, file path, raw base64url string, or Vapid object."""
    if isinstance(key_str, Vapid):
        return key_str

    raw = (key_str or "").strip()
    if not raw:
        raise ValueError("Empty VAPID private key")

    normalized_pem = raw.replace("\\n", "\n")
    if "-----BEGIN" in normalized_pem:
        return Vapid.from_pem(normalized_pem.encode("utf-8"))

    if os.path.isfile(raw):
        return Vapid.from_file(private_key_file=raw)

    return Vapid.from_string(private_key=raw)


def get_vapid_public_key_base64url(public_key_str: str) -> str:
    """
    Convert a PEM PUBLIC KEY or base64/base64url public key string into the
    65-byte uncompressed P-256 point (0x04 || X || Y) encoded as URL-safe
    Base64 without padding, as required by PushManager.subscribe().
    """
    from cryptography.hazmat.primitives import serialization

    raw = (public_key_str or "").strip().replace("\\n", "\n")
    if not raw:
        raise ValueError("Empty VAPID public key")

    if "-----BEGIN" in raw:
        pub = serialization.load_pem_public_key(raw.encode("utf-8"))
        uncompressed = pub.public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        return base64.urlsafe_b64encode(uncompressed).decode("ascii").rstrip("=")

    cleaned = "".join(raw.split()).replace("+", "-").replace("/", "_")
    padded = cleaned + "=" * (-len(cleaned) % 4)
    decoded = base64.urlsafe_b64decode(padded)
    if len(decoded) == 65 and decoded[0] == 0x04:
        return base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=")

    pub = serialization.load_der_public_key(decoded)
    uncompressed = pub.public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    return base64.urlsafe_b64encode(uncompressed).decode("ascii").rstrip("=")


def _write_json_atomic(path: str, payload: dict) -> None:
    target_dir = os.path.dirname(os.path.abspath(path)) or "."
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_dir,
            prefix=".vapid_",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = tmp_file.name
            json.dump(payload, tmp_file, indent=2)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def get_vapid_keys():
    """
    Get VAPID keys from environment variables or local file.
    If not found, generate new ones and save atomically to file.
    """
    private_key = os.getenv("VAPID_PRIVATE_KEY")
    public_key = os.getenv("VAPID_PUBLIC_KEY")
    email = os.getenv("VAPID_EMAIL", "mailto:admin@goldroad.app")

    if private_key and public_key:
        return {"privateKey": private_key, "publicKey": public_key, "email": email}

    if os.path.exists(VAPID_FILE):
        try:
            with open(VAPID_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as exc:
            logger.warning("Failed to read %s: %s", VAPID_FILE, exc)

    if os.getenv("ENV") == "production":
        logger.warning(
            "VAPID_PRIVATE_KEY / VAPID_PUBLIC_KEY not configured in production; "
            "generating ephemeral %s on local disk (existing browser subscriptions "
            "will break across dyno restarts or workers).",
            VAPID_FILE,
        )
    else:
        logger.info("Generating new VAPID keys in %s", VAPID_FILE)

    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        curve = ec.SECP256R1()
        private_key_obj = ec.generate_private_key(curve)
        public_key_obj = private_key_obj.public_key()

        private_pem = private_key_obj.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )

        keys = {
            "privateKey": private_pem.decode("utf-8"),
            "publicKey": public_key_obj.public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            ).decode("utf-8"),
            "email": email,
        }

        _write_json_atomic(VAPID_FILE, keys)
        return keys

    except ImportError:
        logger.error("Cryptography module not found; cannot generate VAPID keys.")
        return None


def send_push_notification(subscription_info, message_body):
    """
    Send a push notification to a single subscription.
    subscription_info: dict with endpoint, keys: { p256dh, auth }
    """
    keys = get_vapid_keys()
    if not keys:
        logger.error("VAPID keys not configured.")
        return False

    endpoint = (subscription_info or {}).get("endpoint", "")
    try:
        validate_push_endpoint(endpoint, resolve_dns=True)
    except ValueError as exc:
        logger.warning("Refusing push delivery to disallowed endpoint %r: %s", endpoint, exc)
        return False

    try:
        vapid_key = _load_vapid_private_key(keys["privateKey"])
        with _NoRedirectSession() as session:
            webpush(
                subscription_info=subscription_info,
                data=message_body,
                vapid_private_key=vapid_key,
                vapid_claims={"sub": keys["email"]},
                timeout=WEBPUSH_TIMEOUT_SECONDS,
                requests_session=session,
            )
        return True
    except WebPushException as ex:
        logger.error("Web Push failed: %s", ex)
        if ex.response is not None and ex.response.status_code == 410:
            return "GONE"  # Subscription expired
        return False
    except Exception as exc:
        logger.error("Error sending push notification: %s", exc)
        return False
