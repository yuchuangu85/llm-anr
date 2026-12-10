"""Safe streaming loader helpers for binary/size filtering and AOSP dumpstate splitting."""

from __future__ import annotations

import io
from pathlib import Path
import re
from typing import Any, BinaryIO, Iterable

SKIP_BINARY_EXTENSIONS = frozenset({
    ".hprof",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".ico",
    ".mp4",
    ".mkv",
    ".webm",
    ".avi",
    ".mov",
    ".mp3",
    ".ogg",
    ".wav",
    ".pdf",
    ".apk",
    ".jar",
    ".dex",
    ".odex",
    ".vdex",
    ".art",
    ".so",
    ".o",
    ".a",
    ".bin",
    ".img",
    ".pb",
    ".perfetto-trace",
    ".pftrace",
    ".sqlite",
    ".db",
    ".db-wal",
    ".db-shm",
    ".ttf",
    ".otf",
    ".woff",
    ".woff2",
    ".pyc",
    ".class",
})

# Non-dumpstate individual text files above 128 MiB are skipped to prevent OOM.
# Monolithic AOSP dumpstate bugreports are streamed line-by-line and split into
# only ANR-relevant sections, so they are allowed past this threshold.
MAX_NON_DUMPSTATE_FILE_BYTES = 128 * 1024 * 1024
_HEADER_SAMPLE_BYTES = 8192

_BINARY_MAGIC_PREFIXES = (
    b"JAVA PROFILE",
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"%PDF-",
    b"\x7fELF",
    b"SQLite format 3\x00",
    b"PK\x03\x04",
    b"\x1f\x8b\x08",
    b"BZh",
    b"\xfd7zXZ\x00",
)

_DUMPSTATE_HEADER_RE = re.compile(
    r"(?:^==\s*dumpstate:\s*\d{4}-\d{2}-\d{2}|^------\s+(?:SYSTEM LOG|MAIN LOG|EVENT LOG|KERNEL LOG|VM TRACES AT LAST ANR|VM TRACES JUST NOW|DUMPSYS)\b)",
    re.IGNORECASE | re.MULTILINE,
)
_DUMPSTATE_SECTION_RE = re.compile(r"^------\s+(?P<title>.+?)\s+------\s*$")
_DUMPSTATE_DURATION_RE = re.compile(r"^------\s+[\d.]+s\s+was\s+the\s+duration\s+of\b", re.IGNORECASE)
_DUMPSYS_SERVICE_RE = re.compile(r"^DUMP OF SERVICE\s+(?P<service>[^\s:]+)\s*:", re.IGNORECASE)

_SECTION_VIRTUAL_NAMES = (
    ("system_log.txt", ("SYSTEM LOG", "MAIN LOG", "RADIO LOG", "CRASH LOG")),
    ("event_log.txt", ("EVENT LOG",)),
    ("kernel_log.txt", ("KERNEL LOG", "LAST KMSG")),
    ("anr_traces.txt", ("VM TRACES AT LAST ANR", "VM TRACES JUST NOW")),
    ("meminfo.txt", ("DUMPSYS MEMINFO",)),
    ("dumpsys_input.txt", ("DUMPSYS INPUT",)),
    ("dumpsys_window.txt", ("DUMPSYS WINDOW",)),
    ("dumpsys_activity.txt", ("DUMPSYS ACTIVITY",)),
    ("binder_logs.txt", ("BINDER TRANSACTIONS", "BINDER STATE", "BINDER TRANSACTION LOG")),
)

_DUMPSYS_SERVICE_TARGETS = {
    "meminfo": "meminfo.txt",
    "input": "dumpsys_input.txt",
    "window": "dumpsys_window.txt",
    "activity": "dumpsys_activity.txt",
}

_ACTIVITY_KEEP_RE = re.compile(
    r"(?:ApplicationExitInfo|Historical Process Exit|ACTIVITY MANAGER BROADCAST|ACTIVITY MANAGER SERVICES|ACTIVITY MANAGER CONTENT PROVIDERS|isFrozen\s*=\s*true|Frozen:\s*true|ANR\b|SyncBarrier|postSyncBarrier)",
    re.IGNORECASE,
)
_MAX_DUMPSYS_SECTION_LINES = 4000


def is_binary_extension(path: str | Path) -> bool:
    """Return True if *path* has a known non-text binary extension."""
    suffixes = [suffix.lower() for suffix in Path(path).suffixes]
    return bool(suffixes and suffixes[-1] in SKIP_BINARY_EXTENSIONS)


def looks_binary_sample(sample: bytes) -> bool:
    """Detect binary payloads from a header sample without rejecting invalid UTF-8 logs."""
    if not sample:
        return False
    if any(sample.startswith(magic) for magic in _BINARY_MAGIC_PREFIXES):
        return True
    if b"\x00" in sample:
        return True
    return False


def is_dumpstate_sample(sample_text: str) -> bool:
    """Return True when the header sample looks like a monolithic AOSP dumpstate report."""
    return bool(_DUMPSTATE_HEADER_RE.search(sample_text))


def _virtual_name_for_dumpstate_section(title: str) -> str | None:
    upper = title.strip().upper()
    for virtual_name, prefixes in _SECTION_VIRTUAL_NAMES:
        for prefix in prefixes:
            if upper == prefix or upper.startswith(prefix + " ") or upper.startswith(prefix + "("):
                return virtual_name
    return None


def split_dumpstate_lines(
    lines: Iterable[str],
    path_label: str,
    *,
    readable: bool = True,
) -> list[dict[str, Any]]:
    """Split a monolithic AOSP ``bugreport-*.txt`` stream into virtual source entries.

    Only ANR-relevant sections (system/main/radio/crash logcat, event log,
    kernel log, VM ANR traces, and meminfo) are retained, keeping memory usage
    bounded even for 100+ MiB bugreports.
    """
    buckets: dict[str, list[str]] = {}
    current_target: str | None = None

    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if _DUMPSTATE_DURATION_RE.match(line):
            current_target = None
            continue
        section_match = _DUMPSTATE_SECTION_RE.match(line)
        if section_match:
            current_target = _virtual_name_for_dumpstate_section(section_match.group("title"))
            continue
        service_match = _DUMPSYS_SERVICE_RE.match(line)
        if service_match:
            service_name = service_match.group("service").strip().lower()
            current_target = _DUMPSYS_SERVICE_TARGETS.get(service_name)
            if current_target is not None:
                buckets.setdefault(current_target, []).append(line)
            continue
        if current_target is not None:
            bucket = buckets.setdefault(current_target, [])
            if current_target == "dumpsys_activity.txt":
                if len(bucket) < _MAX_DUMPSYS_SECTION_LINES and _ACTIVITY_KEEP_RE.search(line):
                    bucket.append(line)
            elif current_target in {"dumpsys_input.txt", "dumpsys_window.txt", "binder_logs.txt"}:
                if len(bucket) < _MAX_DUMPSYS_SECTION_LINES:
                    bucket.append(line)
            else:
                bucket.append(line)

    entries: list[dict[str, Any]] = []
    for virtual_name, _ in _SECTION_VIRTUAL_NAMES:
        collected = buckets.get(virtual_name)
        if not collected:
            continue
        entries.append({
            "path": f"{path_label}/__dumpstate__/{virtual_name}",
            "content": "\n".join(collected),
            "readable": readable,
        })
    return entries


def _iter_stream_lines(sample: bytes, handle: BinaryIO) -> tuple[Iterable[str], list[bool]]:
    """Yield decoded text lines from *sample* + remaining *handle* bytes."""
    had_decode_error = [False]

    def _gen() -> Iterable[str]:
        buffer = sample
        chunk_size = 65536
        while True:
            while True:
                nl = buffer.find(b"\n")
                if nl == -1:
                    break
                raw_line = buffer[: nl + 1]
                buffer = buffer[nl + 1 :]
                try:
                    yield raw_line.decode("utf-8")
                except UnicodeDecodeError:
                    had_decode_error[0] = True
                    yield raw_line.decode("utf-8", errors="replace")
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            buffer += chunk
        if buffer:
            try:
                yield buffer.decode("utf-8")
            except UnicodeDecodeError:
                had_decode_error[0] = True
                yield buffer.decode("utf-8", errors="replace")

    return _gen(), had_decode_error


def read_entry_stream_safely(
    handle: BinaryIO,
    path_label: str,
    *,
    size_bytes: int | None = None,
    max_bytes: int = MAX_NON_DUMPSTATE_FILE_BYTES,
) -> list[dict[str, Any]]:
    """Safely read a file/archive stream into one or more source entries.

    - Skips known binary extensions (e.g. ``.hprof``, ``.mp4``, ``.png``) with 0 reads.
    - Peeks the first 8 KiB to reject binary/NUL payloads before allocating memory.
    - Streams monolithic AOSP ``dumpstate`` files into virtual per-source entries.
    - Skips oversized non-dumpstate files exceeding *max_bytes*.
    """
    if is_binary_extension(path_label):
        return []

    sample = handle.read(_HEADER_SAMPLE_BYTES)
    if not sample:
        return [{"path": path_label, "content": "", "readable": True}]
    if looks_binary_sample(sample):
        return []

    sample_text = sample.decode("utf-8", errors="replace")
    if is_dumpstate_sample(sample_text):
        line_iter, had_error = _iter_stream_lines(sample, handle)
        entries = split_dumpstate_lines(line_iter, path_label, readable=True)
        if had_error[0]:
            for entry in entries:
                entry["readable"] = False
        return entries

    if size_bytes is not None and size_bytes > max_bytes:
        return []

    remaining_limit = max(0, max_bytes - len(sample) + 1)
    rest = handle.read(remaining_limit)
    if len(sample) + len(rest) > max_bytes:
        return []
    data = sample + rest
    try:
        return [{"path": path_label, "content": data.decode("utf-8"), "readable": True}]
    except UnicodeDecodeError:
        return [{"path": path_label, "content": data.decode("utf-8", errors="replace"), "readable": False}]


def read_file_safely(
    file_path: Path,
    relative_label: str,
    *,
    max_bytes: int = MAX_NON_DUMPSTATE_FILE_BYTES,
) -> list[dict[str, Any]]:
    """Read a filesystem file safely with binary/size guards and dumpstate splitting."""
    if is_binary_extension(file_path):
        return []
    try:
        size_bytes = file_path.stat().st_size
    except OSError:
        size_bytes = None
    with file_path.open("rb") as handle:
        return read_entry_stream_safely(handle, relative_label, size_bytes=size_bytes, max_bytes=max_bytes)


def split_dumpstate_text(content: str, path_label: str, *, readable: bool = True) -> list[dict[str, Any]]:
    """Split an already-loaded dumpstate string into virtual entries (for tests/helpers)."""
    if not is_dumpstate_sample(content[:_HEADER_SAMPLE_BYTES]):
        return [{"path": path_label, "content": content, "readable": readable}]
    return split_dumpstate_lines(io.StringIO(content), path_label, readable=readable)


__all__ = [
    "MAX_NON_DUMPSTATE_FILE_BYTES",
    "SKIP_BINARY_EXTENSIONS",
    "is_binary_extension",
    "is_dumpstate_sample",
    "looks_binary_sample",
    "read_entry_stream_safely",
    "read_file_safely",
    "split_dumpstate_lines",
    "split_dumpstate_text",
]
