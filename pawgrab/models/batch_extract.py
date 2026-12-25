from pydantic import BaseModel, Field, HttpUrl, model_validator

from .common import AsyncJobResponse, PaginatedJobResult
from .extract import ExtractionStrategy, ExtractResponse

_REQUIRED_OPTION = {
    ExtractionStrategy.LLM: "prompt",
    ExtractionStrategy.CSS: "selectors",
    ExtractionStrategy.XPATH: "xpath_queries",
    ExtractionStrategy.REGEX: "patterns",
}


class BatchExtractRequest(BaseModel):
    urls: list[HttpUrl] = Field(..., min_length=1, max_length=100, description="URLs to extract from (1-100)")
    prompt: str | None = Field(default=None, description="Extraction prompt (required for LLM strategy)")
    strategy: ExtractionStrategy = Field(default=ExtractionStrategy.LLM, description="Extraction strategy")
    schema_hint: dict | None = Field(default=None, description="Example output shape")
    json_schema: dict | None = Field(default=None, description="Full JSON Schema for validation")
    selectors: dict | None = Field(default=None, description="CSS selectors for CSS strategy")
    xpath_queries: dict[str, str] | None = Field(default=None, description="XPath queries")
    patterns: dict[str, str] | str | None = Field(default=None, description="Regex patterns")
    webhook_url: HttpUrl | None = Field(default=None, description="Webhook URL for completion notification")

    @model_validator(mode="after")
    def _has_strategy_input(self):
        option = _REQUIRED_OPTION[self.strategy]
        value = getattr(self, option)
        if not (value.strip() if isinstance(value, str) else value):
            raise ValueError(f"the '{self.strategy.value}' strategy requires '{option}'")
        return self


class BatchExtractResponse(AsyncJobResponse):
    pass


class BatchExtractJobStatus(PaginatedJobResult):
    urls_extracted: int = Field(default=0, description="URLs processed so far, failed ones included")
    total_urls: int = Field(default=0, description="Total URLs in batch")
    results: list[ExtractResponse] = []
