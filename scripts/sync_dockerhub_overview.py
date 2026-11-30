#!/usr/bin/env python3
"""Render and sync the Docker Hub repository overview for MHTI.

Docker Hub enforces a 25,000-byte limit on repository ``full_description``,
whereas the repository's full ``README.md`` exceeds that limit. This script
generates a concise, version-accurate Chinese deployment overview from
``pyproject.toml`` and ``CHANGELOG.md`` and pushes it to Docker Hub using the
official v2 API.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

DOCKERHUB_API_BASE = "https://hub.docker.com/v2"
DOCKERHUB_MAX_BYTES = 25_000
DOCKERHUB_SHORT_MAX_BYTES = 100
SHORT_DESCRIPTION = "MHTI - 媒体刮削与整理工具，支持 TMDB、115 网盘、Emby 与多架构部署"
_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z]+([.-][0-9A-Za-z]+)*)?$")
_REPO_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*$")


def read_declared_version(root: Path) -> str:
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    version = str(data["tool"]["poetry"]["version"]).strip()
    if not _VERSION_RE.fullmatch(version):
        raise ValueError(f"pyproject.toml 中的版本号无效: {version}")
    return version


def extract_changelog_section(root: Path, version: str) -> str:
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    heading = re.search(
        r"^## \[" + re.escape(version) + r"\][^\n]*\n",
        changelog,
        re.M,
    )
    if not heading:
        raise ValueError(f"CHANGELOG.md 中未找到版本 {version} 的更新说明")
    notes = re.split(r"^## ", changelog[heading.end() :], maxsplit=1, flags=re.M)[0]
    notes = re.sub(r"\n---\s*$", "", notes).strip()
    if not notes:
        raise ValueError(f"CHANGELOG.md 中版本 {version} 的更新说明为空")
    return notes


def render_overview(
    *,
    version: str,
    changelog_notes: str,
    docker_repo: str = "asdfvf2/mhti",
    github_repo: str = "sfgawrgarf/MHTI",
) -> str:
    if not _VERSION_RE.fullmatch(version):
        raise ValueError(f"版本号格式无效: {version}")
    if not _REPO_RE.fullmatch(docker_repo):
        raise ValueError(f"Docker 仓库名无效: {docker_repo}")

    major_minor = ".".join(version.split(".")[:2])
    major = version.split(".")[0]

    header = f"""# MHTI（影视元数据刮削与整理工具）

![Version](https://img.shields.io/badge/version-{version}-blue.svg)
![Platforms](https://img.shields.io/badge/platforms-linux%2Famd64%20%7C%20linux%2Farm64-brightgreen.svg)

MHTI 是一款面向剧集与影视库管理的自动化元数据刮削与整理工具，支持 **TMDB** 元数据、**115 网盘**、**Emby 冲突检测**、实时目录监控、定时任务与 Web 管理界面。

- 完整文档与源码：https://github.com/{github_repo}
- 版本发布页：https://github.com/{github_repo}/releases/tag/v{version}

---

## 拉取镜像

支持 `linux/amd64` 与 `linux/arm64` 多架构，容器内服务以非 root 用户（UID/GID `10001:10001`）运行。

```bash
# 推荐：固定到当前稳定版本
docker pull {docker_repo}:{version}

# 或拉取最新稳定版
docker pull {docker_repo}:latest
```

可用标签：`{version}`、`{major_minor}`、`{major}`、`latest`。

---

## 快速部署

### 1. 准备目录与权限

首次部署或从旧版 root 容器升级时，先为可写挂载目录设置属主 `10001:10001`：

```bash
mkdir -p data media output
sudo chown -R 10001:10001 data output
```

### 2. Docker Compose（推荐）

```yaml
services:
  mhti:
    image: {docker_repo}:${{MHTI_VERSION:-{version}}}
    container_name: mhti
    restart: unless-stopped
    ports:
      - "8000:8000"
    volumes:
      - ./data:/app/data
      - ./media:/media:ro
      - ./output:/output
    environment:
      - DATA_DIR=/app/data
      - TZ=Asia/Shanghai
      - MHTI_ALLOWED_MEDIA_ROOTS=/media,/output
      - MHTI_TMDB_API_BASE_URL=${{MHTI_TMDB_API_BASE_URL:-https://api.themoviedb.org/3}}
```

启动与升级：

```bash
export MHTI_VERSION={version}
docker compose pull mhti
docker compose up -d mhti
```

### 3. Docker Run

```bash
docker run -d \\
  --name mhti \\
  --restart unless-stopped \\
  -p 8000:8000 \\
  -v ./data:/app/data \\
  -v /path/to/media:/media:ro \\
  -v /path/to/output:/output \\
  -e DATA_DIR=/app/data \\
  -e TZ=Asia/Shanghai \\
  -e MHTI_ALLOWED_MEDIA_ROOTS=/media,/output \\
  {docker_repo}:{version}
```

启动后访问 `http://<宿主机IP>:8000` 进入 Web 界面。

---

## 常用环境变量

| 变量 | 说明 | 默认值 |
| --- | --- | --- |
| `DATA_DIR` | 数据库、日志与密钥持久化目录 | `/app/data` |
| `MHTI_ALLOWED_MEDIA_ROOTS` | 允许访问的本地媒体根目录（逗号分隔） | `/media,/output,/incoming,/library` |
| `MHTI_TMDB_API_BASE_URL` | 自定义兼容 TMDB API 根地址 | `https://api.themoviedb.org/3` |
| `TZ` | 容器时区 | `Asia/Shanghai` |

---

## 当前版本更新（v{version}）

"""

    footer = f"""

---

更多配置说明与完整更新历史请查看 [GitHub 仓库](https://github.com/{github_repo}) 与 [CHANGELOG.md](https://github.com/{github_repo}/blob/main/CHANGELOG.md)。
"""

    full = f"{header}{changelog_notes.strip()}{footer}"
    encoded = full.encode("utf-8")
    if len(encoded) <= DOCKERHUB_MAX_BYTES:
        return full

    # Keep the overview strictly within Docker Hub's 25,000-byte limit.
    budget = DOCKERHUB_MAX_BYTES - len((header + "\n\n...（完整内容见 GitHub CHANGELOG）" + footer).encode("utf-8"))
    if budget <= 0:
        raise ValueError("Docker Hub 介绍模板超出 25,000 字节上限")
    clipped = changelog_notes.strip().encode("utf-8")[:budget].decode("utf-8", errors="ignore").rstrip()
    return f"{header}{clipped}\n\n...（完整内容见 GitHub CHANGELOG）{footer}"


def _json_request(
    url: str,
    *,
    method: str,
    payload: dict[str, str],
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> dict:
    req_headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=req_headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Docker Hub API 请求失败 ({exc.code}): {detail}") from exc


def push_overview(
    *,
    username: str,
    token: str,
    docker_repo: str,
    full_description: str,
    short_description: str = SHORT_DESCRIPTION,
) -> None:
    if not username or not token:
        raise ValueError("缺少 DOCKERHUB_USERNAME 或 DOCKERHUB_TOKEN")
    if not _REPO_RE.fullmatch(docker_repo):
        raise ValueError(f"Docker 仓库名无效: {docker_repo}")
    if len(full_description.encode("utf-8")) > DOCKERHUB_MAX_BYTES:
        raise ValueError("Docker Hub full_description 超过 25,000 字节上限")
    if len(short_description.encode("utf-8")) > DOCKERHUB_SHORT_MAX_BYTES:
        raise ValueError("Docker Hub description 超过 100 字节上限")

    login_data = _json_request(
        f"{DOCKERHUB_API_BASE}/users/login/",
        method="POST",
        payload={"username": username, "password": token},
    )
    jwt_token = login_data.get("token") or login_data.get("access_token")
    if not jwt_token:
        raise RuntimeError("Docker Hub 登录响应缺少认证令牌")

    try:
        _json_request(
            f"{DOCKERHUB_API_BASE}/repositories/{docker_repo}/",
            method="PATCH",
            headers={"Authorization": f"JWT {jwt_token}"},
            payload={
                "description": short_description,
                "full_description": full_description,
            },
        )
    except RuntimeError as exc:
        if "(403)" in str(exc) and "insufficient scope" in str(exc):
            raise RuntimeError(
                "Docker Hub 令牌权限不足（HTTP 403 insufficient scope）："
                "更新仓库 Overview 需要 Docker Hub 的 Read, Write, Delete 权限令牌"
                "（可在 GitHub Secrets 配置 DOCKERHUB_DESCRIPTION_TOKEN 或升级 DOCKERHUB_TOKEN 权限）。"
            ) from exc
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render or sync MHTI Docker Hub overview.")
    parser.add_argument("--version", help="目标版本号（不带 v 前缀），默认读取 pyproject.toml")
    parser.add_argument("--docker-repo", default="asdfvf2/mhti", help="Docker Hub 仓库名（namespace/repo）")
    parser.add_argument("--github-repo", default="sfgawrgarf/MHTI", help="GitHub 仓库名（owner/repo）")
    parser.add_argument("--push", action="store_true", help="将生成的介绍推送到 Docker Hub")
    parser.add_argument("--print", dest="print_output", action="store_true", help="打印生成的 Markdown 内容")
    args = parser.parse_args(argv)

    root = Path(__file__).resolve().parent.parent
    version = (args.version or read_declared_version(root)).strip().lstrip("v")
    notes = extract_changelog_section(root, version)
    overview = render_overview(
        version=version,
        changelog_notes=notes,
        docker_repo=args.docker_repo,
        github_repo=args.github_repo,
    )

    byte_len = len(overview.encode("utf-8"))
    if args.print_output:
        print(overview)
    else:
        print(f"已生成 Docker Hub 仓库介绍: version={version}, repo={args.docker_repo}, size={byte_len} bytes")

    if args.push:
        username = os.environ.get("DOCKERHUB_USERNAME", "").strip()
        token = (
            os.environ.get("DOCKERHUB_DESCRIPTION_TOKEN", "").strip()
            or os.environ.get("DOCKERHUB_TOKEN", "").strip()
        )
        push_overview(
            username=username,
            token=token,
            docker_repo=args.docker_repo,
            full_description=overview,
        )
        print(f"已同步更新 Docker Hub 仓库介绍: {args.docker_repo} (v{version})")

    return 0


if __name__ == "__main__":
    sys.exit(main())
