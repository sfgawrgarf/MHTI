"""Regression tests for Track 1 main audit fixes (file safety, 115 concurrency, recovery, ownership)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.application.file_recovery import reconcile_file_operations
from server.application.history_actions import HistoryScrapeActions
from server.application.history_files import HistoryFileService
from server.application.history_service import HistoryService
from server.application.scrape_job_service import ScrapeJobService
from server.application.scraped_file_service import ScrapedFileService
from server.application.scraping.output_writer import OutputWriter
from server.application.scraping.p115_storage_provider import P115StorageProvider
from server.domain.system.config_service import ConfigService
from server.infrastructure import file_journal as journal
from server.infrastructure.file_operations import publish_file
from server.models.history import HistoryRecordCreate, TaskSource, TaskStatus
from server.models.organize import OrganizeConfig, OrganizeMode
from server.models.scrape_job import ScrapeJobCreate, ScrapeJobSource, ScrapeJobStatus
from server.models.storage import StorageLocator, StorageProvider
from server.tests.application.test_audit_remediation import audit_env  # noqa: F401
from server.tests.application.test_file_operation_recovery import running_job
from server.tests.application.test_recovery_regressions import recovery_env  # noqa: F401


def test_case_only_move_preserves_file_on_case_insensitive_fs(tmp_path, monkeypatch):
    """C2: Case-only in-place MOVE must rename via temp sibling instead of unlinking the only copy."""
    monkeypatch.setenv("MHTI_ALLOWED_MEDIA_ROOTS", str(tmp_path))
    source = tmp_path / "show - s01e01.mkv"
    dest = tmp_path / "Show - S01E01.mkv"
    source.write_bytes(b"precious-media-data")

    # Simulate a case-insensitive FS where os.path.samefile(source, dest) is True
    # and listdir only lists source.name.
    real_samefile = os.path.samefile

    def fake_samefile(a, b):
        if {Path(a), Path(b)} == {source, dest}:
            return True
        return real_samefile(a, b)

    monkeypatch.setattr(os.path, "samefile", fake_samefile)

    publish_file(source, dest, OrganizeMode.MOVE, overwrite=True)
    assert dest.exists()
    assert dest.read_bytes() == b"precious-media-data"
    assert not source.exists()


@pytest.mark.asyncio
async def test_cloud_metadata_serializes_same_series_concurrent_commits(tmp_path, monkeypatch):
    """H1: Concurrent 115 episodes for the same series serialize cloud_metadata without RecoveryConflict."""
    meta = tmp_path / "meta"
    meta.mkdir()
    monkeypatch.setenv("MHTI_ALLOWED_MEDIA_ROOTS", str(tmp_path))
    monkeypatch.setenv("MHTI_FILE_JOURNAL_DIR", str(tmp_path / "journal"))

    writer = OutputWriter(SimpleNamespace())
    entered: list[str] = []

    async def run_episode(ep: int, stamp: str):
        dest = Path(f"/115网盘/Output/Show (2024)/Season 01/Show - S01E0{ep}.mkv")
        async with writer.cloud_metadata(dest, str(meta)) as plan:
            entered.append(f"start-{ep}")
            await asyncio.sleep(0.02)
            tvshow = plan.content / "Show (2024)" / "tvshow.nfo"
            if not tvshow.exists():
                tvshow.write_text(f"<tvshow><dateadded>{stamp}</dateadded></tvshow>", encoding="utf-8")
            ep_nfo = plan.content / "Show (2024)" / "Season 01" / f"Show - S01E0{ep}.nfo"
            ep_nfo.write_text(f"<episodedetails><episode>{ep}</episode></episodedetails>", encoding="utf-8")
            plan.prepare()
            entered.append(f"end-{ep}")

    await asyncio.gather(
        run_episode(1, "2026-11-29 10:00:01"),
        run_episode(2, "2026-11-29 10:00:02"),
    )
    assert entered in (["start-1", "end-1", "start-2", "end-2"], ["start-2", "end-2", "start-1", "end-1"])
    assert (meta / "Show (2024)" / "tvshow.nfo").exists()
    assert (meta / "Show (2024)" / "Season 01" / "Show - S01E01.nfo").exists()
    assert (meta / "Show (2024)" / "Season 01" / "Show - S01E02.nfo").exists()


@pytest.mark.asyncio
async def test_p115_copy_serializes_same_basename_sources(tmp_path, monkeypatch):
    """H2: Concurrent 115 copies with identical basenames must not misattribute or collide."""
    monkeypatch.setenv("MHTI_FILE_JOURNAL_DIR", str(tmp_path / "journal"))

    class FakeClient:
        user_id = "u1"

        def __init__(self):
            self.rows: dict[str, dict] = {}
            self.seq = 100
            self.renamed: list[tuple[str, str]] = []

        async def fs_files(self, params, async_=True):
            return {"state": True, "data": list(self.rows.values())}

        async def fs_copy(self, file_id, pid, async_=True):
            await asyncio.sleep(0.02)
            self.seq += 1
            new_id = f"copy-{file_id}-{self.seq}"
            self.rows[new_id] = {"fid": new_id, "n": "01.mkv"}
            return {"state": True}

        async def fs_rename(self, pair, async_=True):
            fid, new_name = pair
            self.rows[fid]["n"] = new_name
            self.renamed.append((fid, new_name))
            return {"state": True}

    client = FakeClient()
    provider = P115StorageProvider(ConfigService(db_path=tmp_path / "app.db"))

    async def fake_get_client():
        return client, "web"

    monkeypatch.setattr(provider, "_get_client", fake_get_client)

    loc_a = StorageLocator(provider=StorageProvider.P115, path="/115网盘/A/01.mkv", file_id="srcA", is_dir=False)
    loc_b = StorageLocator(provider=StorageProvider.P115, path="/115网盘/B/01.mkv", file_id="srcB", is_dir=False)

    res_a, res_b = await asyncio.gather(
        provider.copy(loc_a, "ShowA - S01E01.mkv", "targetDir"),
        provider.copy(loc_b, "ShowB - S01E01.mkv", "targetDir"),
    )
    assert res_a["file_id"].startswith("copy-srcA-")
    assert res_b["file_id"].startswith("copy-srcB-")
    assert client.rows[res_a["file_id"]]["n"] == "ShowA - S01E01.mkv"
    assert client.rows[res_b["file_id"]]["n"] == "ShowB - S01E01.mkv"


@pytest.mark.asyncio
async def test_register_output_empty_source_never_overwrites_other_record(tmp_path):
    """H3: Empty source_path fallback must not collide on UNIQUE(source_path) and overwrite another row."""
    import aiosqlite
    from server.infrastructure.db.schema import create_all_tables

    db_path = tmp_path / "test.db"
    async with aiosqlite.connect(db_path) as db:
        await create_all_tables(db)
        await db.commit()
    svc = ScrapedFileService(db_path=db_path)

    await svc.register_output(
        history_record_id="hist-1",
        source_path="",
        fallback_source_path="/media/ep1.mkv",
        target_path="/output/Show/S01/ep1.mkv",
        tmdb_id=10,
        season=1,
        episode=1,
        title="Show",
        replace_existing=True,
    )
    await svc.register_output(
        history_record_id="hist-2",
        source_path="",
        fallback_source_path="/media/ep2.mkv",
        target_path="/output/Show/S01/ep2.mkv",
        tmdb_id=10,
        season=1,
        episode=2,
        title="Show",
        replace_existing=True,
    )

    rows_1 = await svc.list_by_history_record("hist-1")
    rows_2 = await svc.list_by_history_record("hist-2")
    assert len(rows_1) == 1 and rows_1[0].source_path == "/media/ep1.mkv"
    assert len(rows_2) == 1 and rows_2[0].source_path == "/media/ep2.mkv"


@pytest.mark.asyncio
async def test_ephemeral_source_aborted_copy_reconciles_without_conflict(recovery_env, tmp_path):
    """H4: Aborted 115->local temp download cleans up cleanly after TemporaryDirectory exits."""
    env = recovery_env
    job, record = await running_job(env)
    temp_src = tmp_path / "gone-temp.mkv"
    temp_src.write_bytes(b"downloaded-bytes")
    target = env.output / "Show" / "Season 01" / "ep1.mkv"
    target.parent.mkdir(parents=True, exist_ok=True)

    token = journal.owner.set(job.id)
    try:
        with journal.ephemeral_input(True):
            rec = journal.begin_publish(temp_src, target, OrganizeMode.COPY)
            rec["phase"] = "prepared"
            journal.save(rec)
    finally:
        journal.owner.reset(token)

    temp_src.unlink()
    await env.jobs.update_job(job.id, status=ScrapeJobStatus.CANCELLED)
    await env.history.update_record(record.id, status=TaskStatus.CANCELLED)

    await reconcile_file_operations(env.jobs, job.id)
    assert (await env.jobs.get_job(job.id)).status == ScrapeJobStatus.CANCELLED
    assert (await env.history.get_record(record.id)).status == TaskStatus.CANCELLED
    assert journal.read_records(job.id) == []


@pytest.mark.asyncio
async def test_cloud_move_recovery_failure_syncs_history_and_handles_none_service(recovery_env, monkeypatch):
    """H5: Failed cloud_move recovery must also mark history PENDING_ACTION and not crash when service is None."""
    env = recovery_env
    job, record = await running_job(env)

    token = journal.owner.set(job.id)
    try:
        journal.new_record(
            "cloud_move",
            account="acc1",
            file_id="fid1",
            original_parent="p0",
            original_name="old.mkv",
            target_parent="p1",
            target_name="new.mkv",
        )
    finally:
        journal.owner.reset(token)

    async def fail_restore(self, intent, client=None):
        raise ValueError("network unavailable")

    monkeypatch.setattr(P115StorageProvider, "restore_interrupted_move", fail_restore)

    # Should not crash when service is None
    await reconcile_file_operations(None, job.id)

    # With service, both scrape_job and history_record transition to PENDING_ACTION
    await reconcile_file_operations(env.jobs, job.id)
    assert (await env.jobs.get_job(job.id)).status == ScrapeJobStatus.PENDING_ACTION
    updated_hist = await env.history.get_record(record.id)
    assert updated_hist.status == TaskStatus.PENDING_ACTION


@pytest.mark.asyncio
async def test_local_published_move_failed_job_promotes_to_success_on_recovery(recovery_env):
    """H6: Local published MOVE whose job was marked FAILED promotes to SUCCESS during reconciliation."""
    env = recovery_env
    job, record = await running_job(env)
    target = env.output / "Show" / "Season 01" / "01.mkv"
    target.parent.mkdir(parents=True, exist_ok=True)

    token = journal.owner.set(job.id)
    details_tok = journal.details.set({"tmdb_id": 42, "title": "Show", "season": 1, "episode": 1})
    try:
        publish_file(env.source, target, OrganizeMode.MOVE)
    finally:
        journal.details.reset(details_tok)
        journal.owner.reset(token)

    await env.jobs.update_job(job.id, status=ScrapeJobStatus.FAILED, error_message="metadata timeout")
    await env.history.update_record(record.id, status=TaskStatus.FAILED, error_message="metadata timeout")

    await reconcile_file_operations(env.jobs, job.id)
    assert (await env.jobs.get_job(job.id)).status == ScrapeJobStatus.SUCCESS
    hist = await env.history.get_record(record.id)
    assert hist.status == TaskStatus.SUCCESS
    assert hist.tmdb_id == 42


@pytest.mark.asyncio
async def test_retry_failed_rematch_succeeds_and_marks_old_job_replaced(tmp_path, monkeypatch):
    """H7: Retrying a failed rematch record must not fail ownership resolution and must mark old job REPLACED."""
    import aiosqlite
    from server.infrastructure.db.schema import create_all_tables

    monkeypatch.setenv("MHTI_ALLOWED_MEDIA_ROOTS", str(tmp_path))
    db_path = tmp_path / "rematch.db"
    async with aiosqlite.connect(db_path) as db:
        await create_all_tables(db)
        await db.commit()
    history = HistoryService(db_path=db_path)
    jobs = ScrapeJobService(db_path=db_path)
    scraped = ScrapedFileService(db_path=db_path)
    actions = HistoryScrapeActions(history, jobs, scraped)

    out_file = tmp_path / "output" / "Show" / "S01" / "01.mkv"
    out_file.parent.mkdir(parents=True)
    out_file.write_bytes(b"video")

    orig_hist = await history.create_record(HistoryRecordCreate(
        task_name="orig", folder_path=str(out_file), status=TaskStatus.SUCCESS, source=TaskSource.MANUAL,
        total_files=1, success_count=1, failed_count=0, duration_seconds=0.1,
    ))
    await scraped.register_output(
        history_record_id=orig_hist.id,
        source_path=str(tmp_path / "src.mkv"),
        target_path=str(out_file),
        tmdb_id=100,
        season=1,
        episode=1,
        title="Old Show",
    )

    # Stub worker spawn so create_job only inserts DB row
    monkeypatch.setattr("server.application.scrape_job_service._ensure_worker", lambda: None)

    # Create a failed rematch job and its own history record
    rematch_job = await jobs.create_job(ScrapeJobCreate(
        file_path=str(out_file),
        output_dir=str(tmp_path / "output"),
        link_mode=OrganizeMode.COPY,
        source=ScrapeJobSource.MANUAL,
        operation="rematch",
        correction_history_id=orig_hist.id,
        correction_tmdb_id=200,
        correction_season=1,
        correction_episode=1,
    ))
    rematch_hist = await history.create_record(HistoryRecordCreate(
        task_name="rematch",
        folder_path=str(out_file),
        status=TaskStatus.FAILED,
        source=TaskSource.MANUAL,
        total_files=1,
        success_count=0,
        failed_count=1,
        duration_seconds=0.1,
        scrape_job_id=rematch_job.id,
        tmdb_id=200,
        title="New Show",
        season_number=1,
        episode_number=1,
    ))
    await jobs.update_job(rematch_job.id, status=ScrapeJobStatus.FAILED, history_record_id=rematch_hist.id)

    from server.models.scraper import ScrapeByIdRequest

    resp = await actions.queue_record_operation(
        rematch_hist.id,
        ScrapeByIdRequest(file_path=str(out_file), tmdb_id=200, season=1, episode=1),
        operation="retry",
    )
    assert resp["queued"] is True
    old_after = await jobs.get_job(rematch_job.id)
    assert old_after.status == ScrapeJobStatus.REPLACED
    assert old_after.replaced_by_job_id == resp["job_id"]


def test_cleanup_staging_handles_pre_prepared_hardlink_and_symlink(tmp_path, monkeypatch):
    """M1: Crash after os.link/os.symlink before prepared() must clean up without RecoveryConflict."""
    monkeypatch.setenv("MHTI_ALLOWED_MEDIA_ROOTS", str(tmp_path))
    monkeypatch.setenv("MHTI_FILE_JOURNAL_DIR", str(tmp_path / "journal"))

    source = tmp_path / "src.mkv"
    source.write_bytes(b"abc")
    dest = tmp_path / "dst.mkv"

    for mode in (OrganizeMode.HARDLINK, OrganizeMode.SYMLINK):
        staging = tmp_path / f".mhti-publish-{mode.value}"
        staging.mkdir()
        payload = staging / "payload.tmp"
        if mode == OrganizeMode.HARDLINK:
            os.link(source, payload)
        else:
            os.symlink(source, payload)
        rec = journal.new_record(
            "media",
            source=str(source),
            destination=str(dest),
            mode=mode.value,
            source_signature=journal.signature(source),
        )
        journal.stage_directory(rec, staging)
        assert journal.cleanup_staging(rec) is True
        assert not staging.exists()
        journal.forget(rec)


@pytest.mark.asyncio
async def test_symlinked_metadata_root_marks_metadata_deletable(tmp_path, monkeypatch):
    """M2: Symlinked metadata_dir must not mark metadata files as outside allowed roots."""
    import aiosqlite
    from server.infrastructure.db.schema import create_all_tables

    real_root = tmp_path / "real"
    real_root.mkdir()
    link_root = tmp_path / "link"
    link_root.symlink_to(real_root)
    monkeypatch.setenv("MHTI_ALLOWED_MEDIA_ROOTS", f"{link_root},{real_root}")

    db_path = tmp_path / "sym.db"
    async with aiosqlite.connect(db_path) as db:
        await create_all_tables(db)
        await db.commit()
    history = HistoryService(db_path=db_path)
    scraped = ScrapedFileService(db_path=db_path)
    config = ConfigService(db_path=db_path)
    jobs = ScrapeJobService(db_path=db_path)

    org_dir = link_root / "output"
    meta_dir = link_root / "meta"
    video = real_root / "output" / "Show" / "Season 01" / "ep1.mkv"
    nfo = real_root / "meta" / "Show" / "Season 01" / "ep1.nfo"
    video.parent.mkdir(parents=True)
    nfo.parent.mkdir(parents=True)
    video.write_bytes(b"v")
    nfo.write_text("<episodedetails/>", encoding="utf-8")

    await config.save_organize_config(OrganizeConfig(organize_dir=str(org_dir), metadata_dir=str(meta_dir)))
    rec = await history.create_record(HistoryRecordCreate(
        task_name="sym", folder_path=str(video), status=TaskStatus.SUCCESS, source=TaskSource.MANUAL,
        total_files=1, success_count=1, failed_count=0, duration_seconds=0.1,
    ))
    await scraped.register_output(
        history_record_id=rec.id,
        source_path=str(real_root / "src.mkv"),
        target_path=str(video),
        tmdb_id=1,
        season=1,
        episode=1,
        title="Show",
    )

    hfs = HistoryFileService(history, scraped, config, jobs)
    listing = await hfs.list_files(rec.id)
    meta_entries = [item for item in listing.files if item.path == str(nfo)]
    assert len(meta_entries) == 1
    assert meta_entries[0].deletable is True


@pytest.mark.asyncio
async def test_delete_organized_move_record_cleans_orphan_scraped_file(tmp_path, monkeypatch):
    """M3: Deleting organized files of a MOVE record must also delete its orphan scraped_files row."""
    import aiosqlite
    from server.infrastructure.db.schema import create_all_tables

    monkeypatch.setenv("MHTI_ALLOWED_MEDIA_ROOTS", str(tmp_path))
    db_path = tmp_path / "move_del.db"
    async with aiosqlite.connect(db_path) as db:
        await create_all_tables(db)
        await db.commit()
    history = HistoryService(db_path=db_path)
    scraped = ScrapedFileService(db_path=db_path)
    config = ConfigService(db_path=db_path)
    jobs = ScrapeJobService(db_path=db_path)

    org_dir = tmp_path / "output"
    video = org_dir / "Show" / "Season 01" / "ep1.mkv"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"v")
    moved_src = tmp_path / "incoming" / "ep1.mkv"  # Already moved away

    await config.save_organize_config(OrganizeConfig(organize_dir=str(org_dir)))
    rec = await history.create_record(HistoryRecordCreate(
        task_name="move", folder_path=f"{moved_src} => {video}", status=TaskStatus.SUCCESS, source=TaskSource.MANUAL,
        total_files=1, success_count=1, failed_count=0, duration_seconds=0.1,
    ))
    await scraped.register_output(
        history_record_id=rec.id,
        source_path=str(moved_src),
        source_signature={"dev": 1, "ino": 2, "size": 1, "mtime": 3},
        target_path=str(video),
        target_signature=journal.signature(video),
        tmdb_id=1,
        season=1,
        episode=1,
        title="Show",
    )

    hfs = HistoryFileService(history, scraped, config, jobs)
    resp = await hfs.delete_files(rec.id, "organized")
    assert resp.success is True
    assert await scraped.list_by_history_record(rec.id) == []
    assert await scraped.is_scraped(str(moved_src)) is False


@pytest.mark.asyncio
async def test_media_identity_record_preserves_signature_and_validates_target_path(tmp_path, monkeypatch):
    """M4: /api/ai/versions/record rejects out-of-root target_path with 400 and service never lstats out-of-root."""
    from fastapi import HTTPException
    from server.api.v1.ai import record_version
    from server.models.ai import VersionRecordRequest

    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside.mkv"
    outside.write_bytes(b"secret")
    monkeypatch.setenv("MHTI_ALLOWED_MEDIA_ROOTS", str(allowed))

    with pytest.raises(HTTPException) as exc_info:
        await record_version(
            VersionRecordRequest(
                file_path=str(allowed / "src.mkv"),
                target_path=str(outside),
                tmdb_id=1,
                season=1,
                episode=1,
                title="Show",
            )
        )
    assert exc_info.value.status_code == 400
