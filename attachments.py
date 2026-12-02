"""Images attached to tasks: checking them, keeping them on disk, telling agents about them.

The Telegram bot and the dashboard both store images through this module, and
service.py reads them back when the task runs — so every entry point applies
the same limits and no agent is ever handed a file that was not verified.
"""

from __future__ import annotations

import logging
import os
import re
import uuid

import db

ATTACHMENTS_DIR = os.getenv("ATTACHMENTS_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "attachments")
MAX_IMAGES_PER_TASK = 10
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_NAME_CHARS = 120
ORPHAN_TTL_SECONDS = 24 * 3600      # uploaded but never queued with a task

# What the file really is, by its first bytes — never by its name or declared type.
_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "png", "image/png"),
    (b"\xff\xd8\xff", "jpg", "image/jpeg"),
    (b"GIF87a", "gif", "image/gif"),
    (b"GIF89a", "gif", "image/gif"),
)
ACCEPTED_MIME_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")

logger = logging.getLogger(__name__)


class AttachmentError(ValueError):
    """An image that cannot be accepted; the message is safe to show to the user."""


def image_type(data: bytes) -> tuple[str, str] | None:
    """(file extension, mime type) for a supported image, else None."""
    for signature, extension, mime in _SIGNATURES:
        if data.startswith(signature):
            return extension, mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    return None


def check_image(data: bytes) -> tuple[str, str]:
    """Return (extension, mime type), or raise AttachmentError saying why it is refused."""
    if not data:
        raise AttachmentError("the file is empty")
    if len(data) > MAX_IMAGE_BYTES:
        raise AttachmentError(f"it is larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB")
    kind = image_type(data)
    if kind is None:
        raise AttachmentError("it is not a PNG, JPEG, GIF or WebP image")
    return kind


def _clean_name(name: str | None, extension: str) -> str:
    base = os.path.basename((name or "").replace("\\", "/"))
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip()
    return base[:MAX_NAME_CHARS] or f"image.{extension}"


def public(row: dict) -> dict:
    """What a client may know about an attachment — never where it is stored."""
    return {"id": row["id"], "name": row["name"], "mime": row["mime"], "size": row["size"]}


def save_image(data: bytes, name: str | None = None) -> dict:
    """Verify and store one image, not yet linked to any task. Returns its public description."""
    extension, mime = check_image(data)
    attachment_id = uuid.uuid4().hex
    os.makedirs(ATTACHMENTS_DIR, mode=0o700, exist_ok=True)
    path = os.path.join(ATTACHMENTS_DIR, f"{attachment_id}.{extension}")
    with open(path, "xb") as handle:
        handle.write(data)
    try:
        db.add_attachment(attachment_id, _clean_name(name, extension), path, mime, len(data))
    except Exception:
        os.remove(path)     # never leave a file nothing points at
        raise
    db.prune_orphan_attachments(ORPHAN_TTL_SECONDS)
    return {"id": attachment_id, "name": _clean_name(name, extension), "mime": mime, "size": len(data)}


def task_image_paths(task_id: int) -> list[str]:
    """Files of a task's images that are still on disk, in the order they were attached."""
    rows = db.get_task_attachments(task_id)
    paths = [row["path"] for row in rows if os.path.isfile(row["path"])]
    if len(paths) != len(rows):
        logger.warning("Task %s: %d attached image(s) are no longer on disk", task_id, len(rows) - len(paths))
    return paths


def prompt_block(paths: list[str]) -> str:
    """What an agent is told about the images that came with its task."""
    if not paths:
        return ""
    many = len(paths) != 1
    listing = "\n".join(f"- {path}" for path in paths)
    return (
        f"\n\n---\nThe user attached {len(paths)} image{'s' if many else ''} to this request, "
        f"saved on this machine at:\n{listing}\n"
        f"Look at {'each of them' if many else 'it'} before you start — open the file"
        f"{'s' if many else ''} with your file-reading tool if you cannot already see "
        f"{'them' if many else 'it'}."
    )
