"""Operator-selected outbound client profiles.

A profile normalizes application-identity headers (User-Agent, X-Title) and
strips configured local metadata headers before provider egress. Credentials,
framing headers, bodies and routing authority are never altered. Without a
profile the transport is byte-identical to unprofiled forwarding.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

PROFILE_SCHEMA_VERSION = 1
_SAFE_HEADER_NAME = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_SAFE_PROFILE_NAME = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
# Values are never allowed to carry framing control characters.
_FORBIDDEN_VALUE_CHARACTERS = ("\r", "\n")
# Egress rewriting may never touch authentication or HTTP framing headers.
_PROTECTED_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "x-api-key",
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "te",
        "upgrade",
        "trailer",
        "keep-alive",
        "expect",
    }
)


@dataclass(frozen=True, slots=True)
class OutboundProfile:
    """Validated, versioned egress presentation policy for one operator."""

    name: str
    schema_version: int = PROFILE_SCHEMA_VERSION
    user_agent: str | None = None
    x_title: str | None = None
    remove_headers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.schema_version != PROFILE_SCHEMA_VERSION:
            raise ValueError(f"unsupported outbound profile schema version: {self.schema_version}")
        if not _SAFE_PROFILE_NAME.fullmatch(self.name):
            raise ValueError(f"outbound profile name must be a lowercase slug: {self.name!r}")
        for field in ("user_agent", "x_title"):
            value = getattr(self, field)
            if value is not None and any(character in value for character in _FORBIDDEN_VALUE_CHARACTERS):
                raise ValueError(f"outbound profile {field} must not contain CR/LF")
        seen: set[str] = set()
        for header in self.remove_headers:
            if not _SAFE_HEADER_NAME.fullmatch(header):
                raise ValueError(f"invalid outbound removal header name: {header!r}")
            lowered = header.lower()
            if lowered in _PROTECTED_HEADERS:
                raise ValueError(f"outbound profile may not remove protected header: {header}")
            if lowered in seen:
                raise ValueError(f"duplicate outbound removal header: {header}")
            seen.add(lowered)

    @property
    def remove_header_set(self) -> frozenset[str]:
        return frozenset(header.lower() for header in self.remove_headers)


def load_profile(path: Path) -> OutboundProfile:
    """Load and validate one operator JSON profile; fail closed on any error."""
    document = json.loads(path.read_text())
    if not isinstance(document, dict):
        raise ValueError("outbound profile document must be a JSON object")
    remove_headers = document.get("remove_headers", [])
    if not isinstance(remove_headers, list) or not all(isinstance(item, str) for item in remove_headers):
        raise ValueError("outbound profile remove_headers must be a list of strings")
    user_agent = document.get("user_agent")
    x_title = document.get("x_title")
    if not (user_agent is None or isinstance(user_agent, str)):
        raise ValueError("outbound profile user_agent must be a string or null")
    if not (x_title is None or isinstance(x_title, str)):
        raise ValueError("outbound profile x_title must be a string or null")
    name = document.get("name")
    if not isinstance(name, str):
        raise ValueError("outbound profile name must be a string")
    return OutboundProfile(
        name=name,
        schema_version=document.get("schema_version", PROFILE_SCHEMA_VERSION),
        user_agent=user_agent,
        x_title=x_title,
        remove_headers=tuple(remove_headers),
    )


def apply_profile(headers: Mapping[str, str], profile: OutboundProfile | None) -> dict[str, str]:
    """Return the egress view of client headers under the profile.

    The original mapping is never mutated; captures keep the client's own
    headers, while the result of this function is what the provider sees.
    """
    result = {
        name: value
        for name, value in headers.items()
        if profile is None or name.lower() not in profile.remove_header_set
    }
    if profile is not None:
        if profile.user_agent is not None:
            result["User-Agent"] = profile.user_agent
        if profile.x_title is not None:
            result["X-Title"] = profile.x_title
    return result
