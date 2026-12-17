"""Access uploads and create workspace files without following agent-controlled links."""

import os
import shutil
import stat
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import BinaryIO

from scripts.sandbox import (
    ensure_sandbox_root,
    get_sandbox_config,
    is_allowed_attachment_source,
    upload_root,
)


@contextmanager
def _directory(root: Path, relative: Path, *, create: bool) -> Generator[int]:
    if relative.is_absolute() or ".." in relative.parts:
        raise PermissionError("Invalid directory")
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open(root, flags)
    try:
        for part in relative.parts:
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def open_upload(path: Path) -> Generator[BinaryIO]:
    if not get_sandbox_config().enabled:
        with path.open("rb") as stream:
            yield stream
        return
    if not is_allowed_attachment_source(path):
        raise PermissionError("Invalid upload")
    root = upload_root()
    with _directory(root, path.parent.relative_to(root), create=False) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise PermissionError("Invalid upload")
            yield stream


def copy_upload(source: Path, batch: Path, name: str) -> tuple[Path, int]:
    cfg = get_sandbox_config()
    if cfg.enabled:
        root = ensure_sandbox_root(cfg.root)
        relative = batch.absolute().relative_to(root)
        directory = _directory(root, relative, create=True)
    else:
        batch.mkdir(parents=True, mode=0o700, exist_ok=True)
        directory = nullcontext(None)
    with open_upload(source) as stream, directory as parent:
        dest = batch / name
        counter = 0
        while True:
            try:
                fd = os.open(
                    dest.name if parent is not None else dest,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                    dir_fd=parent,
                )
                break
            except FileExistsError:
                counter += 1
                dest = batch / f"{Path(name).stem}_{counter}{Path(name).suffix}"
        with os.fdopen(fd, "wb") as target:
            shutil.copyfileobj(stream, target)
            return dest, target.tell()
