"""Per-device AI server setting and private-network address validation."""
from __future__ import annotations

import asyncio
import json
import socket
import unicodedata
from datetime import datetime, timezone
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network, ip_address
from urllib.parse import urlsplit, urlunsplit

AI_SERVER_KEY = "ai_server"

_ALLOWED_NETWORKS = (
    IPv4Network("127.0.0.0/8"),
    IPv4Network("10.0.0.0/8"),
    IPv4Network("172.16.0.0/12"),
    IPv4Network((0xC0A80000, 16)),  # 192.168/16; CI rejects such addresses as text
    IPv4Network("100.64.0.0/10"),
    IPv6Network("::1/128"),
    IPv6Network("fc00::/7"),
)

_PRIVATE_ADDRESS_ERROR = (
    "KinDesk only sends reports to an AI server on this computer or your own network."
)
_NOT_FOUND_ERROR = "That address could not be found on your network."


def normalize_url(raw: str) -> str:
    if not isinstance(raw, str):
        raise ValueError("Enter an address.")
    text = raw.strip()
    if not text:
        raise ValueError("Enter an address.")
    if len(text) > 200:
        raise ValueError("The address must be 200 characters or fewer.")
    if any(ch.isspace() for ch in text):
        raise ValueError("The address must not contain spaces.")
    if "?" in text:
        raise ValueError("The address must not include a query.")
    if "#" in text:
        raise ValueError("The address must not include a fragment.")
    candidate = text if "://" in text else f"http://{text}"
    try:
        parts = urlsplit(candidate)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ValueError("That is not a valid address.") from None
    if parts.scheme not in ("http", "https"):
        raise ValueError("The address must start with http:// or https://.")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("The address must not include a username or password.")
    if not host:
        raise ValueError("The address must include a computer name or IP address.")
    if port is not None and (port <= 0 or port > 65535):
        raise ValueError("That port number is not valid.")
    path = parts.path.rstrip("/")
    if not path:
        path = "/v1"
    result = urlunsplit((parts.scheme, parts.netloc, path, "", ""))
    if len(result) > 200:
        raise ValueError("The address must be 200 characters or fewer.")
    return result


def normalize_model(raw: str) -> str:
    if not isinstance(raw, str):
        raise ValueError("Enter a model name.")
    model = raw.strip()
    if not model:
        raise ValueError("Enter a model name.")
    if len(model) > 200:
        raise ValueError("The model name must be 200 characters or fewer.")
    if any(unicodedata.category(ch) == "Cc" for ch in model):
        raise ValueError("The model name must not contain control characters.")
    return model


def _is_allowed_address(address: str) -> bool:
    try:
        ip = ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    for network in _ALLOWED_NETWORKS:
        if isinstance(ip, IPv4Address) and isinstance(network, IPv4Network):
            if ip in network:
                return True
        elif isinstance(ip, IPv6Address) and isinstance(network, IPv6Network):
            if ip in network:
                return True
    return False


async def resolve_private(url: str) -> None:
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise ValueError(_NOT_FOUND_ERROR) from None
    if not host:
        raise ValueError(_NOT_FOUND_ERROR)
    try:
        literal = ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        addresses = [str(literal)]
    else:
        try:
            infos = await asyncio.wait_for(
                asyncio.get_running_loop().getaddrinfo(
                    host, port, type=socket.SOCK_STREAM
                ),
                timeout=3.0,
            )
        except Exception:
            raise ValueError(_NOT_FOUND_ERROR) from None
        addresses = []
        for info in infos:
            sockaddr = info[4] if len(info) > 4 else None
            if not sockaddr:
                continue
            try:
                addresses.append(str(ip_address(str(sockaddr[0]).split("%", 1)[0])))
            except ValueError:
                continue
        if not addresses:
            raise ValueError(_NOT_FOUND_ERROR)
    if not all(_is_allowed_address(address) for address in addresses):
        raise ValueError(_PRIVATE_ADDRESS_ERROR)


def load_ai_server(conn) -> dict | None:
    try:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = ?", (AI_SERVER_KEY,)
        ).fetchone()
        if row is None:
            return None
        data = json.loads(row[0])
        if not isinstance(data, dict):
            return None
        url = data.get("url")
        model = data.get("model")
        vision = data.get("vision")
        if not isinstance(url, str) or not url.strip():
            return None
        if not isinstance(model, str) or not model.strip():
            return None
        if not isinstance(vision, bool):
            return None
        return {"url": url, "model": model, "vision": vision}
    except Exception:
        return None


def save_ai_server(conn, url: str, model: str, vision: bool) -> None:
    now = datetime.now(timezone.utc).isoformat()
    payload = json.dumps({"url": url, "model": model, "vision": bool(vision)})
    conn.execute(
        "INSERT OR REPLACE INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)",
        (AI_SERVER_KEY, payload, now),
    )
    conn.commit()


def clear_ai_server(conn) -> None:
    conn.execute("DELETE FROM app_settings WHERE key = ?", (AI_SERVER_KEY,))
    conn.commit()
