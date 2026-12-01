"""Custom Cloudinary storage backend that routes images, videos, and raw files automatically."""

from __future__ import annotations

import os

import cloudinary.uploader
from cloudinary_storage.storage import (
    RESOURCE_TYPES,
    MediaCloudinaryStorage,
    UploadedFile,
)


class AutoMediaCloudinaryStorage(MediaCloudinaryStorage):
    """
    Extend MediaCloudinaryStorage so uploaded videos (such as damage-dispute clips)
    and raw documents (such as PDF escalation attachments) are uploaded and served
    under their proper Cloudinary resource_type instead of forcing 'image'.
    """

    VIDEO_EXTENSIONS = frozenset(
        {
            ".mp4",
            ".mov",
            ".m4v",
            ".webm",
            ".mkv",
            ".avi",
            ".3gp",
            ".flv",
            ".wmv",
        }
    )
    RAW_EXTENSIONS = frozenset(
        {
            ".pdf",
            ".doc",
            ".docx",
            ".txt",
            ".csv",
            ".xlsx",
            ".zip",
        }
    )

    def get_available_name(self, name, max_length=None):
        normalized = (name or "").replace("\\", "/")
        if max_length is None:
            return normalized
        directory, filename = (
            normalized.rsplit("/", 1) if "/" in normalized else ("", normalized)
        )
        stem, ext = os.path.splitext(filename)
        prefix = self._normalize_path(self._get_prefix().lstrip("/"))
        reserve = max(16, len(prefix) + 14)
        dir_len = len(directory) + (1 if directory else 0)
        max_stem_len = max(8, max_length - dir_len - len(ext) - reserve)
        trimmed_filename = f"{stem[:max_stem_len]}{ext}"
        candidate = f"{directory}/{trimmed_filename}" if directory else trimmed_filename
        return candidate[:max_length]

    def _get_resource_type(self, name: str) -> str:
        ext = os.path.splitext((name or "").strip())[1].lower()
        if ext in self.VIDEO_EXTENSIONS:
            return RESOURCE_TYPES["VIDEO"]
        if ext in self.RAW_EXTENSIONS:
            return RESOURCE_TYPES["RAW"]
        return RESOURCE_TYPES["IMAGE"]

    def _save(self, name, content):
        content_type = (getattr(content, "content_type", "") or "").lower()
        name = self._normalise_name(name)
        ext = os.path.splitext((name or "").strip())[1].lower()
        if not ext and content_type.startswith("video/"):
            name = f"{name}.mp4"
        elif not ext and content_type == "application/pdf":
            name = f"{name}.pdf"
        name = self._prepend_prefix(name)
        content = UploadedFile(content, name)
        response = self._upload(name, content)
        public_id = response["public_id"]
        fmt = (response.get("format") or "").strip().lstrip(".")
        resource_type = response.get("resource_type") or self._get_resource_type(name)
        # Keep the extension on image/video public_ids so later _get_url / delete calls
        # reliably infer the original resource_type from the stored name.
        if (
            resource_type in (RESOURCE_TYPES["IMAGE"], RESOURCE_TYPES["VIDEO"])
            and fmt
            and not public_id.lower().endswith(f".{fmt.lower()}")
        ):
            return f"{public_id}.{fmt}"
        return public_id

    def delete(self, name):
        resource_type = self._get_resource_type(name)
        public_id = (
            os.path.splitext(name)[0]
            if resource_type in (RESOURCE_TYPES["IMAGE"], RESOURCE_TYPES["VIDEO"])
            else name
        )
        response = cloudinary.uploader.destroy(
            public_id,
            invalidate=True,
            resource_type=resource_type,
        )
        return response.get("result") == "ok"
