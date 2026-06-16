import os
import json
import time
import socket
import logging
import tempfile
from typing import Any, Optional, Dict, Tuple


logger = logging.getLogger(__name__)


# ------------------------------------------------------------
# ---------------------- File Manager ---------------------
# ------------------------------------------------------------

class FileManager:
    """Handles file I/O operations."""
    
    @staticmethod
    def ensure_directory(path: str) -> None:
        """Create directory if it doesn't exist."""
        os.makedirs(path, exist_ok=True)
    
    @staticmethod
    def save_json(data: Any, filepath: str) -> None:
        """Save data as JSON to file."""
        content = json.dumps(data, indent=4, ensure_ascii=False)
        FileManager._atomic_write_text(content, filepath)
    
    @staticmethod
    def load_json(filepath: str) -> Optional[Dict[str, Any]]:
        """Load JSON from file, return None if file doesn't exist."""
        if not os.path.exists(filepath):
            return None

        with open(filepath, 'r', encoding='utf-8') as f:
            content = f.read()

        if not content.strip():
            raise ValueError(f"JSON file is empty: {filepath}")

        try:
            return json.loads(content)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in {filepath}: {exc}") from exc

    @staticmethod
    def load_json_with_fallback(primary_path: str, fallback_path: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Load JSON from primary path, falling back to a secondary path if needed."""
        primary_error: Exception | None = None

        try:
            data = FileManager.load_json(primary_path)
            if data is not None:
                return data, primary_path
        except Exception as exc:
            primary_error = exc
            logger.warning("Failed to load JSON from %s: %s", primary_path, exc)

        try:
            data = FileManager.load_json(fallback_path)
            if data is not None:
                logger.warning("Falling back to JSON file %s after primary load failure.", fallback_path)
                return data, fallback_path
        except Exception as exc:
            logger.warning("Failed to load JSON from fallback %s: %s", fallback_path, exc)
            if primary_error is not None:
                raise primary_error
            raise

        if primary_error is not None:
            raise primary_error
        return None, None
    
    @staticmethod
    def save_text(content: str, filepath: str) -> None:
        """Save text content to file."""
        FileManager._atomic_write_text(content, filepath)

    @staticmethod
    def append_text(content: str, filepath: str) -> None:
        """Append text to a file and flush it to disk."""
        directory = os.path.dirname(filepath) or "."
        FileManager.ensure_directory(directory)
        with open(filepath, "a", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
    
    @staticmethod
    def load_text(filepath: str) -> str:
        """Load text content from file."""
        with open(filepath, 'r', encoding='utf-8', errors='replace') as f:
            return f.read()

    @staticmethod
    def create_directory_lock(directory: str, lock_filename: str = ".codewiki.run.lock") -> "DirectoryLock":
        """Create a lock object for a documentation output directory."""
        return DirectoryLock(directory, lock_filename)

    @staticmethod
    def _atomic_write_text(content: str, filepath: str) -> None:
        """Atomically replace a text file to avoid partial writes on interruption."""
        directory = os.path.dirname(filepath) or "."
        FileManager.ensure_directory(directory)

        temp_fd = None
        temp_path = None
        try:
            temp_fd, temp_path = tempfile.mkstemp(
                dir=directory,
                prefix=f".{os.path.basename(filepath)}.",
                suffix=".tmp",
                text=True,
            )
            with os.fdopen(temp_fd, "w", encoding="utf-8") as temp_file:
                temp_fd = None
                temp_file.write(content)
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.replace(temp_path, filepath)
        finally:
            if temp_fd is not None:
                os.close(temp_fd)
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)


class DirectoryLock:
    """Filesystem lock to prevent multiple runs from writing to one output directory."""

    def __init__(self, directory: str, lock_filename: str = ".codewiki.run.lock"):
        self.directory = directory
        self.lock_path = os.path.join(directory, lock_filename)
        self._acquired = False

    def acquire(self) -> "DirectoryLock":
        FileManager.ensure_directory(self.directory)
        payload = {
            "pid": os.getpid(),
            "hostname": socket.gethostname(),
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }

        while True:
            try:
                fd = os.open(self.lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
                with os.fdopen(fd, "w", encoding="utf-8") as lock_file:
                    json.dump(payload, lock_file, indent=2, ensure_ascii=False)
                    lock_file.flush()
                    os.fsync(lock_file.fileno())
                self._acquired = True
                return self
            except FileExistsError:
                if self._remove_stale_lock():
                    continue
                lock_info = self._read_lock_info()
                holder = f"pid={lock_info.get('pid', 'unknown')}" if lock_info else "unknown holder"
                raise RuntimeError(
                    f"Output directory is already in use: {self.directory}. Existing lock holder: {holder}"
                )

    def release(self) -> None:
        if not self._acquired:
            return
        try:
            if os.path.exists(self.lock_path):
                os.unlink(self.lock_path)
        finally:
            self._acquired = False

    def _read_lock_info(self) -> Dict[str, Any]:
        try:
            with open(self.lock_path, "r", encoding="utf-8") as lock_file:
                content = lock_file.read().strip()
            if not content:
                return {}
            data = json.loads(content)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _remove_stale_lock(self) -> bool:
        lock_info = self._read_lock_info()
        pid = lock_info.get("pid")
        if not isinstance(pid, int):
            logger.warning("Removing malformed lock file at %s", self.lock_path)
            os.unlink(self.lock_path)
            return True

        if os.path.exists(f"/proc/{pid}"):
            return False

        logger.warning("Removing stale lock file at %s for exited pid %s", self.lock_path, pid)
        os.unlink(self.lock_path)
        return True

    def __enter__(self) -> "DirectoryLock":
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()

file_manager = FileManager()
