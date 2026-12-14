"""
Canonical, versioned, crash-safe queue persistence for Spider Manager.

Provides the single authoritative serialization schema (v2) and atomic disk I/O
shared by ``core.queue_manager.QueueManager`` and legacy ``save_queue`` /
``load_queue`` helpers.
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any, Iterable

from config.constants import DownloadState
from core.download_engine import DownloadSegment, DownloadTask, StreamSegment
from utils.logger import get_logger

from utils.security import redact_headers, redact_text, redact_url

log = get_logger(__name__)

QUEUE_SCHEMA_VERSION = 2

_VALID_STATES = {
    DownloadState.QUEUED,
    DownloadState.DOWNLOADING,
    DownloadState.PAUSED,
    DownloadState.COMPLETED,
    DownloadState.ERROR,
    DownloadState.CANCELLED,
    DownloadState.MERGING,
    DownloadState.VERIFYING,
}

_LEGACY_STATE_ALIASES = {
    "ps": DownloadState.PAUSED,
    "paused": DownloadState.PAUSED,
    "queued": DownloadState.QUEUED,
    "waiting": DownloadState.QUEUED,
    "downloading": DownloadState.DOWNLOADING,
    "active": DownloadState.DOWNLOADING,
    "completed": DownloadState.COMPLETED,
    "complete": DownloadState.COMPLETED,
    "error": DownloadState.ERROR,
    "failed": DownloadState.ERROR,
    "cancelled": DownloadState.CANCELLED,
    "canceled": DownloadState.CANCELLED,
    "merging": DownloadState.MERGING,
    "verifying": DownloadState.VERIFYING,
}


def normalize_task_state(value: Any, *, default: str = DownloadState.PAUSED) -> str:
    """Normalize persisted/legacy task state strings to DownloadState constants."""
    if value is None:
        return default
    raw = str(value.value if hasattr(value, "value") else value).strip().lower()
    if raw in _VALID_STATES:
        return raw
    if raw in _LEGACY_STATE_ALIASES:
        return _LEGACY_STATE_ALIASES[raw]
    return default


def task_to_dict(task: DownloadTask) -> dict[str, Any]:
    """Serialize a DownloadTask into the canonical schema dictionary with secrets redacted."""
    return {
        "id": str(task.id),
        "url": redact_url(str(task.url)),
        "filename": str(task.filename),
        "save_path": str(task.save_path),
        "total_size": int(task.total_size or 0),
        "downloaded": int(task.downloaded or 0),
        "state": normalize_task_state(task.state, default=DownloadState.QUEUED),
        "category": str(task.category or "Other"),
        "download_mode": str(task.download_mode or "direct"),
        "stream_manifest_url": redact_url(str(task.stream_manifest_url or "")),
        "stream_type": str(task.stream_type or ""),
        "stream_duration_sec": float(task.stream_duration_sec or 0.0),
        "is_live": bool(task.is_live),
        "preferred_quality": str(task.preferred_quality or ""),
        "selected_format_id": str(task.selected_format_id or ""),
        "secondary_url": redact_url(str(task.secondary_url or "")),
        "secondary_headers": redact_headers(task.secondary_headers or {}),
        "stream_expires_at": float(task.stream_expires_at or 0.0),
        "source_user_agent": str(task.source_user_agent or ""),
        "source_url": redact_url(str(task.source_url or "")),
        "client_profile": str(task.client_profile or ""),
        "original_url": redact_url(str(task.original_url or "")),
        "clip_start": str(task.clip_start or ""),
        "clip_end": str(task.clip_end or ""),
        "subtitle_langs": str(task.subtitle_langs or ""),
        "embed_subtitles": task.embed_subtitles,
        "zero_merge": task.zero_merge,
        "ftp_options": redact_headers(task.ftp_options or {}),
        "stop_live_requested": bool(task.stop_live_requested),
        "torrent_info_hash": str(task.torrent_info_hash or ""),
        "torrent_files": list(task.torrent_files or []),
        "torrent_trackers": [redact_url(str(tr)) for tr in (task.torrent_trackers or [])],
        "torrent_selected_files": list(task.torrent_selected_files or []),
        "speed": float(task.speed or 0.0),
        "peak_speed": float(task.peak_speed or 0.0),
        "eta": int(task.eta or 0),
        "error": redact_text(str(task.error or "")),
        "failure_category": str(task.failure_category or ""),
        "retry_count": int(task.retry_count or 0),
        "expected_checksum": str(task.expected_checksum or ""),
        "accepts_ranges": bool(task.accepts_ranges),
        "referrer": redact_url(str(task.referrer or "")),
        "headers": redact_headers(task.headers or {}),
        "created_at": float(task.created_at or 0.0),
        "started_at": task.started_at,
        "completed_at": task.completed_at,
        "segments": [
            {
                "index": int(s.index),
                "start": int(s.start),
                "end": int(s.end),
                "downloaded": int(s.downloaded),
                "temp_path": str(s.temp_path),
                "complete": bool(s.complete),
            }
            for s in (task.segments or [])
        ],
        "stream_segments": [
            {
                "url": redact_url(str(s.url)),
                "index": int(s.index),
                "duration_sec": float(s.duration_sec or 0.0),
                "temp_path": str(s.temp_path or ""),
                "complete": bool(s.complete),
                "key_url": redact_url(str(s.key_url or "")),
                "key_iv": str(s.key_iv or ""),
                "byterange_start": int(s.byterange_start or 0),
                "byterange_length": int(s.byterange_length or 0),
                "media_sequence": int(s.media_sequence or 0),
                "init_url": redact_url(str(s.init_url or "")),
                "init_byterange_start": int(s.init_byterange_start or 0),
                "init_byterange_length": int(s.init_byterange_length or 0),
            }
            for s in (task.stream_segments or [])
        ],
    }


def dict_to_task(d: dict[str, Any]) -> DownloadTask:
    """Deserialize a canonical or v1 task dictionary into a DownloadTask."""
    if not isinstance(d, dict):
        raise ValueError("Task entry must be a dict")
    for req_key in ("id", "url", "filename", "save_path"):
        if req_key not in d or d[req_key] is None:
            raise ValueError(f"Missing required task field: {req_key}")

    raw_headers = d.get("headers")
    raw_sec_headers = d.get("secondary_headers")
    raw_ftp_opts = d.get("ftp_options")

    task = DownloadTask(
        id=str(d["id"]),
        url=str(d["url"]),
        filename=str(d["filename"]),
        save_path=str(d["save_path"]),
        total_size=int(d.get("total_size") or 0),
        downloaded=int(d.get("downloaded") or 0),
        state=normalize_task_state(d.get("state"), default=DownloadState.QUEUED),
        category=str(d.get("category") or "Other"),
        download_mode=str(d.get("download_mode") or "direct"),
        stream_manifest_url=str(d.get("stream_manifest_url") or ""),
        stream_type=str(d.get("stream_type") or ""),
        stream_duration_sec=float(d.get("stream_duration_sec") or 0.0),
        is_live=bool(d.get("is_live", False)),
        preferred_quality=str(d.get("preferred_quality") or ""),
        selected_format_id=str(d.get("selected_format_id") or ""),
        secondary_url=str(d.get("secondary_url") or ""),
        secondary_headers=dict(raw_sec_headers) if isinstance(raw_sec_headers, dict) else {},
        stream_expires_at=float(d.get("stream_expires_at") or 0.0),
        source_user_agent=str(d.get("source_user_agent") or ""),
        source_url=str(d.get("source_url") or ""),
        client_profile=str(d.get("client_profile") or ""),
        original_url=str(d.get("original_url") or ""),
        clip_start=str(d.get("clip_start") or ""),
        clip_end=str(d.get("clip_end") or ""),
        subtitle_langs=str(d.get("subtitle_langs") or ""),
        embed_subtitles=d.get("embed_subtitles"),
        zero_merge=d.get("zero_merge"),
        ftp_options=dict(raw_ftp_opts) if isinstance(raw_ftp_opts, dict) else {},
        stop_live_requested=bool(d.get("stop_live_requested", False)),
        torrent_info_hash=str(d.get("torrent_info_hash") or ""),
        torrent_files=list(d.get("torrent_files") or []),
        torrent_trackers=list(d.get("torrent_trackers") or []),
        torrent_selected_files=list(d.get("torrent_selected_files") or []),
        speed=float(d.get("speed") or 0.0),
        peak_speed=float(d.get("peak_speed") or 0.0),
        eta=int(d.get("eta") or 0),
        error=str(d.get("error") or ""),
        failure_category=str(d.get("failure_category") or ""),
        retry_count=int(d.get("retry_count") or 0),
        expected_checksum=str(d.get("expected_checksum") or ""),
        accepts_ranges=bool(d.get("accepts_ranges", True)),
        referrer=str(d.get("referrer") or ""),
        headers=dict(raw_headers) if isinstance(raw_headers, dict) else {},
        created_at=float(d.get("created_at") or 0.0),
        started_at=d.get("started_at"),
        completed_at=d.get("completed_at"),
    )

    segments: list[DownloadSegment] = []
    for s in d.get("segments") or []:
        if not isinstance(s, dict):
            continue
        try:
            segments.append(
                DownloadSegment(
                    index=int(s["index"]),
                    start=int(s["start"]),
                    end=int(s["end"]),
                    downloaded=int(s.get("downloaded", 0)),
                    temp_path=str(s.get("temp_path", "")),
                    complete=bool(s.get("complete", False)),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            log.warning("Skipping malformed segment entry for task %s: %s", task.id, exc)
    task.segments = segments

    stream_segments: list[StreamSegment] = []
    for ss in d.get("stream_segments") or []:
        if not isinstance(ss, dict) or "url" not in ss:
            continue
        try:
            stream_segments.append(
                StreamSegment(
                    url=str(ss["url"]),
                    index=int(ss.get("index", 0)),
                    duration_sec=float(ss.get("duration_sec", 0.0) or 0.0),
                    temp_path=str(ss.get("temp_path", "")),
                    complete=bool(ss.get("complete", False)),
                    key_url=str(ss.get("key_url", "")),
                    key_iv=str(ss.get("key_iv", "")),
                    byterange_start=int(ss.get("byterange_start", 0) or 0),
                    byterange_length=int(ss.get("byterange_length", 0) or 0),
                    media_sequence=int(ss.get("media_sequence", 0) or 0),
                    init_url=str(ss.get("init_url", "")),
                    init_byterange_start=int(ss.get("init_byterange_start", 0) or 0),
                    init_byterange_length=int(ss.get("init_byterange_length", 0) or 0),
                )
            )
        except (TypeError, ValueError) as exc:
            log.warning("Skipping malformed stream segment for task %s: %s", task.id, exc)
    task.stream_segments = stream_segments
    return task


def serialize_queue_snapshot(
    queue_tasks: Iterable[DownloadTask],
    active_tasks: Iterable[DownloadTask],
    completed_tasks: Iterable[DownloadTask],
) -> dict[str, Any]:
    """Build a JSON-serializable, versioned snapshot dictionary."""
    return {
        "version": QUEUE_SCHEMA_VERSION,
        "queue": [task_to_dict(t) for t in queue_tasks],
        "active": [task_to_dict(t) for t in active_tasks],
        "completed": [task_to_dict(t) for t in completed_tasks],
    }


def deserialize_queue_snapshot(
    data: Any,
) -> tuple[list[DownloadTask], list[DownloadTask]]:
    """
    Validate and deserialize a v1/v2 queue snapshot into ``(queue_tasks, completed_tasks)``.

    Any interrupted ``active`` entries from a previous run are normalized to
    ``DownloadState.PAUSED`` and placed in ``queue_tasks``. Malformed entries are
    skipped with a warning rather than corrupting the entire queue load.
    """
    if not isinstance(data, dict):
        raise ValueError("Queue persistence root must be a JSON object")

    raw_version = data.get("version", 1)
    try:
        version = int(raw_version)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid queue schema version: {raw_version!r}") from exc
    if version < 1 or version > QUEUE_SCHEMA_VERSION:
        raise ValueError(f"Unsupported queue schema version: {version}")

    queue_tasks: list[DownloadTask] = []
    completed_tasks: list[DownloadTask] = []

    raw_queue = data.get("queue", [])
    if not isinstance(raw_queue, list):
        raise ValueError("'queue' field must be a list")
    for entry in raw_queue:
        try:
            queue_tasks.append(dict_to_task(entry))
        except Exception as exc:
            log.warning("Skipping malformed queued task entry: %s", exc)

    raw_active = data.get("active", [])
    if not isinstance(raw_active, list):
        raise ValueError("'active' field must be a list")
    for entry in raw_active:
        try:
            task = dict_to_task(entry)
            task.state = DownloadState.PAUSED
            queue_tasks.append(task)
        except Exception as exc:
            log.warning("Skipping malformed active task entry: %s", exc)

    raw_completed = data.get("completed", [])
    if not isinstance(raw_completed, list):
        raise ValueError("'completed' field must be a list")
    for entry in raw_completed:
        try:
            completed_tasks.append(dict_to_task(entry))
        except Exception as exc:
            log.warning("Skipping malformed completed task entry: %s", exc)

    return queue_tasks, completed_tasks


def _backup_path_for(target_path: Path) -> Path:
    return target_path.with_name(f"{target_path.name}.bak")


def atomic_write_json(target_path: Path, data: dict[str, Any]) -> None:
    """
    Atomically write JSON ``data`` to ``target_path`` with fsync and backup copy.

    Never truncates ``target_path`` in place if serialization, write, flush,
    fsync, or replace fails.
    """
    target_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=4)

    tmp_path = target_path.parent / f".{target_path.name}.{uuid.uuid4().hex}.tmp"
    bak_path = _backup_path_for(target_path)
    bak_tmp_path = target_path.parent / f".{bak_path.name}.{uuid.uuid4().hex}.tmp"

    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())

        if target_path.exists():
            try:
                existing = target_path.read_text(encoding="utf-8").strip()
                if existing:
                    json.loads(existing)
                    with open(bak_tmp_path, "w", encoding="utf-8") as bf:
                        bf.write(existing)
                        bf.flush()
                        os.fsync(bf.fileno())
                    os.replace(bak_tmp_path, bak_path)
            except Exception as exc:
                log.debug("Could not refresh queue backup %s: %s", bak_path, exc)
                try:
                    if bak_tmp_path.exists():
                        bak_tmp_path.unlink()
                except OSError:
                    pass

        os.replace(tmp_path, target_path)
    finally:
        for leftover in (tmp_path, bak_tmp_path):
            try:
                if leftover.exists():
                    leftover.unlink()
            except OSError:
                pass


def load_queue_snapshot_from_disk(
    config_path: Path,
) -> tuple[list[DownloadTask], list[DownloadTask]]:
    """Load queue snapshot from ``config_path``, falling back to ``.bak`` if corrupted."""
    candidates = [config_path, _backup_path_for(config_path)]
    for path in candidates:
        if not path.exists():
            continue
        try:
            content = path.read_text(encoding="utf-8").strip()
            if not content:
                log.debug("Queue file %s is empty, skipping", path)
                continue
            data = json.loads(content)
            return deserialize_queue_snapshot(data)
        except Exception as exc:
            log.warning("Failed to load queue from %s: %s", path, exc)
    return [], []


def save_queue(queue_manager) -> None:
    """Synchronous canonical queue save helper (delegating to atomic schema v2 writer)."""
    data = serialize_queue_snapshot(
        list(queue_manager._queue),
        list(queue_manager._active.values()),
        list(queue_manager._completed),
    )
    config_path = Path.home() / ".spider_manager" / "queue.json"
    atomic_write_json(config_path, data)


def load_queue(queue_manager) -> None:
    """Synchronous canonical queue load helper (delegating to validated v1/v2 loader)."""
    config_path = Path.home() / ".spider_manager" / "queue.json"
    loaded_queue, loaded_completed = load_queue_snapshot_from_disk(config_path)
    for task in loaded_queue:
        queue_manager._queue.append(task)
    for task in loaded_completed:
        queue_manager._completed.append(task)
