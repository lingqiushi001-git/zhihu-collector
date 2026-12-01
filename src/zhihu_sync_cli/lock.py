"""跨平台单实例文件锁与原子写入工具。"""
import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any


def atomic_replace(src: Path, dst: Path, retries: int = 5, base_delay: float = 0.1) -> None:
    """原子替换文件，遇到权限或 Windows 共享冲突时退避重试。"""
    retries = max(0, retries)
    for attempt in range(retries + 1):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            retryable = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)
            if not retryable or attempt == retries:
                raise
            time.sleep(base_delay * 2 ** attempt)


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """通过同目录临时文件 + os.replace 实现原子写入，防止半写损坏。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        atomic_replace(Path(tmp_name), path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data: Any, indent: int = 2) -> None:
    """原子写入 JSON 文件。"""
    text = json.dumps(data, ensure_ascii=False, indent=indent) + "\n"
    atomic_write_text(path, text)


class LockError(RuntimeError):
    """无法获取单实例锁。"""


@contextmanager
def instance_lock(lock_path: Path):
    """跨平台非阻塞单实例文件锁（POSIX fcntl / Windows msvcrt）。"""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+", encoding="utf-8")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError as exc:
                raise LockError(f"已有另一个 zhihu-sync 实例正在运行（锁文件：{lock_path}）") from exc
        else:
            import fcntl
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as exc:
                raise LockError(f"已有另一个 zhihu-sync 实例正在运行（锁文件：{lock_path}）") from exc

        fh.seek(0)
        fh.truncate()
        fh.write(f"pid={os.getpid()}\n")
        fh.flush()
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()
