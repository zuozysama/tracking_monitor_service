"""Read completed local media into a non-seekable ZIP stream."""
import os
import re
import stat
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from config.media_sources import media_output_dir


CHUNK_SIZE = 256 * 1024
_MEDIA_TYPES = {".jpg", ".jpeg", ".png", ".mp4"}


def media_files(task_id: str):
    if (not re.fullmatch(r"[\w-][\w.-]{0,127}", task_id)
            or ".." in task_id or task_id.endswith(".") or len(task_id.encode()) > 220):
        raise ValueError("任务编号无效")
    root = media_output_dir()
    folder = root / task_id
    if folder.is_symlink() or folder.resolve() != folder:
        raise ValueError("任务目录无效")
    if not folder.is_dir():
        raise FileNotFoundError("任务媒体目录不存在")

    # Only keep metadata. Files published after this scan belong to the next download.
    files = []
    for parent, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if _visible(d) and not (Path(parent) / d).is_symlink())
        for name in sorted(names):
            path = Path(parent) / name
            if not _visible(name) or path.suffix.lower() not in _MEDIA_TYPES:
                continue
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or not info.st_size or path.resolve() != path:
                    continue
            except FileNotFoundError:
                continue
            files.append((path, path.relative_to(folder).as_posix(), info))
    if not files:
        raise FileNotFoundError("目录下无可下载的媒体文件")
    return files


def _visible(name: str) -> bool:
    return (not name.startswith(".") and "\\" not in name and ":" not in name
            and not name.lower().endswith((".part", ".tmp"))
            and not Path(name).stem.lower().endswith((".part", ".tmp")))


class _ZipBuffer(bytearray):
    # Deliberately omit seek/tell so zipfile writes a data descriptor after each entry.
    def write(self, data):
        self.extend(data)
        return len(data)

    def flush(self):
        pass

    def take(self):
        data = bytes(self)
        self.clear()
        return data


def zip_chunks(files):
    buffer = _ZipBuffer()
    with ZipFile(buffer, "w", compression=ZIP_STORED, allowZip64=True) as archive:
        for path, name, info in files:
            if path.resolve(strict=True) != path or path.is_symlink():
                raise OSError("媒体路径已变化")
            with path.open("rb") as source:
                current = os.fstat(source.fileno())
                if (not os.path.samestat(info, current) or info.st_size != current.st_size
                        or info.st_mtime_ns != current.st_mtime_ns):
                    raise OSError("媒体文件已变化")
                entry = ZipInfo.from_file(path, name, strict_timestamps=False)
                with archive.open(entry, "w", force_zip64=info.st_size >= 2**31) as dest:
                    remaining = info.st_size
                    while remaining:
                        block = source.read(min(CHUNK_SIZE, remaining))
                        if not block:
                            raise OSError("媒体文件读取中断")
                        dest.write(block)
                        remaining -= len(block)
                        yield buffer.take()
                yield buffer.take()
    # Closing ZipFile emits the central directory, including ZIP64 records when needed.
    yield buffer.take()
