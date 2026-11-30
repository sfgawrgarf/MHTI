"""Reserve one local output name through metadata preparation and publication."""

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from weakref import WeakKeyDictionary

from server.application.file_io import run_file_io

_states = WeakKeyDictionary()


def _loop_state():
    loop = asyncio.get_running_loop()
    return _states.setdefault(loop, {'lock': asyncio.Lock(), 'paths': set(), 'series': {}})


def _is_same_source_destination(path: Path, source_path: Path) -> bool:
    if path == source_path:
        return True
    try:
        resolved_source = Path(os.path.realpath(source_path))
        if path == resolved_source:
            return True
        if os.path.samefile(path.parent, resolved_source.parent) and os.path.samefile(path, resolved_source):
            # Same file on case-insensitive FS (case-only rename) or symlinked root
            if path.name == resolved_source.name:
                return True
            if path.name.lower() == resolved_source.name.lower():
                return path.name not in os.listdir(resolved_source.parent)
    except OSError:
        pass
    return False


@asynccontextmanager
async def series_metadata_lock(key: str):
    """Serialize concurrent metadata writes for the same series directory."""
    state = _loop_state()
    entry = None
    series_lock = None
    acquired = False
    try:
        async with state['lock']:
            entry = state['series'].setdefault(key, [asyncio.Lock(), 0])
            entry[1] += 1
            series_lock = entry[0]
        await series_lock.acquire()
        acquired = True
        yield
    finally:
        if acquired:
            series_lock.release()
        if entry is not None:
            entry[1] -= 1
            if entry[1] == 0:
                state['series'].pop(key, None)


@asynccontextmanager
async def reserve_destination(rename_service, request, *, metadata_dir=None, **options):
    state = _loop_state()
    path = None
    series_lock = None
    entry = None
    key = None
    acquired = False
    try:
        async with state['lock']:
            path = Path(await run_file_io(rename_service.resolve_destination_path, request, **options))
            if path in state['paths']:
                if request.conflict_action != 'rename':
                    raise FileExistsError(str(path))
                original = path
                counter = 1
                while path in state['paths'] or path.exists() or path.is_symlink():
                    path = original.with_name(f'{original.stem} ({counter}){original.suffix}')
                    counter += 1
            same_entry = await run_file_io(_is_same_source_destination, path, Path(request.source_path))
            if (path.exists() or path.is_symlink()) and not same_entry and request.conflict_action != 'overwrite':
                raise FileExistsError(str(path))
            state['paths'].add(path)
            key = str((Path(metadata_dir) / path.parent.parent.name) if metadata_dir else path.parent.parent)
            entry = state['series'].setdefault(key, [asyncio.Lock(), 0])
            entry[1] += 1
            series_lock = entry[0]
        await series_lock.acquire()
        acquired = True
        await run_file_io(path.parent.mkdir, parents=True, exist_ok=True)
        yield path
    finally:
        if acquired:
            series_lock.release()
        if path is not None and series_lock is not None:
            state['paths'].discard(path)
            entry[1] -= 1
            if entry[1] == 0:
                state['series'].pop(key, None)
