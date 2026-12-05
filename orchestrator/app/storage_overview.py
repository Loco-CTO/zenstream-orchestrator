"""Report indexed media, managed data, and filesystem capacity."""

import asyncio
import os
import shutil
import stat
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from app.artwork_variants import VARIANT_CACHE_DIRECTORY
from app.avatar import AVATAR_CACHE_DIRECTORY
from app.foreground import run_control
from app.library import LibraryStore
from app.logging_config import get_logger
from app.lumi_host import lumi_host
from app.offline_asset_queue import OfflineAssetQueue
from app.paths import transcode_directory
from app.trickplay import TrickplayStore
from pydantic import BaseModel, Field

StorageCategory = Literal[
    "media", "metadata", "artwork", "trickplay", "transcodes", "offline", "lumi"
]

logger = get_logger("storage")
MeasurementStatus = Literal["pending", "delayed", "ready", "failed"]

_CACHE_SECONDS = 600
_VOLUME_SECONDS = 60
_REFRESH_INTERVAL_SECONDS = 5
_DELAYED_SECONDS = 30
_MOUNT_POINT_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)


class StorageUsage(BaseModel):
    category: StorageCategory
    bytes: int
    unreadablePaths: int


class VolumeUsage(BaseModel):
    path: str
    freeBytes: int | None = None
    totalBytes: int | None = None


class CacheSnapshot(BaseModel):
    measuredAt: datetime
    categories: list[StorageUsage]


class StorageOverview(BaseModel):
    measuredAt: datetime
    totalBytes: int
    categories: list[StorageUsage]
    cacheMeasuredAt: datetime | None = None
    cacheStatus: MeasurementStatus = "pending"
    volumes: list[VolumeUsage] = Field(default_factory=list)
    volumeStatus: MeasurementStatus = "pending"


class _StorageWalk:
    def __init__(self):
        self.directories: set[Path] = set()
        self.root_files: set[Path] = set()
        self.hard_links: set[tuple[int, int]] = set()

    def file_size(self, info: os.stat_result) -> int:
        if info.st_nlink > 1 and info.st_ino:
            identity = (info.st_dev, info.st_ino)
            if identity in self.hard_links:
                return 0
            self.hard_links.add(identity)
        return info.st_size

    def measure(
        self,
        category: StorageCategory,
        paths: list[Path],
        *,
        required: tuple[Path, ...] = (),
    ) -> StorageUsage:
        usage = StorageUsage(category=category, bytes=0, unreadablePaths=0)
        pending = []
        for path in paths:
            try:
                root = path.resolve()
                info = root.stat()
            except FileNotFoundError:
                usage.unreadablePaths += int(path in required)
                continue
            except (OSError, RuntimeError, ValueError):
                usage.unreadablePaths += 1
                continue
            if stat.S_ISDIR(info.st_mode):
                pending.append(root)
            elif stat.S_ISREG(info.st_mode):
                if root not in self.root_files:
                    self.root_files.add(root)
                    usage.bytes += self.file_size(info)
            else:
                usage.unreadablePaths += 1

        while pending:
            directory = pending.pop()
            if directory in self.directories:
                continue
            self.directories.add(directory)
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        path = directory / entry.name
                        if path in self.root_files:
                            continue
                        try:
                            # Windows DirEntry.stat() omits file and link identities.
                            info = (
                                path.lstat()
                                if os.name == "nt"
                                else entry.stat(follow_symlinks=False)
                            )
                        except FileNotFoundError:
                            continue  # A cache or playback file can expire during the scan.
                        except OSError:
                            usage.unreadablePaths += 1
                            continue
                        if (
                            _MOUNT_POINT_TAG is not None
                            and getattr(info, "st_reparse_tag", None)
                            == _MOUNT_POINT_TAG
                        ):
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            pending.append(path)
                        elif stat.S_ISREG(info.st_mode):
                            usage.bytes += self.file_size(info)
            except FileNotFoundError:
                continue
            except OSError:
                usage.unreadablePaths += 1
        return usage


def _scan_caches(db) -> CacheSnapshot:
    database = Path(db.db_file)
    data = database.parent
    walk = _StorageWalk()
    metadata = walk.measure(
        "metadata",
        [
            database,
            database.with_name(f"{database.name}-wal"),
            database.with_name(f"{database.name}-shm"),
            database.with_name(f"{database.name}-journal"),
            *data.glob(f"{database.name}.pre-*"),
            data / "subtitle-cache",
        ],
        required=(database,),
    )
    managed = [
        metadata,
        walk.measure(
            "artwork",
            [
                data / "image-cache",
                data / VARIANT_CACHE_DIRECTORY,
                data / AVATAR_CACHE_DIRECTORY,
                data / "metadata-cache" / "images",
                data / "future-metadata-cache",
                data / "people-cache",
                data / "screen-extractor-cache",
            ],
        ),
        walk.measure("trickplay", [TrickplayStore(db).cache_root()]),
        walk.measure("transcodes", [transcode_directory()]),
        walk.measure("offline", [OfflineAssetQueue(db).cache_directory]),
        walk.measure("lumi", [lumi_host.data_directory / "models"]),
    ]
    return CacheSnapshot(measuredAt=datetime.now(UTC), categories=managed)


def _snapshot_path(database: Path) -> Path:
    return database.with_name(f"{database.name}.storage-usage.json")


def _read_snapshot(database: Path) -> CacheSnapshot | None:
    try:
        return CacheSnapshot.model_validate_json(_snapshot_path(database).read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("could not read cached storage measurement", exc_info=True)
        return None


def _measure_and_save_caches(db) -> CacheSnapshot:
    snapshot = _scan_caches(db)
    path = _snapshot_path(Path(db.db_file))
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
            temporary_path = Path(output.name)
            output.write(snapshot.model_dump_json().encode("utf-8"))
        temporary_path.replace(path)
    except OSError:
        logger.warning("could not save cached storage measurement", exc_info=True)
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                logger.warning(
                    "could not remove temporary storage measurement", exc_info=True
                )
    return snapshot


def _catalogue_storage(db) -> tuple[int, tuple[Path, ...]]:
    # Count each configured path once, including overlapping library roots.
    # Catalogue paths identify logical files, so hard-link aliases have separate sizes.
    directory = "l.directory"
    file_path = "f.relative_path"
    if os.name == "nt":
        directory = "lower(replace(l.directory, char(92), '/'))"
        file_path = "lower(replace(f.relative_path, char(92), '/'))"
    indexed_bytes = db.execute(f"""
        SELECT COALESCE(SUM(bytes), 0) FROM (
            SELECT MAX(f.size) AS bytes
            FROM media_files f
            JOIN library_entities e ON e.id = f.entity_id
            JOIN libraries l ON l.id = e.library_id
            WHERE l.type != 'collection' AND l.directory != ''
            GROUP BY rtrim({directory}, '/') || '/' || {file_path}
        )
    """)[0][0]
    libraries = db.execute(
        "SELECT DISTINCT directory FROM libraries WHERE type != 'collection' AND directory != ''"
    )
    roots = {Path(path) for (path,) in libraries}
    roots.update(
        (Path(db.db_file).parent, transcode_directory(), lumi_host.data_directory)
    )
    return indexed_bytes, tuple(sorted(roots))


def _measure_volume(path: Path) -> VolumeUsage:
    # UNC roots can be identified without consulting the share. For local paths
    # resolve mounted folders as well as drive roots.
    root = Path(path.anchor)
    try:
        if not (os.name == "nt" and path.drive.startswith("\\\\")):
            resolved = path.resolve()
            root = next(
                (
                    candidate
                    for candidate in (resolved, *resolved.parents)
                    if candidate.is_mount()
                ),
                Path(resolved.anchor),
            )
        usage = shutil.disk_usage(root)
    except (OSError, ValueError):
        return VolumeUsage(path=str(root or path))
    return VolumeUsage(path=str(root), freeBytes=usage.free, totalBytes=usage.total)


@dataclass
class _Refresh:
    name: str
    interval: int
    started: float = float("-inf")
    finished: float = float("-inf")
    task: asyncio.Task[None] | None = None
    failed: bool = False

    def update(
        self, force: bool, measure: Callable[[], Awaitable[None]]
    ) -> MeasurementStatus:
        now = time.monotonic()
        if self.task is not None and not self.task.done():
            return "delayed" if now - self.started >= _DELAYED_SECONDS else "pending"
        interval = _REFRESH_INTERVAL_SECONDS if force or self.failed else self.interval
        if now - self.finished >= interval:
            self.started = now
            self.task = asyncio.create_task(self._run(measure))
            return "pending"
        return "failed" if self.failed else "ready"

    async def _run(self, measure: Callable[[], Awaitable[None]]) -> None:
        try:
            await measure()
        except Exception:
            logger.exception("could not measure %s", self.name)
            self.failed = True
        else:
            self.failed = False
        finally:
            self.finished = time.monotonic()


@dataclass
class _StorageMeasurements:
    snapshot: CacheSnapshot | None = None
    volumes: dict[Path, VolumeUsage] = field(default_factory=dict)
    volume_paths: tuple[Path, ...] = ()
    cache_refresh: _Refresh = field(
        default_factory=lambda: _Refresh("managed storage", _CACHE_SECONDS)
    )
    volume_refresh: _Refresh = field(
        default_factory=lambda: _Refresh("disk capacity", _VOLUME_SECONDS)
    )

    async def measure_caches(self, db) -> None:
        self.snapshot = await asyncio.to_thread(_measure_and_save_caches, db)

    async def measure_volumes(self, paths: tuple[Path, ...]) -> None:
        self.volume_paths = paths
        self.volumes = {
            path: self.volumes[path] for path in paths if path in self.volumes
        }
        slots = asyncio.Semaphore(4)

        async def measure(path: Path) -> None:
            async with slots:
                self.volumes[path] = await asyncio.to_thread(_measure_volume, path)

        await asyncio.gather(*(measure(path) for path in paths))

    def volume_list(self, paths: tuple[Path, ...]) -> list[VolumeUsage]:
        by_root: dict[Path, VolumeUsage] = {}
        for path in paths:
            if volume := self.volumes.get(path):
                key = Path(volume.path)
                if key not in by_root or volume.freeBytes is not None:
                    by_root[key] = volume
        return [by_root[root] for root in sorted(by_root)]


_measurements: dict[Path, _StorageMeasurements] = {}


async def storage_overview(refresh: bool) -> StorageOverview:
    db = LibraryStore().db
    database = Path(db.db_file)
    indexed_bytes, paths = await run_control(_catalogue_storage, db)
    state = _measurements.get(database)
    if state is None:
        snapshot = await run_control(_read_snapshot, database)
        state = _measurements.setdefault(
            database, _StorageMeasurements(snapshot=snapshot)
        )
        if snapshot is not None and state.cache_refresh.task is None:
            age = max(0, (datetime.now(UTC) - snapshot.measuredAt).total_seconds())
            state.cache_refresh.finished = time.monotonic() - age
    cache_status = state.cache_refresh.update(refresh, lambda: state.measure_caches(db))
    volume_status = state.volume_refresh.update(
        refresh or paths != state.volume_paths, lambda: state.measure_volumes(paths)
    )
    snapshot = state.snapshot
    categories = [
        StorageUsage(category="media", bytes=indexed_bytes, unreadablePaths=0)
    ]
    if snapshot is not None:
        categories.extend(snapshot.categories)
    return StorageOverview(
        measuredAt=datetime.now(UTC),
        totalBytes=sum(entry.bytes for entry in categories),
        categories=categories,
        cacheMeasuredAt=snapshot.measuredAt if snapshot is not None else None,
        cacheStatus=cache_status,
        volumes=state.volume_list(paths),
        volumeStatus=volume_status,
    )
