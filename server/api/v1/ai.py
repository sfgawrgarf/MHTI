"""AI-assisted recognition and media-version APIs."""

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from server.api.deps import (
    get_config_service,
    get_parser_service,
    get_tmdb_service,
    require_auth,
)
from server.application.ai_provider_service import AIProviderError, AIProviderService
from server.common.credential_scope import same_credential_scope
from server.application.media_identity_service import MediaIdentityService
from server.domain.metadata.tmdb_service import TMDBService
from server.domain.parsing.parser_service import ParserService
from server.domain.system.config_service import ConfigService
from server.models.ai import (
    AICandidate,
    AIConfig,
    AIConfigResponse,
    AIConfigUpdate,
    AIRecognitionRequest,
    AIRecognitionResult,
    VersionPreview,
    VersionPreviewRequest,
    VersionRecordRequest,
)


router = APIRouter(
    prefix="/api/ai",
    tags=["ai"],
    dependencies=[Depends(require_auth)],
)


def get_ai_provider(
    config_service: ConfigService = Depends(get_config_service),
) -> AIProviderService:
    return AIProviderService(config_service)


def _config_response(config: AIConfig) -> AIConfigResponse:
    return AIConfigResponse(
        enabled=config.enabled,
        usage_mode=config.usage_mode,
        base_url=config.base_url,
        model=config.model,
        timeout_seconds=config.timeout_seconds,
        auto_apply_threshold=config.auto_apply_threshold,
        version_policy=config.version_policy,
        has_api_key=bool(config.api_key),
    )


@router.get("/config", response_model=AIConfigResponse)
async def get_ai_config(
    provider: AIProviderService = Depends(get_ai_provider),
) -> AIConfigResponse:
    return _config_response(await provider.get_config())


@router.put("/config", response_model=AIConfigResponse)
async def save_ai_config(
    request: AIConfigUpdate,
    provider: AIProviderService = Depends(get_ai_provider),
) -> AIConfigResponse:
    old = await provider.get_config()
    if request.api_key is None and old.api_key and not same_credential_scope(old.base_url, request.base_url):
        raise HTTPException(status_code=422, detail="AI 服务地址已变更，请重新输入 API 密钥")
    config = AIConfig(
        **request.model_dump(exclude={"api_key"}),
        api_key=request.api_key if request.api_key is not None else old.api_key,
    )
    await provider.save_config(config)
    return _config_response(config)


@router.delete("/config")
async def clear_ai_config(
    provider: AIProviderService = Depends(get_ai_provider),
) -> dict[str, bool]:
    await provider.clear_config()
    return {"success": True}


@router.post("/recognize", response_model=AIRecognitionResult)
async def recognize(
    request: AIRecognitionRequest,
    provider: AIProviderService = Depends(get_ai_provider),
    parser: ParserService = Depends(get_parser_service),
    tmdb_service: TMDBService = Depends(get_tmdb_service),
) -> AIRecognitionResult:
    path = Path(request.file_path)
    parsed = parser.parse(path.name, request.file_path)
    candidates = request.candidates
    if not candidates and parsed.series_name:
        try:
            response = await tmdb_service.search_series_by_api(parsed.series_name)
            candidates = [
                AICandidate(
                    id=item.id,
                    title=item.name,
                    original_title=item.original_name,
                    year=item.first_air_date.year if item.first_air_date else None,
                    overview=item.overview,
                )
                for item in response.results[:10]
            ]
        except Exception:
            candidates = []
    evidence: dict[str, Any] = {
        "filename": path.name,
        "parsed_title": parsed.series_name,
        "parsed_season": parsed.season,
        "parsed_episode": parsed.episode,
        "parser_confidence": parsed.confidence,
        "suffix": path.suffix.lower(),
        "strm_content_fingerprint": (
            MediaIdentityService.fingerprint(request.file_path)
            if path.suffix.lower() == ".strm"
            else None
        ),
    }
    try:
        return await provider.recognize(
            file_path=request.file_path,
            evidence=evidence,
            candidates=candidates,
        )
    except AIProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/versions/preview", response_model=VersionPreview)
async def preview_version(
    request: VersionPreviewRequest,
    provider: AIProviderService = Depends(get_ai_provider),
) -> VersionPreview:
    policy = request.policy or (await provider.get_config()).version_policy
    return await MediaIdentityService().preview(
        file_path=request.file_path,
        tmdb_id=request.tmdb_id,
        season=request.season,
        episode=request.episode,
        policy=policy,
    )


@router.post("/versions/record", response_model=VersionPreview)
async def record_version(request: VersionRecordRequest) -> VersionPreview:
    if request.target_path:
        from server.common.path_security import PathSecurityError, validate_media_path
        from server.models.storage import is_p115_virtual_path

        if not is_p115_virtual_path(request.target_path):
            try:
                validate_media_path(request.target_path)
            except PathSecurityError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await MediaIdentityService().record(
        file_path=request.file_path,
        target_path=request.target_path,
        tmdb_id=request.tmdb_id,
        season=request.season,
        episode=request.episode,
        title=request.title,
    )
