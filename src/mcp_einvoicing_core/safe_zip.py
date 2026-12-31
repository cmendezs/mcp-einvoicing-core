"""Read a ZIP archive from an untrusted source, in memory and within limits.

Nothing is written to disk. Entry names that could leave a target folder,
symbolic links, encrypted entries and duplicate names are refused, and sizes
are counted on the decompressed bytes, not on what the archive declares.
"""

from __future__ import annotations

import io
import stat
import zipfile
import zlib
from pathlib import Path

from mcp_einvoicing_core.exceptions import EInvoicingError

__all__ = ["UnsafeArchiveError", "read_zip"]

_MB = 1024 * 1024


class UnsafeArchiveError(EInvoicingError):
    """The archive is damaged, unsafe or over a limit."""


def read_zip(
    source: bytes | Path,
    *,
    max_entries: int = 100,
    max_entry_size: int = 20 * _MB,
    max_total_size: int = 50 * _MB,
    max_archive_size: int = 50 * _MB,
    max_name_length: int = 255,
) -> dict[str, bytes]:
    """Return the files of the archive as ``{entry name: content}``.

    Args:
        source: The archive as bytes, or its path.
        max_entries: Most entries, folders included.
        max_entry_size: Most decompressed bytes in one entry.
        max_total_size: Most decompressed bytes in all entries.
        max_archive_size: Most bytes in the archive itself.
        max_name_length: Longest entry name.

    Raises:
        UnsafeArchiveError: Any rule or limit above is broken.
    """
    if isinstance(source, Path):
        if source.stat().st_size > max_archive_size:
            raise UnsafeArchiveError("The archive is over the size limit.")
        source = source.read_bytes()
    if len(source) > max_archive_size:
        raise UnsafeArchiveError("The archive is over the size limit.")

    files: dict[str, bytes] = {}
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(source)) as archive:
            entries = archive.infolist()
            if len(entries) > max_entries:
                raise UnsafeArchiveError(f"The archive has more than {max_entries} entries.")
            for info in entries:
                _check_entry(info, max_name_length)
                if info.is_dir():
                    continue
                if info.filename in files:
                    raise UnsafeArchiveError(f"Duplicate entry: {info.filename!r}.")
                limit = min(max_entry_size, max_total_size - total)
                with archive.open(info) as handle:
                    content = handle.read(limit + 1)
                if len(content) > limit:
                    raise UnsafeArchiveError(
                        f"Entry {info.filename!r} takes the archive over the size limit."
                    )
                total += len(content)
                files[info.filename] = content
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError) as exc:
        raise UnsafeArchiveError(f"The archive cannot be read: {exc}") from exc
    return files


def _check_entry(info: zipfile.ZipInfo, max_name_length: int) -> None:
    name = info.orig_filename
    if not name or len(name) > max_name_length:
        raise UnsafeArchiveError("An entry name is empty or too long.")
    parts = name.split("/")
    if "\\" in name or "\x00" in name or name.startswith("/") or ".." in parts or ":" in parts[0]:
        raise UnsafeArchiveError(f"Unsafe entry name: {name!r}.")
    if stat.S_ISLNK(info.external_attr >> 16):
        raise UnsafeArchiveError(f"Entry {name!r} is a symbolic link.")
    if info.flag_bits & 0x1:
        raise UnsafeArchiveError(f"Entry {name!r} is encrypted.")
