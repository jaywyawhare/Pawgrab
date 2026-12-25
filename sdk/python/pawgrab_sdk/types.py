from __future__ import annotations

from typing import Any, Literal, TypedDict

Availability = Literal["in_stock", "limited", "preorder", "backorder", "made_to_order", "in_store_only", "out_of_stock", "discontinued", "reserved"]
ProductSource = Literal["shopify", "json_ld", "microdata", "embedded_state", "opengraph"]
MonitorStatus = Literal["active", "paused"]
RunStatus = Literal["queued", "running", "completed", "failed", "skipped"]
JobStatus = Literal["queued", "in_progress", "completed", "failed", "cancelled"]
Format = Literal["markdown", "html", "text", "json", "csv", "xml"]
SitemapMode = Literal["include", "skip", "only"]
WebhookEvent = Literal["started", "page", "completed", "failed", "cancelled"]
DeliveryStatus = Literal["pending", "delivered", "retrying", "failed"]
OcrMode = Literal["off", "local", "auto", "force"]
ActionType = Literal[
    "click", "type", "scroll", "wait", "wait_for", "screenshot", "execute_js", "select", "check", "uncheck", "focus", "hover", "fill_form", "submit_form", "press_key"
]
StopReason = Literal["completed", "step_limit", "token_limit", "time_limit", "invalid_answer", "llm_error"]


class ParseRule(TypedDict, total=False):
    selector: str | None
    attribute: str | None
    multiple: bool
    rules: dict[str, str | ParseRule] | None
    type: Literal["string", "number", "integer", "boolean", "url", "html"] | None


class _PageTarget(TypedDict):
    type: Literal["page"]
    url: str


class PageTarget(_PageTarget, total=False):
    include_selectors: list[str]
    exclude_selectors: list[str]
    only_main_content: bool
    ignore_patterns: list[str]
    wait_for_js: bool | None


class _SitemapTarget(TypedDict):
    type: Literal["sitemap"]
    url: str


class SitemapTarget(_SitemapTarget, total=False):
    include_path_patterns: list[str]
    exclude_path_patterns: list[str]


class _ExtractTarget(TypedDict):
    type: Literal["extract"]
    url: str
    json_schema: dict[str, Any]


class ExtractTarget(_ExtractTarget, total=False):
    prompt: str
    ignore_patterns: list[str]
    wait_for_js: bool | None


class _SearchTarget(TypedDict):
    type: Literal["search"]
    query: str


class SearchTarget(_SearchTarget, total=False):
    num_results: int
    time_range: Literal["day", "week", "month", "year"] | None
    region: str
    include_domains: list[str]
    exclude_domains: list[str]


MonitorTarget = PageTarget | SitemapTarget | ExtractTarget | SearchTarget


class MonitorSchedule(TypedDict, total=False):
    interval_minutes: int | None
    cron: str | None
    timezone: str


class RawBody(TypedDict):
    content_type: str | None
    size: int
    base64: str


class PageLink(TypedDict):
    url: str
    text: str
    rel: list[str]
    internal: bool


class PageImage(TypedDict):
    url: str
    alt: str | None
    width: int | None
    height: int | None
    dimensions: Literal["declared", "probed"] | None
    source: Literal["img", "background", "poster", "svg"]


class PhoneNumber(TypedDict):
    number: str
    text: str
    extension: str | None


class PageHeading(TypedDict):
    level: int
    text: str
    id: str | None


class PageDetails(TypedDict):
    title: str | None
    description: str | None
    language: str | None
    canonical: str | None
    favicon: str | None
    robots: str | None
    keywords: str | None
    open_graph: dict[str, str | list[str]]
    twitter: dict[str, str | list[str]]
    headings: list[PageHeading]
    json_ld: list[Any]
    microdata: list[dict[str, Any]]


class SearchResponse(TypedDict):
    success: bool
    query: str
    results: list[dict[str, Any]]
    total: int
    failed_urls: list[str]
    search_results: list[dict[str, Any]]
    answers: list[str]
    infoboxes: list[dict[str, Any]]
    suggestions: list[str]
    corrections: list[str]
    unresponsive_engines: list[str]
    served_by: list[str]
    timings: list[dict[str, Any]]
    page: int
    error: str | None


class AnswerCitation(TypedDict):
    number: int
    url: str
    title: str | None
    published_at: str | None
    passage: str


class AnswerSource(TypedDict):
    url: str
    title: str | None
    published_at: str | None
    cited: bool
    highlights: list[str]


class AnswerResponse(TypedDict):
    success: bool
    question: str
    answer: str | None
    citations: list[AnswerCitation]
    data: Any | None
    field_sources: dict[str, list[int]]
    unsupported: list[str]
    dropped_citations: int
    sources: list[AnswerSource]
    queries: list[str]
    partial: bool
    warnings: list[str]
    error: str | None


class PaperPassage(TypedDict):
    text: str
    score: float


class PaperResponse(TypedDict):
    success: bool
    paper: dict[str, Any]
    query: str | None
    full_text: bool | None
    full_text_url: str | None
    passages: list[PaperPassage]


class RelatedPapersResponse(TypedDict):
    success: bool
    paper_id: str
    mode: str
    results: list[dict[str, Any]]
    total: int


class Sourced(TypedDict):
    value: str
    source: str
    confidence: float


class BrandLogo(TypedDict):
    url: str
    type: Literal["logo", "icon"]
    format: str
    width: int | None
    height: int | None
    background: Literal["light", "dark", "any"] | None
    colors: list[str]
    source: str
    confidence: float


class BrandColor(TypedDict):
    hex: str
    role: Literal["primary", "secondary", "accent", "background", "surface", "text", "link", "border"] | None
    sources: list[str]
    confidence: float


class FontFace(TypedDict):
    url: str
    format: str | None
    weight: str | None
    style: str | None
    unicode_range: str | None


class BrandFont(TypedDict):
    family: str
    source: Literal["google", "adobe", "hosted"] | None
    used_for: list[str]
    faces: list[FontFace]


class SocialLink(TypedDict):
    platform: str
    url: str
    source: str
    confidence: float


class ContactDetail(Sourced):
    kind: Literal["email", "phone"]
    page_url: str


class BrandAddress(TypedDict):
    formatted: str
    street: str | None
    city: str | None
    region: str | None
    postal_code: str | None
    country: str | None
    source: str
    confidence: float
    page_url: str


class BrandResponse(TypedDict):
    success: bool
    domain: str
    url: str
    method: Literal["computed", "css"]
    name: Sourced | None
    description: Sourced | None
    slogan: Sourced | None
    language: Sourced | None
    industry: Sourced | None
    logos: list[BrandLogo]
    social_image: Sourced | None
    colors: list[BrandColor]
    fonts: list[BrandFont]
    socials: list[SocialLink]
    contacts: list[ContactDetail]
    address: BrandAddress | None
    links: dict[str, str]
    warnings: list[str]
    cache_hit: bool


class TextStyle(TypedDict):
    font_family: str | None
    font_stack: list[str]
    font_size: str | None
    font_weight: str | None
    line_height: str | None
    letter_spacing: str | None
    text_transform: str | None
    color: str | None
    samples: int
    confidence: float


class ComponentStyle(TextStyle):
    background_color: str | None
    background_image: str | None
    border: str | None
    border_radius: str | None
    padding: str | None
    box_shadow: str | None
    css: str


class ScaleStep(TypedDict):
    value: str
    count: int


class Components(TypedDict):
    button_primary: ComponentStyle | None
    button_secondary: ComponentStyle | None
    input: ComponentStyle | None
    card: ComponentStyle | None


class StyleguideResponse(TypedDict):
    success: bool
    domain: str
    url: str
    method: Literal["computed", "css"]
    mode: Literal["light", "dark"] | None
    typography: dict[str, TextStyle]
    colors: list[BrandColor]
    spacing: list[ScaleStep]
    radii: list[ScaleStep]
    shadows: list[ScaleStep]
    fonts: list[BrandFont]
    components: Components
    warnings: list[str]
    cache_hit: bool


class ProductVariant(TypedDict):
    id: str | None
    name: str | None
    sku: str | None
    gtin: str | None
    price: float | None
    list_price: float | None
    currency: str | None
    availability: Availability | None
    options: dict[str, str]
    image: str | None
    url: str | None


class Product(TypedDict):
    name: str
    brand: str | None
    description: str | None
    price: float | None
    price_high: float | None
    list_price: float | None
    currency: str | None
    availability: Availability | None
    rating: float | None
    best_rating: float | None
    review_count: int | None
    sku: str | None
    gtin: str | None
    mpn: str | None
    images: list[str]
    variants: list[ProductVariant]


class ProductResponse(TypedDict):
    success: bool
    url: str
    is_product_page: bool
    product: Product | None
    sources: dict[str, ProductSource]
    reason: str | None
    warnings: list[str]


class SiteInfo(TypedDict):
    name: str
    description: str
    example: str


class SiteList(TypedDict):
    success: bool
    count: int
    parsers: list[SiteInfo]


class SiteResponse(TypedDict):
    success: bool
    url: str
    parser: str
    data: dict[str, Any]


class MonitorError(TypedDict):
    code: str
    message: str


class MonitorInfo(TypedDict):
    name: str
    target: MonitorTarget
    schedule: MonitorSchedule
    goal: str | None
    webhook_url: str | None
    monitor_id: str
    status: MonitorStatus
    created_at: int
    updated_at: int
    next_run_at: int | None
    last_run_at: int | None
    last_change_at: int | None
    baseline_at: int | None
    consecutive_failures: int
    last_error: MonitorError | None
    undelivered_events: int
    active_run_id: str | None


class MonitorDetail(MonitorInfo):
    snapshot: dict[str, Any] | None


class MonitorListResponse(TypedDict):
    monitors: list[MonitorInfo]
    total: int
    page: int
    limit: int
    has_next: bool


class Judgment(TypedDict):
    matters: bool
    reason: str


class MonitorRun(TypedDict):
    run_id: str
    monitor_id: str
    trigger: Literal["schedule", "manual"]
    status: RunStatus
    created_at: int
    started_at: int | None
    finished_at: int | None
    baseline: bool
    change_id: str | None
    judgment: Judgment | None
    error: MonitorError | None


class MonitorRunList(TypedDict):
    runs: list[MonitorRun]
    total: int
    page: int
    limit: int
    has_next: bool


class FieldChange(TypedDict):
    path: str
    change: Literal["added", "removed", "modified"]
    old: Any
    new: Any


class SearchHit(TypedDict):
    url: str
    title: str
    snippet: str


class MonitorChange(TypedDict):
    change_id: str
    monitor_id: str
    run_id: str
    detected_at: int
    target_type: Literal["page", "sitemap", "extract", "search"]
    summary: str
    added_count: int
    removed_count: int
    modified_count: int
    diff: str | None
    fields: list[FieldChange]
    added_urls: list[str]
    removed_urls: list[str]
    new_results: list[SearchHit]
    truncated: bool
    judgment: Judgment | None


class MonitorChangeList(TypedDict):
    changes: list[MonitorChange]
    total: int
    page: int
    limit: int
    has_next: bool


class MonitorOptions(TypedDict, total=False):
    schedule: MonitorSchedule
    goal: str | None
    webhook_url: str | None


class MonitorUpdate(MonitorOptions, total=False):
    name: str
    target: MonitorTarget
    status: MonitorStatus


class StyleguideOptions(TypedDict, total=False):
    url: str
    timeout: int
    cache_ttl: int


class BrandOptions(StyleguideOptions, total=False):
    email: str


class ProductOptions(TypedDict, total=False):
    wait_for_js: bool | None
    timeout: int
    headers: dict[str, str]
    cookies: dict[str, str]


class SiteOptions(TypedDict, total=False):
    parser: str
    limit: int


class MonitorFilter(TypedDict, total=False):
    status: MonitorStatus
    target_type: Literal["page", "sitemap", "extract", "search"]
    page: int
    limit: int


class PaperOptions(TypedDict, total=False):
    query: str
    limit: int


class RelatedPapersOptions(PaperOptions, total=False):
    mode: Literal["similar", "citations", "references"]


class _PageAction(TypedDict):
    type: ActionType


class PageAction(_PageAction, total=False):
    selector: str | None
    text: str | None
    direction: Literal["up", "down"] | None
    amount: int | None
    form_data: dict[str, str] | None


class Viewport(TypedDict):
    width: int
    height: int


class ClipRect(TypedDict):
    x: int
    y: int
    width: int
    height: int


class ScreenshotOptions(TypedDict, total=False):
    selector: str | None
    clip: ClipRect | None
    format: Literal["png", "jpeg", "webp"]
    quality: int | None
    settle_animations: bool


class PdfOptions(TypedDict, total=False):
    format: Literal["Letter", "Legal", "Tabloid", "A3", "A4", "A5"]
    landscape: bool


class DocumentOptions(TypedDict, total=False):
    pages: str | None
    ocr: OcrMode
    include_pages: bool


class _NetworkResponse(TypedDict):
    url: str
    method: str
    resource_type: str
    status: int
    headers: dict[str, str]
    content_type: str | None
    body: Any
    encoding: Literal["json", "text", "base64"] | None
    size: int | None
    truncated: bool


class NetworkResponse(_NetworkResponse, total=False):
    error: str


class DocumentPage(TypedDict):
    number: int
    title: str | None
    ocr: bool
    markdown: str


class DocumentInfo(TypedDict):
    format: str | None
    filename: str | None
    size_bytes: int
    title: str | None
    author: str | None
    subject: str | None
    keywords: str | None
    language: str | None
    created: str | None
    modified: str | None
    page_unit: str | None
    page_count: int | None
    pages_read: int | None
    ocr_pages: list[int]
    ocr_engine: str | None
    width: int | None
    height: int | None
    has_macros: bool
    pages: list[DocumentPage] | None


class FileOptions(TypedDict, total=False):
    formats: list[Format]
    pages: str | None
    ocr: OcrMode
    include_pages: bool
    only_main_content: bool


class FormatInfo(TypedDict):
    format: str
    extensions: list[str]
    mime_types: list[str]
    available: bool
    reason: str | None


class OcrInfo(TypedDict):
    local: bool
    llm: bool
    languages: list[str]
    max_pages: int


class ParseFormatsResponse(TypedDict):
    formats: list[FormatInfo]
    ocr: OcrInfo
    max_upload_bytes: int
    max_pages: int


class CrawlSettings(TypedDict):
    include_path_patterns: list[str] | None
    exclude_path_patterns: list[str] | None
    max_pages: int | None
    max_depth: int | None
    sitemap: SitemapMode | None
    ignore_query_parameters: bool | None
    strategy: Literal["bfs", "dfs", "best_first"] | None
    keywords: list[str] | None
    delay: float | None


class CrawlPreviewResponse(TypedDict):
    success: bool
    url: str
    settings: CrawlSettings


class ActiveCrawl(TypedDict):
    job_id: str
    url: str
    status: JobStatus
    pages_scraped: int
    max_pages: int
    max_depth: int
    created_at: int


class ActiveCrawlsResponse(TypedDict):
    crawls: list[ActiveCrawl]
    total: int


class JobError(TypedDict):
    url: str
    error: str
    code: str
    status_code: int | None
    at: int


class JobErrorsResponse(TypedDict):
    job_id: str
    status: JobStatus
    errors: list[JobError]
    total: int
    page: int
    limit: int
    has_next: bool


class CancelResponse(TypedDict):
    job_id: str
    status: str


class BatchScrapeOptions(TypedDict, total=False):
    include_metadata: bool
    wait_for_js: bool | None
    webhook_url: str | None
    webhook_events: list[WebhookEvent] | None
    max_concurrency: int | None
    ignore_invalid_urls: bool


class InvalidUrl(TypedDict):
    url: str
    error: str


class BatchScrapeResponse(TypedDict):
    job_id: str
    status: JobStatus
    total_urls: int
    invalid_urls: list[InvalidUrl]


class MapOptions(TypedDict, total=False):
    include_subdomains: bool
    limit: int
    search: str | None
    sitemap: SitemapMode | None
    include_path_patterns: list[str] | None
    exclude_path_patterns: list[str] | None
    ignore_query_parameters: bool
    include_metadata: bool


class MapLink(TypedDict):
    url: str
    title: str | None
    description: str | None
    lastmod: str | None


class MapResponse(TypedDict):
    success: bool
    url: str
    urls: list[str]
    scores: list[float] | None
    links: list[MapLink] | None
    total: int
    source: str
    error: str | None


class AgentStep(TypedDict):
    action: str
    url: str | None
    query: str | None
    reason: str
    tokens: int
    ok: bool
    elapsed_ms: int


class AgentResult(TypedDict):
    success: bool
    data: dict[str, Any] | None
    sources: list[str]
    steps: list[AgentStep]
    total_tokens: int
    error: str | None
    field_sources: dict[str, list[str]]
    partial: dict[str, Any] | None
    llm_tokens: int
    stop_reason: StopReason | None


class AgentJob(TypedDict):
    job_id: str
    status: JobStatus
    prompt: str
    created_at: int
    finished_at: int | None
    error: str | None


class AgentJobStatus(AgentJob):
    steps_taken: int
    result: AgentResult | None


class AgentJobList(TypedDict):
    jobs: list[AgentJob]
    total: int
    page: int
    limit: int
    has_next: bool


class AgentTrace(TypedDict):
    job_id: str
    status: JobStatus
    results: list[AgentStep]
    error: str | None
    page: int | None
    limit: int | None
    total_results: int | None
    has_next: bool | None
    error_count: int
    stop_reason: str | None


class AgentStepEvent(TypedDict):
    event: Literal["step"]
    id: int
    data: AgentStep


class AgentOutcome(TypedDict):
    job_id: str
    status: JobStatus
    steps: int
    error: str | None


class AgentEndEvent(TypedDict):
    event: Literal["completed", "failed", "cancelled"]
    data: AgentOutcome


AgentEvent = AgentStepEvent | AgentEndEvent


class BrowserSessionOptions(TypedDict, total=False):
    url: str | None
    formats: list[Format]
    timeout: int
    ttl: int | None
    idle_ttl: int | None
    profile: str | None
    save_profile: bool


class BrowserSessionPage(TypedDict):
    success: bool
    id: str
    title: str
    current_url: str
    markdown: str | None
    html: str | None
    text: str | None
    expires_at: int
    screenshot_url: str


class BrowserSessionInfo(TypedDict):
    id: str
    current_url: str
    created_at: int
    last_used_at: int
    expires_at: int
    idle_ttl: int
    busy: bool
    profile: str | None
    save_profile: bool


class BrowserSessionList(TypedDict):
    sessions: list[BrowserSessionInfo]
    total: int
    limit: int


class InteractOptions(TypedDict, total=False):
    mode: Literal["code", "ai"]
    actions: list[PageAction]
    prompt: str | None
    formats: list[Format]
    timeout: int
    url: str | None


class SessionInteractResponse(BrowserSessionPage):
    action_warnings: list[str]
    planned_actions: list[dict[str, Any]]


class BrowserSessionClosed(TypedDict):
    success: bool
    id: str
    profile_saved: bool


class _ProfileCookie(TypedDict):
    name: str
    value: str
    domain: str


class ProfileCookie(_ProfileCookie, total=False):
    path: str
    expires: float
    http_only: bool
    secure: bool
    same_site: Literal["Strict", "Lax", "None"]


class ProfileOptions(TypedDict, total=False):
    cookies: list[ProfileCookie]
    local_storage: dict[str, dict[str, str]]
    description: str


class ProfileInfo(TypedDict):
    name: str
    description: str
    domains: list[str]
    cookie_count: int
    local_storage_count: int
    size_bytes: int
    encrypted: bool
    in_use: bool
    created_at: int
    saved_at: int


class ProfileList(TypedDict):
    profiles: list[ProfileInfo]
    total: int
    page: int
    limit: int
    has_next: bool


class KeyOptions(TypedDict, total=False):
    scopes: list[str]
    allowed_domains: list[str]
    blocked_domains: list[str]
    rate_limit_rpm: int | None
    max_concurrency: int | None
    expires_in_days: float | None


class KeyInfo(TypedDict):
    id: str
    name: str
    scopes: list[str]
    allowed_domains: list[str]
    blocked_domains: list[str]
    rate_limit_rpm: int | None
    max_concurrency: int | None
    created_at: int
    expires_at: int | None
    expired: bool


class CreateKeyResponse(KeyInfo):
    key: str
    webhook_secret: str | None


class KeyListResponse(TypedDict):
    keys: list[KeyInfo]
    total: int
    available_scopes: list[str]


class ActivityFilter(TypedDict, total=False):
    key_id: str
    endpoint: str
    host: str
    status: int
    errors_only: bool
    tag: str
    page: int
    limit: int


class ActivityEntry(TypedDict):
    request_id: str
    timestamp: float
    method: str
    endpoint: str
    status: int
    duration_ms: float
    key_id: str | None
    target_hosts: list[str]
    cache_hit: bool
    tags: list[str]


class ActivityResponse(TypedDict):
    requests: list[ActivityEntry]
    total: int
    page: int
    limit: int
    has_next: bool


class QueueStatus(TypedDict):
    worker_running: bool
    waiting: int | None
    jobs: dict[str, dict[str, int]]


class DeliveryFilter(TypedDict, total=False):
    job_id: str
    status: DeliveryStatus
    page: int
    limit: int


class DeliveryAttempt(TypedDict):
    at: int
    status_code: int | None
    error: str | None
    duration_ms: float


class WebhookDelivery(TypedDict):
    id: str
    target: str
    status: DeliveryStatus
    attempts: list[DeliveryAttempt]
    created_at: int
    next_attempt_at: int | None
    payload: dict[str, Any]


class DeliveryListResponse(TypedDict):
    deliveries: list[WebhookDelivery]
    total: int
    page: int
    limit: int
    has_next: bool


class TestWebhookResponse(DeliveryAttempt):
    delivered: bool
    signed: bool


class ReadOptions(TypedDict, total=False):
    format: Literal["markdown", "html", "text"]
    selector: str
    exclude: str
    main: bool
    js: bool
    timeout: int
    cache_ttl: int
    session: str


class SearchTextOptions(TypedDict, total=False):
    num: int
    page: int
    site: list[str]
    time_range: Literal["day", "week", "month", "year"]
    region: str
    read: bool
