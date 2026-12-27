"""Boundary cases observed after PR #105, exercised with real files and SQLite."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.application import scrape_job_service as jobs
from server.application.scraping.media_pipeline import ScraperMediaPipeline
from server.application.scraping.p115_storage_provider import P115StorageProvider
from server.common.path_security import PathSecurityError
from server.domain.artifacts.subtitle_service import SubtitleService
from server.infrastructure import file_journal as journal
from server.models.organize import OrganizeMode
from server.models.scrape_job import ScrapeJobCreate, ScrapeJobStatus
from server.models.scraper import ScrapeByIdRequest
from server.models.storage import StorageLocator
from server.tests.application.test_audit_remediation import audit_env  # noqa: F401
from server.tests.application.test_file_operation_recovery import running_job
from server.tests.application.test_recovery_regressions import bind_worker
from server.tests.application.test_scraper_service import FakeTMDB, _build_service, _patch_tail


def cloud(path, file_id, parent_id, *, directory=False):
    return StorageLocator(provider="115", path="/115网盘/" + path,
                          file_id=file_id, parent_id=parent_id, is_dir=directory)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [OrganizeMode.MOVE, OrganizeMode.SYMLINK])
async def test_preserve_subtitle_tracks(audit_env, mode):
    env = audit_env
    env.output.mkdir()
    video = env.output / "Episode.mkv"
    if mode == OrganizeMode.SYMLINK:
        video.symlink_to(env.source)
    else:
        video.write_bytes(b"video")
    source_subs = [env.source.with_suffix(ext) for ext in (".chs.srt", ".sc.srt")]
    for sub in source_subs:
        sub.write_text(sub.name)
    paths = ScraperMediaPipeline(None, SubtitleService(), None).process_subtitles(
        str(env.source), str(video), mode, "overwrite")
    assert len(set(paths)) == 2
    assert {Path(p).parent for p in paths} == {env.output}
    assert {Path(p).read_text() for p in paths} == {sub.name for sub in source_subs}
    assert all(Path(p).is_symlink() == (mode == OrganizeMode.SYMLINK) for p in paths)


@pytest.mark.asyncio
async def test_move_rejects_input_link(audit_env):
    env = audit_env
    link = env.source.with_name("episode.mkv")
    link.symlink_to(env.source)
    with pytest.raises(PathSecurityError, match="软链接"):
        await env.jobs.create_job(ScrapeJobCreate(file_path=str(link), output_dir=str(env.output), link_mode="move"))
    assert link.exists() and env.source.read_bytes() == b"original video"


@pytest.mark.asyncio
async def test_regular_move_rejects_replacement_during_lookup(audit_env, monkeypatch):
    env = audit_env
    service = _build_service(env.db, FakeTMDB())
    _patch_tail(monkeypatch, service)
    bind_worker(env, monkeypatch, service)
    original = service.scrape_by_id

    async def replace_during_lookup(request, **options):
        replacement = env.source.with_suffix(".part")
        replacement.write_bytes(b"next download")
        replacement.replace(env.source)
        return await original(request, **options)

    monkeypatch.setattr(service, "scrape_by_id", replace_during_lookup)
    job = await env.jobs.create_job(ScrapeJobCreate(file_path=str(env.source), output_dir=str(env.output),
        link_mode="move", correction_tmdb_id=123, correction_season=1, correction_episode=1))
    await jobs._execute_scrape_job(env.jobs, job.id)
    assert (await env.jobs.get_job(job.id)).status != ScrapeJobStatus.SUCCESS
    assert env.source.read_bytes() == b"next download"
    assert not list(env.output.rglob("*.mkv"))


@pytest.mark.asyncio
async def test_cloud_confirmed_restart_does_not_requeue(audit_env):
    env = audit_env
    job, record = await running_job(env)
    target = "/115网盘/剧集/Season 1/episode.mkv"
    token = journal.owner.set(job.id)
    try:
        journal.new_record("cloud", cloud_published=True, remote_path=target,
                           destination=target, details={"tmdb_id": 123})
    finally:
        journal.owner.reset(token)
    assert job.id not in await env.jobs.prepare_recovery()
    assert (await env.jobs.get_job(job.id)).status == ScrapeJobStatus.SUCCESS
    assert target in (await env.history.get_record(record.id)).folder_path
    assert not journal.read_records(job.id)


@pytest.mark.asyncio
async def test_cloud_parent_only_resolves_directory_and_rejects_numeric_error(audit_env, monkeypatch):
    env = audit_env
    service = _build_service(env.db, FakeTMDB())
    _patch_tail(monkeypatch, service)
    provider = P115StorageProvider(env.config)
    client = SimpleNamespace(fs_mkdir=AsyncMock(side_effect=[{"state": True, "cid": "71"}, {"state": True, "cid": "72"}]),
                             fs_move=AsyncMock(return_value={"state": 0}), fs_rename=AsyncMock())
    monkeypatch.setattr(provider, "_get_client", AsyncMock(return_value=(client, "web")))
    monkeypatch.setattr(service, "_get_storage_provider", lambda _: provider)
    source = cloud("in/source.mkv", "22", "20")
    dest = cloud("media/shows", None, "70", directory=True)
    resolve = AsyncMock(return_value="999")
    monkeypatch.setattr("server.domain.integration.p115_service.P115Service.resolve_directory_id_by_path", resolve)
    result = await service.scrape_by_id(ScrapeByIdRequest(file_path=source.path, file_locator=source,
        output_dir=dest.path, output_locator=dest, metadata_dir=str(env.metadata), tmdb_id=123,
        season=1, episode=1, link_mode="move"))
    resolve.assert_awaited_once_with(dest.path)
    assert client.fs_mkdir.await_args_list[0].kwargs["pid"] == "999"
    assert result.status.value == "move_failed" and not list(env.metadata.rglob("*.nfo"))


@pytest.mark.asyncio
async def test_copy_retries_naming_without_second_copy(audit_env, monkeypatch):
    provider = P115StorageProvider(audit_env.config)
    src = cloud("in/source.mkv", "22", "20")
    client = SimpleNamespace(fs_copy=AsyncMock(return_value={"state": True, "data": {"file_id": "200"}}),
                             fs_rename=AsyncMock(side_effect=[{"state": False}, {"state": True}]),
                             fs_files=AsyncMock(return_value={"state": True, "data": [{"fid": "200", "n": "source.mkv"}]}))
    monkeypatch.setattr(provider, "_get_client", AsyncMock(return_value=(client, "web")))
    with pytest.raises(ValueError, match="改名失败"):
        await provider.copy(src, "episode.mkv", "90")
    assert (await provider.copy(src, "episode.mkv", "90"))["file_id"] == "200"
    assert client.fs_copy.await_count == 1 and not journal.read_records()


@pytest.mark.asyncio
async def test_move_cancel_during_rename_restores_source(audit_env, monkeypatch):
    provider = P115StorageProvider(audit_env.config)
    entered = asyncio.Event()

    async def rename(*_, **options):
        entered.set()
        await asyncio.Event().wait()

    client = SimpleNamespace(fs_move=AsyncMock(return_value={"state": True}), fs_rename=rename,
        fs_files=AsyncMock(return_value={"state": True, "data": [{"fid": "22", "n": "source.mkv"}]}))
    monkeypatch.setattr(provider, "_get_client", AsyncMock(return_value=(client, "web")))
    task = asyncio.create_task(provider.rename(cloud("in/source.mkv", "22", "20"), "new.mkv", "90"))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [call.kwargs["pid"] for call in client.fs_move.await_args_list] == ["90", "20"]


@pytest.mark.asyncio
async def test_manual_missing_selection_does_not_discard_surviving_child(audit_env, monkeypatch):
    from server.application import manual_job_service as manual
    from server.models.file import ScannedFile
    from server.models.manual_job import ManualJobCreate, ManualJobAdvancedSettings

    env = audit_env
    missing = env.source.with_name("gone.mkv")
    missing.touch()
    picked = [ScannedFile(path=str(p), filename=p.name, size=p.stat().st_size, extension=p.suffix)
              for p in (missing, env.source)]
    monkeypatch.setattr(manual, "_ensure_worker", lambda: None)
    monkeypatch.setattr(manual, "_job_queue", asyncio.Queue())
    service = manual.ManualJobService(env.db)
    job = await service.create_job(ManualJobCreate(scan_path=str(env.source.parent), target_folder=str(env.output),
        selected_files=picked, advanced_settings=ManualJobAdvancedSettings(use_global_organize=False, file_size_filter=0)))
    missing.unlink()
    await manual._execute_job(service, job.id)
    row = await service.get_job(job.id)
    children, _ = await env.jobs.list_jobs(source_id=job.id)
    assert [child.file_path for child in children] == [str(env.source)]
    assert (row.total_count, row.error_count, row.dispatched_count) == (2, 1, 2)


@pytest.mark.asyncio
async def test_single_cloud_file_dispatch_preserves_id_and_filter_size(audit_env, monkeypatch):
    from server.application import manual_job_service as manual
    from server.domain.media.file_service import FileService
    from server.models.manual_job import ManualJobCreate, ManualJobAdvancedSettings

    env = audit_env
    src = cloud("in/file.mkv", "22", "20")
    dest = cloud("library", "70", "0", directory=True)
    monkeypatch.setattr(manual, "_ensure_worker", lambda: None)
    monkeypatch.setattr(manual, "_job_queue", asyncio.Queue())
    browse = AsyncMock(return_value={"total": 1, "entries": [{
        "path": src.path, "name": "file.mkv", "size": 4 * 1024 * 1024,
        "is_dir": False, "file_id": "22", "parent_id": "20"}]})
    monkeypatch.setattr(FileService, "_get_115_service", lambda _: SimpleNamespace(browse=browse))
    service = manual.ManualJobService(env.db)
    job = await service.create_job(ManualJobCreate(scan_path=src.path, scan_locator=src,
        target_folder=dest.path, target_locator=dest,
        advanced_settings=ManualJobAdvancedSettings(use_global_organize=False, file_size_filter=1)))
    await manual._execute_job(service, job.id)
    children, _ = await env.jobs.list_jobs(source_id=job.id)
    assert [child.file_locator.file_id for child in children] == ["22"]
    assert browse.await_args.kwargs["file_id"] == "20"


@pytest.mark.asyncio
async def test_deleting_batch_removes_its_orphan_registrations(audit_env, monkeypatch):
    from server.tests.application.test_manual_job_progress import batch, child, outcome
    from server.models.history import TaskStatus
    from server.models.scraped_file import ScrapedFileCreate

    env = audit_env
    service, parent = await batch(env, monkeypatch)
    job = await child(env, parent)
    record = await outcome(env, parent, job, TaskStatus.SUCCESS)
    await env.jobs.update_job(job.id, status=ScrapeJobStatus.SUCCESS)
    target = env.source.with_name("library.mkv")
    target.touch()
    await env.scraped.add_record(ScrapedFileCreate(source_path=str(env.source), target_path=str(target),
        file_size=0, history_record_id=record.id))
    await service.refresh_progress(parent.id)
    assert await service.delete_jobs([parent.id]) == 1
    assert not await env.scraped.list_by_history_record(record.id)
    assert target.exists() and env.source.is_file()


@pytest.mark.asyncio
async def test_multilibrary_conflict_reads_episode_pages(audit_env, monkeypatch):
    from contextlib import asynccontextmanager
    from server.domain.integration.emby_service import EmbyService
    from server.models.emby import ConflictCheckRequest, EmbyConfig

    service = EmbyService(audit_env.config)
    config = EmbyConfig(enabled=True, check_before_scrape=True, api_key="test", server_url="http://localhost",
                        library_ids=["a", "b"])
    monkeypatch.setattr(service, "get_config", AsyncMock(return_value=config))
    async def request(url, params):
        parent = params["ParentId"]
        if parent in config.library_ids:
            data = {"Items": [{"Id": "s" + parent, "Name": "Show", "ProviderIds": {"Tmdb": "123"}}]}
        elif parent == "sa":
            data = {"Items": []}
        else:
            number = 2 if params.get("StartIndex") else 1
            data = {"Items": [{"Id": f"e{number}", "Name": "ep", "ParentIndexNumber": 1,
                               "IndexNumber": number}], "TotalRecordCount": 2}
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: data)

    @asynccontextmanager
    async def client(_):
        yield SimpleNamespace(get=request)

    monkeypatch.setattr(service, "_get_client", client)
    result = await service.check_conflict(ConflictCheckRequest(tmdb_id=123, series_name="Show", season=1, episode=2))
    assert result.existing_episode.id == "e2" and result.existing_series.id == "sb"


@pytest.mark.asyncio
async def test_event_baseline_covers_same_second_pages(monkeypatch):
    from server.application.watcher_service import P115EventStrategy
    from server.models.watcher import WatchedFolder

    folder = WatchedFolder(id="f", provider="115", path="/115网盘/in", mode="event", file_id="20")
    watcher = P115EventStrategy(folder, lambda *_: None)
    first = {"update_time": 10, "items": [{"file_id": 1}]}
    second = {"update_time": 10, "items": [{"file_id": 2}]}
    client = SimpleNamespace(life_list=AsyncMock(side_effect=[
        {"state": True, "data": {"list": [first], "last_data": "next"}},
        {"state": True, "data": {"list": [second, {"update_time": 8}], "last_data": "older"}},
    ]))
    monkeypatch.setattr(watcher, "_get_client", AsyncMock(return_value=client))
    monkeypatch.setattr(watcher, "_collect_dir_ids", AsyncMock())
    await watcher._init()
    assert watcher._boundary_events == {watcher._event_key(first), watcher._event_key(second)}
    assert client.life_list.await_count == 2


@pytest.mark.asyncio
async def test_concurrent_disable_and_rename_preserve_schedule(audit_env, monkeypatch):
    from server.application.scheduler_service import SchedulerService
    from server.models.scheduler import ScheduledTaskCreate, ScheduledTaskUpdate

    service = SchedulerService(audit_env.db)
    job = await service.create_task(ScheduledTaskCreate(name="old", folder_path=str(audit_env.source.parent), cron_expression="0 0 * * *"))
    write = service._repo.update_task
    entered, proceed = asyncio.Event(), asyncio.Event()

    async def interleave(**kwargs):
        if kwargs["name"] == "new":
            entered.set()
            await proceed.wait()
        return await write(**kwargs)

    monkeypatch.setattr(service._repo, "update_task", interleave)
    rename = asyncio.create_task(service.update_task(job.id, ScheduledTaskUpdate(name="new")))
    await asyncio.wait_for(entered.wait(), 2)
    await service.update_task(job.id, ScheduledTaskUpdate(enabled=False))
    proceed.set()
    result = await rename
    assert result.name == "new" and result.enabled is False and result.next_run is None
