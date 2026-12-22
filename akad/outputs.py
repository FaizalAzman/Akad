"""Where a run's files go: a local path, or a URI such as ``s3://bucket/x``.

A URI is written through pyarrow's filesystems, as the Parquet reader reads
one, with the credentials of the environment. The files of a directory are
first written to a private temporary directory and then uploaded, so the
writers need to know local paths only. The location comes from the operator
(an option or a parameter), never from the contract, so the security policy
for datasets does not apply to it.
"""
from __future__ import annotations

import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pyarrow.fs as pafs

from akad.policy import location_secrets, safe_location, scrub

SCHEMES = frozenset({"s3", "gs", "gcs", "abfs", "abfss", "hdfs", "viewfs", "file"})
"""The URI schemes pyarrow can write to."""

# Two characters at least, so that a Windows drive (C:\\x) is not a scheme.
_URI = re.compile(r"([A-Za-z][A-Za-z0-9+.-]+)://")
_FLATTENED_URI = re.compile(rf"({'|'.join(sorted(SCHEMES))}):[/\\][^/\\]")

# Filesystems with real directories, which must exist before a file is written.
_WITH_DIRECTORIES = frozenset({"local", "hdfs"})


def is_uri(target: str | Path) -> bool:
    return isinstance(target, str) and _URI.match(target) is not None


def check_target(target: str | Path) -> None:
    """Refuse, before a run, a target that cannot be written: a URI of an
    unknown scheme, or a URI that was made a ``Path`` (which turns
    ``s3://bucket`` into the local path ``s3:/bucket``)."""
    match = _URI.match(str(target))
    if match is not None and match.group(1).lower() not in SCHEMES:
        raise ValueError(f"cannot write to {match.group(1)}://; use a local path or one of: "
                         f"{', '.join(f'{s}://' for s in sorted(SCHEMES))}")
    if isinstance(target, Path) and _FLATTENED_URI.match(str(target)):
        raise ValueError(f"{str(target)!r} is a URI turned into a Path; pass it as a string")


def shown(target: str | Path) -> str:
    """*target* for a message, without the credentials a URI may hold."""
    return safe_location(target) if isinstance(target, str) and is_uri(target) else str(target)


def join(directory: str | Path, *parts: str) -> str | Path:
    """*parts* below *directory*; the options of a URI (``?region=...``) stay last."""
    if isinstance(directory, Path) or not is_uri(directory):
        return Path(directory).joinpath(*parts)
    base, mark, options = directory.partition("?")
    return "/".join([base.rstrip("/"), *parts]) + mark + options


@contextmanager
def _os_errors(target: str) -> Iterator[None]:
    """Any failure as an ``OSError`` whose text holds no credentials."""
    try:
        yield
    except Exception as exc:
        raise OSError(scrub(str(exc).replace(target, shown(target)), location_secrets(target))) from None


@contextmanager
def writing_directory(directory: str | Path) -> Iterator[Path]:
    """A local directory to write files into. For a local *directory* it is
    that directory, created if needed; for a URI it is a temporary one, whose
    files are uploaded when the block ends without an exception."""
    if isinstance(directory, Path) or not is_uri(directory):
        local = Path(directory)
        local.mkdir(parents=True, exist_ok=True)
        yield local
        return
    with tempfile.TemporaryDirectory(prefix="akad-") as tmp:
        yield Path(tmp)
        with _os_errors(directory):
            fs, root = pafs.FileSystem.from_uri(directory)
            if fs.type_name in _WITH_DIRECTORIES:
                fs.create_dir(root, recursive=True)
            for file in sorted(Path(tmp).iterdir()):
                _upload(fs, file, f"{root.rstrip('/')}/{file.name}")


def _upload(fs: pafs.FileSystem, file: Path, path: str) -> None:
    with file.open("rb") as source, fs.open_output_stream(path) as sink:
        while chunk := source.read(8 * 1024 * 1024):
            sink.write(chunk)


def write_text(target: str | Path, text: str) -> None:
    """Write *text* as UTF-8 to the file *target*."""
    if isinstance(target, Path) or not is_uri(target):
        Path(target).write_text(text, encoding="utf-8")
        return
    with _os_errors(target):
        fs, path = pafs.FileSystem.from_uri(target)
        with fs.open_output_stream(path) as sink:
            sink.write(text.encode("utf-8"))
