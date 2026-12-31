"""A QR of a creator's tag, drawn inline so it is never a link.

Amazon's Participation Requirements bar displaying a link carrying our tag on a
site that is not ours, so the creator's tracking id is shown as copy-only text
beside a QR they can scan with their own phone. The QR encodes the tag itself -
not a URL - so nothing on our page is clickable or redirectable.

Rendering is inline SVG: no image request leaves the page, and the tag is never
sent to a third-party chart service.
"""

from __future__ import annotations

try:  # optional dependency; the page degrades to text without it
    import segno
except Exception:  # pragma: no cover - exercised only where segno is absent
    segno = None


# A standard QR Code, never a Micro QR: most phone cameras - iOS Camera
# included - cannot read Micro QR, and a symbol nobody can scan is worse than no
# symbol. 8 px per module puts the smallest symbol (29 modules with its border)
# at 232 px wide, which scans from a phone screen at arm's length.
MODULE_SCALE = 8
BORDER_MODULES = 2


def make_code(text: str):
    """The QR matrix for this text, or None. Kept separate so a test can decode it."""
    value = str(text or "").strip()
    if not value or segno is None:
        return None
    return segno.make(value, error="m", micro=False)


def svg_for(text: str, *, scale: int = MODULE_SCALE, border: int = BORDER_MODULES) -> str:
    """An inline SVG QR for this text, or an empty string when it cannot be drawn."""
    code = make_code(text)
    if code is None:
        return ""
    return code.svg_inline(scale=scale, border=border, dark="#251f21", light="#ffffff")


def png_bytes(text: str, *, scale: int = MODULE_SCALE, border: int = BORDER_MODULES) -> bytes:
    """The same symbol as a PNG, for a test to decode. Never served to a page."""
    code = make_code(text)
    if code is None:
        return b""
    import io

    buffer = io.BytesIO()
    code.save(buffer, kind="png", scale=scale, border=border)
    return buffer.getvalue()
