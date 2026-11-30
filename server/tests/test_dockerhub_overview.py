"""Tests for scripts/sync_dockerhub_overview.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "sync_dockerhub_overview.py"
_SPEC = importlib.util.spec_from_file_location("sync_dockerhub_overview", _SCRIPT_PATH)
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)


def test_render_overview_uses_current_repo_version_and_stays_under_limit():
    root = Path(__file__).resolve().parents[2]
    version = _MOD.read_declared_version(root)
    notes = _MOD.extract_changelog_section(root, version)
    overview = _MOD.render_overview(version=version, changelog_notes=notes)

    assert len(_MOD.SHORT_DESCRIPTION.encode("utf-8")) <= _MOD.DOCKERHUB_SHORT_MAX_BYTES
    assert len(overview.encode("utf-8")) <= _MOD.DOCKERHUB_MAX_BYTES
    assert f"docker pull asdfvf2/mhti:{version}" in overview
    assert f"image: asdfvf2/mhti:${{MHTI_VERSION:-{version}}}" in overview
    assert f"## 当前版本更新（v{version}）" in overview


def test_render_overview_truncates_oversized_changelog_safely():
    huge_notes = "更新内容\n" * 10000
    overview = _MOD.render_overview(version="2.2.0", changelog_notes=huge_notes)

    assert len(overview.encode("utf-8")) <= _MOD.DOCKERHUB_MAX_BYTES
    assert "完整内容见 GitHub CHANGELOG" in overview


def test_push_overview_logs_in_and_patches_description(monkeypatch):
    calls: list[tuple[str, str, dict, dict | None]] = []

    def fake_json_request(url, *, method, payload, headers=None, timeout=30.0):
        calls.append((method, url, payload, headers))
        if method == "POST":
            return {"token": "jwt-test-token"}
        return {"user": "asdfvf2", "name": "mhti"}

    monkeypatch.setattr(_MOD, "_json_request", fake_json_request)

    _MOD.push_overview(
        username="asdfvf2",
        token="pat-secret",
        docker_repo="asdfvf2/mhti",
        full_description="# MHTI v2.2.0",
    )

    assert len(calls) == 2
    assert calls[0][0] == "POST"
    assert calls[0][1].endswith("/users/login/")
    assert calls[1][0] == "PATCH"
    assert calls[1][1].endswith("/repositories/asdfvf2/mhti/")
    assert calls[1][3] == {"Authorization": "JWT jwt-test-token"}
    assert calls[1][2]["full_description"] == "# MHTI v2.2.0"


def test_render_overview_rejects_invalid_version_or_repo():
    with pytest.raises(ValueError):
        _MOD.render_overview(version="bad-version", changelog_notes="notes")
    with pytest.raises(ValueError):
        _MOD.render_overview(version="2.2.0", changelog_notes="notes", docker_repo="../evil")


def test_push_overview_explains_403_insufficient_scope(monkeypatch):
    def fake_json_request(url, *, method, payload, headers=None, timeout=30.0):
        if method == "POST":
            return {"token": "jwt-test-token"}
        raise RuntimeError('Docker Hub API 请求失败 (403): {"message":"access denied: insufficient scope"}')

    monkeypatch.setattr(_MOD, "_json_request", fake_json_request)

    with pytest.raises(RuntimeError, match="Read, Write, Delete"):
        _MOD.push_overview(
            username="asdfvf2",
            token="rw-only-token",
            docker_repo="asdfvf2/mhti",
            full_description="# MHTI v2.2.0",
        )
