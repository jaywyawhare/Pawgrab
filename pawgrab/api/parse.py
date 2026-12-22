import orjson
import structlog
from fastapi import APIRouter

from pawgrab.engine.cleaner import extract_content, selector_warning
from pawgrab.engine.converter import convert
from pawgrab.models.common import ErrorResponse, OutputFormat
from pawgrab.models.parse import ParseRequest, ParseResponse

logger = structlog.get_logger()
router = APIRouter(tags=["Parse"])


@router.post(
    "/parse",
    response_model=ParseResponse,
    responses={422: {"model": ErrorResponse, "description": "Validation error"}},
)
def parse(req: ParseRequest):
    """Convert raw HTML to clean output formats with the same extraction pipeline as /scrape."""
    try:
        cleaned = extract_content(
            req.html,
            url=req.url or "",
            excluded_tags=req.excluded_tags,
            excluded_selector=req.excluded_selector,
            css_selector=req.css_selector,
            word_count_threshold=req.word_count_threshold,
            content_filter=req.content_filter,
            content_filter_query=req.content_filter_query,
        )

        response = ParseResponse(success=True, title=cleaned.title)
        if warning := selector_warning(req.css_selector, cleaned.selector_match):
            response.warnings.append(warning)
        for fmt in req.formats:
            converted = convert(cleaned.content_html, fmt, base_url=req.url or "")
            match fmt:
                case OutputFormat.MARKDOWN:
                    response.markdown = converted
                case OutputFormat.HTML:
                    response.html = converted
                case OutputFormat.TEXT:
                    response.text = converted
                case OutputFormat.JSON:
                    response.json_data = orjson.loads(converted)
                case OutputFormat.CSV:
                    response.csv_data = converted
                case OutputFormat.XML:
                    response.xml_data = converted
        return response
    except Exception as exc:
        logger.warning("parse_failed", error=str(exc))
        return ParseResponse(success=False, error=f"Failed to parse HTML: {type(exc).__name__}")
