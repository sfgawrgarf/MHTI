"""Regression tests for Track 3 main audit fixes (sandbox escape, template DoS, ReDoS, proxy, NFO, TMDB, 115, Emby)."""

from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from server.api.v1.config import _proxy_from_request
from server.common.credential_scope import same_credential_scope
from server.domain.artifacts.nfo_service import NFOService
from server.domain.artifacts.rename_service import RenameService
from server.domain.integration.emby_service import EmbyService
from server.domain.integration.p115_service import P115Service
from server.domain.media.file_service import FileService
from server.domain.metadata.tmdb_service import TMDBError, TMDBService
from server.domain.parsing.parser_service import ParserService
from server.domain.system.config_service import ConfigService
from server.domain.system.template_service import TemplateService
from server.models.ai import AIConfigUpdate
from server.models.config import ProxyConfig, ProxyConfigRequest, ProxyType
from server.models.emby import EmbyConfigRequest
from server.models.nfo import EpisodeNFO, TVShowNFO
from server.models.parser import ParseRequest
from server.models.rename import RenameRequest
from server.models.storage import is_p115_virtual_path


def test_p115_virtual_path_rejects_traversal_and_rename_blocks_115_dest(tmp_path, monkeypatch):
    """C1: /115网盘/.. traversal is rejected and execute_rename never writes to 115 virtual dest."""
    assert is_p115_virtual_path("/115网盘/Movies") is True
    assert is_p115_virtual_path("/115网盘/../../etc/passwd") is False
    assert is_p115_virtual_path("/115网盘/a\\b") is False
    assert is_p115_virtual_path("/115网盘/a\x00b") is False

    monkeypatch.setenv("MHTI_ALLOWED_MEDIA_ROOTS", str(tmp_path))
    src = tmp_path / "ep1.mkv"
    src.write_bytes(b"video")

    svc = RenameService(template_service=TemplateService(db_path=tmp_path / "t.db"))
    res = svc.execute_rename(
        RenameRequest(
            source_path=str(src),
            title="Show",
            season=1,
            episode=1,
            output_dir="/115网盘/Output",
        )
    )
    assert res.success is False
    assert "115" in (res.error or "")


def test_template_service_blocks_format_injection_dos_and_handles_missing_year(tmp_path):
    """H13: TemplateService blocks attribute/index/conversion/width DoS and formats {year:04d} with empty year."""
    svc = TemplateService(db_path=tmp_path / "t.db")

    for bad in (
        "{title.__class__}",
        "{title[0]}",
        "{title!r}",
        "{title:1000000000}",
        "{season:01000000000d}",
        "{title.nonexistent}",
        "{title[a]}",
        "{}",
        "{0}",
    ):
        result = svc.validate_template(bad)
        assert result.valid is False, f"Expected invalid template: {bad}"

    # Valid {year:04d} must not crash when year is missing ("")
    assert svc.validate_template("{title} ({year:04d})").valid is True
    formatted = svc.format_filename("{title} ({year:04d})", {"title": "Show", "year": ""})
    assert formatted == "Show ()"


def test_episode_standard_plugin_has_no_exponential_redos():
    """H14: Pathological alternating ' -' suffix must parse in milliseconds, not freeze event loop."""
    parser = ParserService()
    payload = "a 1" + " -" * 40 + " x"
    start = time.monotonic()
    parser.parse(payload)
    elapsed = time.monotonic() - start
    assert elapsed < 0.1

    with pytest.raises(ValidationError):
        ParseRequest(filename="a" * 2000)


@pytest.mark.asyncio
async def test_proxy_port_scoping_and_url_encoding(tmp_path):
    """H15: /proxy/test blocks cross-port credential reuse; ProxyConfig.get_url URL-encodes credentials."""
    cfg_svc = ConfigService(db_path=tmp_path / "cfg.db")
    await cfg_svc.save_proxy_config(
        ProxyConfig(type=ProxyType.HTTP, host="proxy.local", port=8080, username="u@1", password="p:a/b#c")
    )

    # Test with different port must NOT inherit saved credentials
    tested = await _proxy_from_request(
        ProxyConfigRequest(type=ProxyType.HTTP, host="proxy.local", port=9090),
        cfg_svc,
        require_same_port=True,
    )
    assert tested.username is None and tested.password is None

    # Test with changed username must NOT inherit saved password
    changed_user = await _proxy_from_request(
        ProxyConfigRequest(type=ProxyType.HTTP, host="proxy.local", port=8080, username="other"),
        cfg_svc,
        require_same_port=True,
    )
    assert changed_user.username == "other" and changed_user.password is None

    # Special chars in username/password are URL-encoded
    saved = await cfg_svc.get_proxy_config()
    url = saved.get_url()
    assert url == "http://u%401:p%3Aa%2Fb%23c@proxy.local:8080"

    # Invalid port / host rejected
    with pytest.raises(ValidationError):
        ProxyConfigRequest(type=ProxyType.HTTP, host="proxy.local", port=70000)
    with pytest.raises(ValidationError):
        ProxyConfigRequest(type=ProxyType.HTTP, host="bad@host", port=8080)


def test_file_service_scan_skips_escaping_symlinks(tmp_path, monkeypatch):
    """M9: FileService.scan_folder must skip symlinks pointing outside MHTI_ALLOWED_MEDIA_ROOTS."""
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside.mkv"
    outside.write_bytes(b"secret")
    (allowed / "legit.mkv").write_bytes(b"ok")
    (allowed / "escape.mkv").symlink_to(outside)

    monkeypatch.setenv("MHTI_ALLOWED_MEDIA_ROOTS", str(allowed))
    files = FileService().scan_folder(str(allowed))
    names = {f.filename for f in files}
    assert "legit.mkv" in names
    assert "escape.mkv" not in names


def test_ai_config_base_url_rejects_bad_port_and_query():
    """M10: Invalid port / query in AIConfigUpdate.base_url fails validation instead of 500."""
    with pytest.raises(ValidationError):
        AIConfigUpdate(base_url="https://api.openai.com:99999/v1")
    with pytest.raises(ValidationError):
        AIConfigUpdate(base_url="https://api.openai.com/v1?x=1")
    assert same_credential_scope("https://api.openai.com:99999/v1", "https://api.openai.com/v1") is False


def test_nfo_service_strips_xml10_control_characters():
    """M11: NFOService strips illegal XML 1.0 control chars so both episode and tvshow NFOs parse cleanly."""
    svc = NFOService()
    ep_xml = svc.generate_episode_nfo(EpisodeNFO(title="Ep\x0b1\x00", season=1, episode=1, plot="Bad\x0cPlot"))
    ET.fromstring(ep_xml)

    tv_xml = svc.generate_tvshow_nfo(TVShowNFO(title="Show\x0b", plot="Desc\x0bwith\x0cctrl"))
    ET.fromstring(tv_xml)


@pytest.mark.asyncio
async def test_tmdb_check_adult_access_handles_tmdb_error_gracefully(tmp_path, monkeypatch):
    """M12: check_adult_access returns (None, message) instead of raising on TMDBError."""
    svc = TMDBService(config_service=ConfigService(db_path=tmp_path / "tmdb.db"))

    async def fail_request(*args, **kwargs):
        raise TMDBError("rate limited")

    monkeypatch.setattr(svc, "_make_api_request", fail_request)
    enabled, msg = await svc.check_adult_access()
    assert enabled is None
    assert msg


@pytest.mark.asyncio
async def test_p115_scan_recursive_prevents_cycles_and_handles_ms_timestamps(tmp_path):
    """M13: _scan_recursive stops on cyclic cid and _format_timestamp handles ms/out-of-range epochs."""
    svc = P115Service(ConfigService(db_path=tmp_path / "p115.db"))
    assert svc._format_timestamp(1700000000000) is not None
    assert svc._format_timestamp(10**20) is None

    calls = 0

    class CyclicClient:
        async def fs_files(self, params, async_=True):
            nonlocal calls
            calls += 1
            return {
                "state": True,
                "path": [{"cid": "0", "name": "根目录"}, {"cid": "10", "name": "Loop"}],
                "data": [
                    {"cid": "10", "n": "LoopAgain"},
                    {"cid": "0", "n": "RootRef"},
                    {"fid": "f1", "cid": "10", "n": "ep1.mp4", "s": 100},
                ],
            }

    collected: list[dict] = []
    await svc._scan_recursive(
        client=CyclicClient(),
        directory_id="10",
        current_path="/115网盘/Loop",
        collected=collected,
    )
    assert calls == 1
    assert len(collected) == 1


@pytest.mark.asyncio
async def test_emby_service_handles_non_numeric_tmdb_id_and_missing_episode_name(tmp_path):
    """L1: EmbyService tolerates non-numeric ProviderIds['Tmdb'], missing Name, and bounds timeout."""
    with pytest.raises(ValidationError):
        EmbyConfigRequest(enabled=True, server_url="http://emby.local:8096", api_key="k", timeout=0)

    svc = EmbyService(ConfigService(db_path=tmp_path / "emby.db"))
    fake_client = SimpleNamespace(
        get=AsyncMock(
            side_effect=[
                SimpleNamespace(
                    raise_for_status=lambda: None,
                    json=lambda: {
                        "TotalRecordCount": 1,
                        "Items": [
                            {"Id": "s1", "Name": "My Show", "ProviderIds": {"Tmdb": "tt12345"}},
                        ],
                    },
                ),
                SimpleNamespace(
                    raise_for_status=lambda: None,
                    json=lambda: {
                        "TotalRecordCount": 1,
                        "Items": [
                            {"Id": "e1", "ParentIndexNumber": 1, "IndexNumber": 1},
                        ],
                    },
                ),
            ]
        )
    )
    from server.models.emby import EmbyConfig

    series = await svc._search_series(
        fake_client,
        "My Show",
        None,
        EmbyConfig(enabled=True, server_url="http://emby.local:8096", api_key="k"),
    )
    assert len(series) == 1 and series[0].tmdb_id is None
    ep = await svc._check_episode(fake_client, "s1", 1, 1)
    assert ep is not None and ep.name == ""
