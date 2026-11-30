"""Data models for naming templates."""

from enum import Enum
import re
from string import Formatter

from pydantic import BaseModel, field_validator


class TemplateVariable(str, Enum):
    """Available template variables."""

    TITLE = "title"
    ORIGINAL_TITLE = "original_title"
    YEAR = "year"
    SEASON = "season"
    EPISODE = "episode"
    EPISODE_TITLE = "episode_title"
    AIR_DATE = "air_date"


VALID_TEMPLATE_VARIABLES = frozenset(v.value for v in TemplateVariable)
INTEGER_TEMPLATE_VARIABLES = frozenset({"season", "episode", "year"})
# Allow only bounded integer decimal formatting (d, 1d..10d, 01d..010d).
SAFE_INT_FORMAT_SPEC_PATTERN = re.compile(r"^(?:d|0?(?:[1-9]|10)d)$")
_TEMPLATE_FORMATTER = Formatter()


def parse_safe_template(
    template: str,
) -> tuple[list[tuple[str, str | None, str | None]], list[str]]:
    """Parse and validate a naming template without allowing unsafe str.format syntax.

    Returns:
        Tuple of ``(tokens, variables_found)`` where each token is
        ``(literal_text, field_name, format_spec)``.

    Raises:
        ValueError: If the template is empty, malformed, uses unknown/unsafe
            field expressions, uses conversions, or uses disallowed format specs.
    """
    if not isinstance(template, str) or not template.strip():
        raise ValueError("Template cannot be empty")

    tokens: list[tuple[str, str | None, str | None]] = []
    seen_vars: set[str] = set()
    variables_found: list[str] = []
    invalid_vars: list[str] = []

    for literal_text, field_name, format_spec, conversion in _TEMPLATE_FORMATTER.parse(template):
        if field_name is None:
            tokens.append((literal_text, None, None))
            continue

        if conversion is not None:
            raise ValueError(f"Template format error: conversion '!{conversion}' is not allowed")

        if (
            not field_name
            or field_name.isdigit()
            or any(ch in field_name for ch in (".", "[", "]"))
        ):
            raise ValueError(f"Template format error: invalid field expression '{field_name}'")

        if field_name not in seen_vars:
            seen_vars.add(field_name)
            variables_found.append(field_name)

        if field_name not in VALID_TEMPLATE_VARIABLES:
            if field_name not in invalid_vars:
                invalid_vars.append(field_name)
            continue

        spec = format_spec or ""
        if spec:
            if field_name not in INTEGER_TEMPLATE_VARIABLES:
                raise ValueError(
                    f"Template format error: format spec ':{spec}' is not allowed for '{field_name}'"
                )
            if not SAFE_INT_FORMAT_SPEC_PATTERN.fullmatch(spec):
                raise ValueError(
                    f"Template format error: invalid format spec ':{spec}' for '{field_name}'"
                )

        tokens.append((literal_text, field_name, spec))

    if invalid_vars:
        raise ValueError(f"Invalid variables: {', '.join(invalid_vars)}")

    return tokens, variables_found


class NamingTemplate(BaseModel):
    """File naming template configuration."""

    series_folder: str = "{title} ({year})"
    season_folder: str = "Season {season}"
    episode_file: str = "{title} - S{season:02d}E{episode:02d} - {episode_title}"

    @field_validator("series_folder", "season_folder", "episode_file")
    @classmethod
    def _validate_template_field(cls, value: str) -> str:
        parse_safe_template(value)
        return value


class TemplatePreviewRequest(BaseModel):
    """Request for template preview."""

    template: str
    sample_data: dict | None = None


class TemplatePreviewResponse(BaseModel):
    """Response with preview result."""

    template: str
    preview: str
    valid: bool
    error: str | None = None


class TemplateValidationResult(BaseModel):
    """Result of template validation."""

    valid: bool
    error: str | None = None
    variables_found: list[str] = []
