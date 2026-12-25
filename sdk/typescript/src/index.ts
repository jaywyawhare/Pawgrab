import type {
  ActiveCrawlsResponse,
  ActivityFilter,
  ActivityResponse,
  AgentEvent,
  AgentJob,
  AgentJobList,
  AgentJobStatus,
  AgentResponse,
  AgentTrace,
  AnswerOptions,
  AnswerResponse,
  BatchScrapeOptions,
  BatchScrapeResponse,
  BrandRequest,
  BrandResponse,
  BrowserSessionClosed,
  BrowserSessionInfo,
  BrowserSessionList,
  BrowserSessionOptions,
  BrowserSessionPage,
  CancelResponse,
  CrawlPreviewResponse,
  CrawlSettings,
  CreateKeyResponse,
  DeliveryFilter,
  DeliveryListResponse,
  DocumentInfo,
  DocumentOptions,
  FileOptions,
  Format,
  InteractOptions,
  JobErrorsResponse,
  JobStatus,
  KeyListResponse,
  KeyOptions,
  Logo,
  LogoOptions,
  MapOptions,
  MapResponse,
  MonitorChangeList,
  MonitorDetail,
  MonitorFilter,
  MonitorInfo,
  MonitorListResponse,
  MonitorOptions,
  MonitorRun,
  MonitorRunList,
  MonitorTarget,
  MonitorUpdate,
  NetworkResponse,
  PageAction,
  PageOutputOptions,
  PageOutputs,
  PaperOptions,
  PaperResponse,
  ParseFormatsResponse,
  PdfOptions,
  ProductOptions,
  ProductResponse,
  ProfileInfo,
  ProfileList,
  ProfileOptions,
  QueueStatus,
  RawBody,
  ReadOptions,
  RelatedPapersOptions,
  RelatedPapersResponse,
  ScreenshotOptions,
  SearchResponse,
  SearchTextOptions,
  SessionInteractResponse,
  SiteList,
  SiteOptions,
  SiteResponse,
  SitemapMode,
  StyleguideRequest,
  StyleguideResponse,
  TestWebhookResponse,
  Viewport,
  WebhookDelivery,
  WebhookEvent,
} from "./types";

export * from "./types";

export interface ScrapeOptions extends PageOutputOptions {
  formats?: Format[];
  wait_for_js?: boolean | null;
  timeout?: number;
  include_metadata?: boolean;
  summary?: boolean;
  question?: string | null;
  highlights?: boolean;
  actions?: PageAction[] | null;
  css_selector?: string | null;
  excluded_tags?: string[] | null;
  excluded_selector?: string | null;
  follow_next?: number;
  session_id?: string | null;
  cache_ttl?: number | null;
  raw_html?: boolean;
  raw_base64?: boolean;
  image_dimensions?: boolean;
  headers?: Record<string, string> | null;
  cookies?: Record<string, string> | null;
  viewport?: Viewport | null;
  mobile?: boolean;
  color_scheme?: "light" | "dark" | null;
  wait_until?: "domcontentloaded" | "load" | "networkidle" | null;
  wait_for_selector?: string | null;
  block_popups?: boolean;
  block_ads?: boolean;
  screenshot?: boolean;
  screenshot_fullpage?: boolean;
  screenshot_options?: ScreenshotOptions | null;
  pdf?: boolean;
  pdf_options?: PdfOptions | null;
  network_urls?: string[] | null;
  document?: DocumentOptions | null;
  profile?: string | null;
  only_main_content?: boolean;
  word_count_threshold?: number | null;
  content_filter?: "pruning" | "bm25" | null;
  content_filter_query?: string | null;
  citations?: boolean;
  fit_markdown_query?: string | null;
  fit_markdown_top_k?: number;
  llm_ready?: boolean;
  monitor?: boolean;
  monitor_ttl?: number | null;
  browser_type?: "chromium" | "firefox" | "webkit" | null;
  geolocation?: Record<string, number> | null;
  text_mode?: boolean;
  scroll_to_bottom?: boolean;
  capture_network?: boolean;
  capture_console?: boolean;
  capture_mhtml?: boolean;
  capture_ssl?: boolean;
  capture_websocket?: boolean;
  extract_media?: boolean;
  [key: string]: unknown;
}

export interface ScrapeResponse extends PageOutputs {
  success: boolean;
  url: string;
  markdown?: string | null;
  html?: string | null;
  text?: string | null;
  json_data?: unknown[] | null;
  metadata?: Record<string, unknown> | null;
  summary?: string | null;
  answer?: string | null;
  highlights?: string[] | null;
  raw_html?: string | null;
  raw_base64?: RawBody | null;
  warnings?: string[];
  error?: string | null;
  csv_data?: string | null;
  xml_data?: string | null;
  screenshot_base64?: string | null;
  pdf_base64?: string | null;
  diff?: unknown;
  screenshot_diff?: Record<string, unknown> | null;
  network_requests?: Array<Record<string, unknown>> | null;
  network_responses?: NetworkResponse[] | null;
  console_logs?: Array<Record<string, unknown>> | null;
  mhtml_base64?: string | null;
  media?: Record<string, unknown> | null;
  ssl_certificate?: Record<string, unknown> | null;
  websocket_messages?: Array<Record<string, unknown>> | null;
  cache_hit?: boolean;
  document?: DocumentInfo | null;
  [key: string]: unknown;
}

export interface ParseOptions extends PageOutputOptions {
  url?: string | null;
  formats?: Format[];
  css_selector?: string | null;
  excluded_tags?: string[] | null;
  excluded_selector?: string | null;
  word_count_threshold?: number | null;
  content_filter?: "pruning" | "bm25" | null;
  content_filter_query?: string | null;
}

export interface ParseResponse extends PageOutputs {
  success: boolean;
  markdown?: string | null;
  html?: string | null;
  text?: string | null;
  json_data?: Array<Record<string, unknown>> | null;
  csv_data?: string | null;
  xml_data?: string | null;
  title?: string | null;
  warnings?: string[];
  error?: string | null;
}

export interface FileParseResponse extends ParseResponse {
  document: DocumentInfo;
}

export interface AgentOptions {
  urls?: string[];
  schema?: Record<string, unknown> | null;
  effort?: "low" | "medium" | "high";
  max_steps?: number | null;
  allowed_domains?: string[];
  timeout?: number;
  only_urls?: boolean;
  max_tokens?: number | null;
  max_seconds?: number | null;
}

export interface AgentJobOptions extends AgentOptions {
  webhook_url?: string | null;
}

export interface SearchOptions {
  num_results?: number;
  formats?: Format[];
  include_metadata?: boolean;
  page?: number;
  time_range?: "day" | "week" | "month" | "year" | null;
  safesearch?: 0 | 1 | 2;
  region?: string;
  prefer_index?: boolean;
  queries?: string[];
  vertical?: "web" | "news" | "papers" | "developer" | "government";
  developer_types?: Array<"repos" | "issues" | "questions" | "packages" | "docs">;
  from_date?: string | null;
  to_date?: string | null;
  sort?: "relevance" | "date";
  highlights?: boolean;
  highlight_chars?: number;
  include_domains?: string[] | null;
  exclude_domains?: string[] | null;
  scrape?: boolean;
  category?: "general" | "news" | "images" | "videos";
}

export interface CrawlOptions {
  max_pages?: number;
  max_depth?: number;
  strategy?: "bfs" | "dfs" | "best_first";
  allowed_domains?: string[] | null;
  blocked_domains?: string[] | null;
  include_path_patterns?: string[] | null;
  exclude_path_patterns?: string[] | null;
  keywords?: string[] | null;
  include_metadata?: boolean;
  webhook_url?: string | null;
  webhook_events?: WebhookEvent[] | null;
  resume_job_id?: string | null;
  formats?: Format[];
  prompt?: string | null;
  scrape_options?: ScrapeOptions;
  sitemap?: SitemapMode | null;
  ignore_query_parameters?: boolean;
  dedupe_similar_urls?: boolean;
  delay?: number | null;
  max_concurrency?: number | null;
  max_duration?: number | null;
  profile?: string | null;
}

export interface CrawlJob {
  job_id: string;
  status: JobStatus;
  url?: string;
  settings?: CrawlSettings | null;
}

export interface CrawlStatus extends CrawlJob, ResultPage<ScrapeResponse> {
  pages_scraped: number;
}

export interface BatchExtractOptions {
  strategy?: "llm" | "css" | "xpath" | "regex";
  prompt?: string | null;
  json_schema?: Record<string, unknown> | null;
  schema_hint?: Record<string, unknown> | null;
  selectors?: Record<string, unknown> | null;
  xpath_queries?: Record<string, string> | null;
  patterns?: Record<string, string> | string | null;
  webhook_url?: string | null;
}

export interface BatchJob {
  job_id: string;
  status: CrawlJob["status"];
  total_urls: number;
}

interface ResultPage<T> {
  results: T[];
  error?: string | null;
  page: number;
  total_results: number;
  has_next: boolean;
  error_count: number;
  stop_reason: string | null;
}

export interface BatchStatus extends BatchJob, ResultPage<ScrapeResponse> {
  urls_scraped: number;
}

export interface BatchExtractStatus extends BatchJob, ResultPage<Record<string, unknown>> {
  urls_extracted: number;
}

export class PawgrabError extends Error {
  readonly code: string | null;
  readonly status: number;

  constructor(message: string, status: number, code: string | null) {
    super(message);
    this.name = "PawgrabError";
    this.status = status;
    this.code = code;
  }
}

/** Read PAWGRAB_API_KEY, if the runtime has a process environment. */
function envApiKey(): string | undefined {
  return (globalThis as { process?: { env?: Record<string, string | undefined> } }).process?.env?.PAWGRAB_API_KEY;
}

const DEFAULT_TIMEOUT_MS = 120_000;
const DEEP_ANSWER_MS = 150_000;
const TIMEOUT_MARGIN_MS = 30_000;
const RECONNECT_MS = 1000;

/** Milliseconds to wait for a reply, longer than the default when the request gives the server more time. */
function patience(options: object): number {
  const { timeout, max_seconds, depth } = options as { timeout?: number | null; max_seconds?: number | null; depth?: string };
  const serverMs = Math.max(timeout ?? 0, (max_seconds ?? 0) * 1000, depth === "deep" ? DEEP_ANSWER_MS : 0);
  return serverMs ? Math.max(DEFAULT_TIMEOUT_MS, serverMs + TIMEOUT_MARGIN_MS) : DEFAULT_TIMEOUT_MS;
}

/** Pair each given value with its name, once per item of a list. */
function givenPairs(values: object): string[][] {
  return Object.entries(values).flatMap(([name, value]) => [value ?? []].flat().map((item) => [name, String(item)]));
}

/** Write the given values as a query string. */
function queryString(values: object): string {
  const given = givenPairs(values);
  return given.length ? `?${new URLSearchParams(given)}` : "";
}

/** Yield the lines of a streamed reply. */
async function* readLines(res: Response): AsyncGenerator<string> {
  if (!res.body) return;
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let rest = "";
  try {
    for (let chunk = await reader.read(); !chunk.done; chunk = await reader.read()) {
      const text = decoder.decode(chunk.value, { stream: true });
      rest += text;
      if (!text.includes("\n")) continue;
      const lines = rest.split("\n");
      rest = lines.pop() ?? "";
      yield* lines;
    }
    if (rest) yield rest;
  } finally {
    await reader.cancel().catch(() => undefined);
  }
}

/** Yield the server-sent events of a streamed reply. */
async function* readEvents(res: Response): AsyncGenerator<AgentEvent> {
  let fields: Record<string, string> = {};
  for await (const line of readLines(res)) {
    if (line) {
      const [name] = line.split(": ", 1);
      fields[name] = line.slice(name.length + 2);
      continue;
    }
    const { event, id, data } = fields;
    if (data) yield { event, ...(id ? { id: Number(id) } : {}), data: JSON.parse(data) } as AgentEvent;
    fields = {};
  }
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/** Read a job until it is neither queued nor running. */
async function poll<T extends { status: string }>(read: () => Promise<T>, pollMs: number): Promise<T> {
  let job = await read();
  while (["queued", "in_progress", "running"].includes(job.status)) {
    await sleep(pollMs);
    job = await read();
  }
  return job;
}

function apiError(res: Response, data: unknown): PawgrabError {
  const { error, code } = data as { error?: string; code?: string };
  return new PawgrabError(error ?? `Request failed (${res.status})`, res.status, code ?? null);
}

/** A path with an id or name below it. */
function itemPath(prefix: string, id: string): string {
  return `${prefix}/${encodeURIComponent(id)}`;
}

function idempotent(key?: string): Record<string, string> {
  return key ? { "Idempotency-Key": key } : {};
}

export interface ClientOptions {
  tags?: string[];
}

export class PawgrabClient {
  private readonly baseUrl: string;
  private readonly apiKey: string | null;
  private readonly tags: string;

  constructor(baseUrl = "http://localhost:8000", apiKey: string | null = null, options: ClientOptions = {}) {
    this.baseUrl = baseUrl.replace(/\/$/, "");
    this.apiKey = apiKey || envApiKey() || null;
    this.tags = (options.tags ?? []).join(",");
  }

  private async send(
    path: string,
    body?: unknown,
    method = body === undefined ? "GET" : "POST",
    extraHeaders: Record<string, string> = {},
    waitMs = patience(body ?? {}),
  ): Promise<Response> {
    const headers = { ...extraHeaders };
    if (this.apiKey) headers["Authorization"] = `Bearer ${this.apiKey}`;
    if (this.tags) headers["X-Pawgrab-Tags"] = this.tags;
    const isForm = body instanceof FormData;
    if (body !== undefined && !isForm) headers["Content-Type"] = "application/json";

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), waitMs);
    try {
      return await fetch(`${this.baseUrl}${path}`, {
        method,
        headers,
        body: body === undefined || isForm ? body : JSON.stringify(body),
        signal: controller.signal,
      });
    } finally {
      clearTimeout(timer);
    }
  }

  /** Send a request whose reply is not JSON, and check that it succeeded. */
  private async fetchRaw(path: string, headers: Record<string, string> = {}, waitMs?: number): Promise<Response> {
    const res = await this.send(path, undefined, "GET", headers, waitMs);
    if (!res.ok) throw apiError(res, await res.json().catch(() => ({})));
    return res;
  }

  private async request<T>(path: string, body?: unknown, method?: string, headers?: Record<string, string>): Promise<T> {
    const res = await this.send(path, body, method, headers);
    const data = await res.json().catch(() => ({}));
    const isUnhealthyReport = path === "/health" && "checks" in (data as object);
    if (!res.ok && !isUnhealthyReport) throw apiError(res, data);
    return data as T;
  }

  /** Yield the records of a download, one per line. */
  private async *records<T>(path: string): AsyncGenerator<T> {
    for await (const line of readLines(await this.fetchRaw(path))) yield JSON.parse(line);
  }

  async health(): Promise<Record<string, unknown>> {
    return this.request("/health");
  }

  async scrape(url: string, options: ScrapeOptions = {}): Promise<ScrapeResponse> {
    return this.request("/scrape", { url, ...options });
  }

  /** Run raw HTML through the extraction pipeline without fetching. */
  async parse(html: string, options: ParseOptions = {}): Promise<ParseResponse> {
    return this.request("/parse", { html, ...options });
  }

  /** Start a crawl; idempotencyKey makes a repeated call within a day return the first job. */
  async crawl(url: string, options: CrawlOptions = {}, idempotencyKey?: string): Promise<CrawlJob> {
    return this.request("/crawl", { url, ...options }, "POST", idempotent(idempotencyKey));
  }

  async crawlStatus(jobId: string, page = 1, limit = 50): Promise<CrawlStatus> {
    return this.request(`${itemPath("/crawl", jobId)}${queryString({ page, limit })}`);
  }

  /** Ask a running crawl to stop. */
  async cancelCrawl(jobId: string): Promise<CancelResponse> {
    return this.request(itemPath("/crawl", jobId), undefined, "DELETE");
  }

  /** Start a crawl, poll until it finishes, and return it with every page of results. */
  async crawlAndWait(url: string, options: CrawlOptions = {}, pollMs = 2000): Promise<CrawlStatus> {
    const { job_id } = await this.crawl(url, options);
    const status = await poll(() => this.crawlStatus(job_id), pollMs);
    const results = [...status.results];
    for (let next = status; next.has_next; ) {
      next = await this.crawlStatus(job_id, next.page + 1);
      results.push(...next.results);
    }
    return { ...status, results };
  }

  async batchScrape(urls: string[], options: BatchScrapeOptions = {}, idempotencyKey?: string): Promise<BatchScrapeResponse> {
    return this.request("/batch/scrape", { urls, ...options }, "POST", idempotent(idempotencyKey));
  }

  async batchStatus(jobId: string, page = 1, limit = 50): Promise<BatchStatus> {
    return this.request(`${itemPath("/batch", jobId)}${queryString({ page, limit })}`);
  }

  /** Ask a running batch scrape to stop; finished results are kept. */
  async cancelBatch(jobId: string): Promise<CancelResponse> {
    return this.request(itemPath("/batch", jobId), undefined, "DELETE");
  }

  /** Start a batch extraction; its strategy needs prompt (llm), selectors (css), xpath_queries (xpath) or patterns (regex). */
  async batchExtract(urls: string[], options: BatchExtractOptions, idempotencyKey?: string): Promise<BatchJob> {
    return this.request("/batch/extract", { urls, ...options }, "POST", idempotent(idempotencyKey));
  }

  async batchExtractStatus(jobId: string, page = 1, limit = 50): Promise<BatchExtractStatus> {
    return this.request(`${itemPath("/batch/extract", jobId)}${queryString({ page, limit })}`);
  }

  /** Ask a running batch extraction to stop; finished results are kept. */
  async cancelBatchExtract(jobId: string): Promise<CancelResponse> {
    return this.request(itemPath("/batch/extract", jobId), undefined, "DELETE");
  }

  /** Search the web, news, papers, developer sources or government sites and scrape the results. */
  async search(query: string, options: SearchOptions = {}): Promise<SearchResponse> {
    return this.request("/search", { query, ...options });
  }

  /** Navigate and search until the prompt (and optional JSON schema) is satisfied. */
  async agent(prompt: string, options: AgentOptions = {}): Promise<AgentResponse> {
    return this.request("/agent", { prompt, ...options });
  }

  /** Discover the URLs of a site. */
  async map(url: string, options: MapOptions = {}): Promise<MapResponse> {
    return this.request("/map", { url, ...options });
  }

  /** Search the web and answer a question with numbered citations. */
  async answer(question: string, options: AnswerOptions = {}): Promise<AnswerResponse> {
    return this.request("/answer", { question, ...options });
  }

  /** Look up a research paper by arxiv:, doi:, pmid:, pmcid: or openalex: id or link, or search inside it with query. */
  async paper(id: string, options: PaperOptions = {}): Promise<PaperResponse> {
    return this.request(`/papers${queryString({ id, ...options })}`);
  }

  /** Find papers similar to a paper, citing it or cited by it. */
  async relatedPapers(id: string, options: RelatedPapersOptions = {}): Promise<RelatedPapersResponse> {
    return this.request(`/papers/related${queryString({ id, ...options })}`);
  }

  /** Read a brand's name, logos, colors, fonts and contact details from its website. */
  async brand(target: BrandRequest): Promise<BrandResponse> {
    return this.request("/brand", target);
  }

  /** Read a page's typography, colors, spacing and component styles. */
  async styleguide(target: StyleguideRequest): Promise<StyleguideResponse> {
    return this.request("/styleguide", target);
  }

  /** Download the image that best represents a domain. */
  async logo(domain: string, options: LogoOptions = {}): Promise<Logo> {
    const res = await this.fetchRaw(`${itemPath("/logo", domain)}${queryString(options)}`);
    return {
      data: new Uint8Array(await res.arrayBuffer()),
      content_type: res.headers.get("content-type") ?? "",
      type: res.headers.get("x-logo-type") as Logo["type"],
      source: res.headers.get("x-logo-source") ?? "",
      background: res.headers.get("x-logo-background") as Logo["background"],
    };
  }

  /** Read a product page's price, stock, rating, images and variants. */
  async product(url: string, options: ProductOptions = {}): Promise<ProductResponse> {
    return this.request("/product", { url, ...options });
  }

  /** List the sites that have a structured parser. */
  async listSites(): Promise<SiteList> {
    return this.request("/extract/sites");
  }

  /** Read a page of a supported site as structured fields. */
  async extractSite(url: string, options: SiteOptions = {}): Promise<SiteResponse> {
    return this.request("/extract/site", { url, ...options });
  }

  /** Watch a page, a sitemap, extracted fields or a web search; the first run stores the baseline. */
  async createMonitor(name: string, target: MonitorTarget, options: MonitorOptions = {}, idempotencyKey?: string): Promise<MonitorInfo> {
    return this.request("/monitors", { name, target, ...options }, "POST", idempotent(idempotencyKey));
  }

  /** List the monitors, newest first. */
  async listMonitors(filter: MonitorFilter = {}): Promise<MonitorListResponse> {
    return this.request(`/monitors${queryString(filter)}`);
  }

  async getMonitor(monitorId: string, includeSnapshot = false): Promise<MonitorDetail> {
    return this.request(`${itemPath("/monitors", monitorId)}${queryString({ include_snapshot: includeSnapshot })}`);
  }

  /** Change, pause or resume a monitor; null removes goal or webhook_url. */
  async updateMonitor(monitorId: string, changes: MonitorUpdate): Promise<MonitorInfo> {
    return this.request(itemPath("/monitors", monitorId), changes, "PATCH");
  }

  /** Delete a monitor with its history. */
  async deleteMonitor(monitorId: string): Promise<{ success: boolean; message: string }> {
    return this.request(itemPath("/monitors", monitorId), undefined, "DELETE");
  }

  /** Run a monitor now, or get the run that is not finished yet. */
  async runMonitor(monitorId: string): Promise<MonitorRun> {
    return this.request(`${itemPath("/monitors", monitorId)}/run`, undefined, "POST");
  }

  async listMonitorRuns(monitorId: string, page = 1, limit = 25): Promise<MonitorRunList> {
    return this.request(`${itemPath("/monitors", monitorId)}/runs${queryString({ page, limit })}`);
  }

  async getMonitorRun(monitorId: string, runId: string): Promise<MonitorRun> {
    return this.request(`${itemPath("/monitors", monitorId)}/runs/${encodeURIComponent(runId)}`);
  }

  /** Poll until a monitor run finishes; its change_id is set when it found a change. */
  async waitForMonitorRun(monitorId: string, runId: string, pollMs = 2000): Promise<MonitorRun> {
    return poll(() => this.getMonitorRun(monitorId, runId), pollMs);
  }

  /** List a monitor's latest changes with their diffs, newest first. */
  async listMonitorChanges(monitorId: string, page = 1, limit = 25): Promise<MonitorChangeList> {
    return this.request(`${itemPath("/monitors", monitorId)}/changes${queryString({ page, limit })}`);
  }

  /** Show the crawl settings a prompt would produce, without crawling. */
  async previewCrawl(url: string, prompt: string): Promise<CrawlPreviewResponse> {
    return this.request("/crawl/preview", { url, prompt });
  }

  /** List the crawls that are queued or running, newest first. */
  async listActiveCrawls(limit = 50): Promise<ActiveCrawlsResponse> {
    return this.request(`/crawl/active${queryString({ limit })}`);
  }

  /** List the pages of a crawl that failed or were refused. */
  async crawlErrors(jobId: string, page = 1, limit = 100): Promise<JobErrorsResponse> {
    return this.request(`${itemPath("/crawl", jobId)}/errors${queryString({ page, limit })}`);
  }

  /** Stream every result stored so far, one page at a time. */
  downloadCrawl(jobId: string): AsyncGenerator<ScrapeResponse> {
    return this.records(`${itemPath("/crawl", jobId)}/download`);
  }

  /** List the URLs of a batch scrape that failed or were skipped as invalid. */
  async batchErrors(jobId: string, page = 1, limit = 100): Promise<JobErrorsResponse> {
    return this.request(`${itemPath("/batch", jobId)}/errors${queryString({ page, limit })}`);
  }

  /** Stream every result stored so far, one URL at a time. */
  downloadBatch(jobId: string): AsyncGenerator<ScrapeResponse> {
    return this.records(`${itemPath("/batch", jobId)}/download`);
  }

  /** List the URLs of a batch extraction that failed. */
  async batchExtractErrors(jobId: string, page = 1, limit = 100): Promise<JobErrorsResponse> {
    return this.request(`${itemPath("/batch/extract", jobId)}/errors${queryString({ page, limit })}`);
  }

  /** Stream every result stored so far, one URL at a time. */
  downloadBatchExtract(jobId: string): AsyncGenerator<Record<string, unknown>> {
    return this.records(`${itemPath("/batch/extract", jobId)}/download`);
  }

  /** Convert a document such as a PDF, Office file, e-book, e-mail or image; the name tells text formats such as CSV and Markdown apart. */
  async parseFile(file: Blob | ArrayBuffer | Uint8Array, filename: string, options: FileOptions = {}): Promise<FileParseResponse> {
    const form = new FormData();
    form.append("file", file instanceof Blob ? file : new Blob([file as BlobPart]), filename);
    for (const [name, value] of givenPairs(options)) form.append(name, value);
    return this.request("/parse/file", form);
  }

  /** List the document formats the server can convert, its OCR engines and its limits. */
  async parseFormats(): Promise<ParseFormatsResponse> {
    return this.request("/parse/formats");
  }

  /** Queue a run of the agent; waitForAgentJob returns its result. */
  async startAgentJob(prompt: string, options: AgentJobOptions = {}, idempotencyKey?: string): Promise<AgentJob> {
    return this.request("/agent/jobs", { prompt, ...options }, "POST", idempotent(idempotencyKey));
  }

  /** List the agent jobs, newest first. */
  async listAgentJobs(page = 1, limit = 50): Promise<AgentJobList> {
    return this.request(`/agent/jobs${queryString({ page, limit })}`);
  }

  /** Get an agent job's status and, once it has ended, its result. */
  async getAgentJob(jobId: string): Promise<AgentJobStatus> {
    return this.request(itemPath("/agent/jobs", jobId));
  }

  /** Get the steps an agent job has taken so far. */
  async getAgentJobTrace(jobId: string, page = 1, limit = 50): Promise<AgentTrace> {
    return this.request(`${itemPath("/agent/jobs", jobId)}/trace${queryString({ page, limit })}`);
  }

  /** Stream an agent job's steps as they end, then its outcome; lastEventId skips the steps already seen. */
  async *agentJobEvents(jobId: string, lastEventId = 0): AsyncGenerator<AgentEvent> {
    for (;;) {
      const res = await this.fetchRaw(`${itemPath("/agent/jobs", jobId)}/events`, { "Last-Event-ID": String(lastEventId) });
      for await (const event of readEvents(res)) {
        yield event;
        if (event.event !== "step") return;
        lastEventId = event.id;
      }
      await sleep(RECONNECT_MS);
    }
  }

  /** Cancel a queued or running agent job; its steps stay readable. */
  async cancelAgentJob(jobId: string): Promise<CancelResponse> {
    return this.request(itemPath("/agent/jobs", jobId), undefined, "DELETE");
  }

  /** Poll until an agent job ends, then return it with its result. */
  async waitForAgentJob(jobId: string, pollMs = 2000): Promise<AgentJobStatus> {
    return poll(() => this.getAgentJob(jobId), pollMs);
  }

  /** Open a browser session, on a page or blank, optionally with a saved profile. */
  async createBrowserSession(options: BrowserSessionOptions = {}): Promise<BrowserSessionPage> {
    return this.request("/browser/sessions", options);
  }

  /** List the open browser sessions, newest first. */
  async listBrowserSessions(): Promise<BrowserSessionList> {
    return this.request("/browser/sessions");
  }

  /** Get a browser session's current URL and expiry without extending its idle time. */
  async getBrowserSession(sessionId: string): Promise<BrowserSessionInfo> {
    return this.request(itemPath("/browser/sessions", sessionId));
  }

  /** Open a url, then run actions, or a prompt with mode "ai", and return the page as it is afterwards. */
  async interactBrowserSession(sessionId: string, options: InteractOptions = {}): Promise<SessionInteractResponse> {
    return this.request(`${itemPath("/browser/sessions", sessionId)}/interact`, options);
  }

  /** Get a PNG screenshot of a browser session's page. */
  async screenshotBrowserSession(sessionId: string): Promise<Uint8Array> {
    const res = await this.fetchRaw(`${itemPath("/browser/sessions", sessionId)}/screenshot`);
    return new Uint8Array(await res.arrayBuffer());
  }

  /** End a browser session, saving its profile if it was opened with save_profile. */
  async deleteBrowserSession(sessionId: string): Promise<BrowserSessionClosed> {
    return this.request(itemPath("/browser/sessions", sessionId), undefined, "DELETE");
  }

  /** List the saved browser profiles, latest saved first. */
  async listProfiles(page = 1, limit = 50): Promise<ProfileList> {
    return this.request(`/browser/profiles${queryString({ page, limit })}`);
  }

  /** Create or replace a browser profile from cookies and local storage. */
  async saveProfile(name: string, options: ProfileOptions): Promise<ProfileInfo> {
    return this.request(itemPath("/browser/profiles", name), options, "PUT");
  }

  /** Get a browser profile's sites, counts and save time; its secrets are never returned. */
  async getProfile(name: string): Promise<ProfileInfo> {
    return this.request(itemPath("/browser/profiles", name));
  }

  /** Delete a browser profile with its cookies and storage. */
  async deleteProfile(name: string): Promise<{ success: boolean; name: string }> {
    return this.request(itemPath("/browser/profiles", name), undefined, "DELETE");
  }

  /** Create an API key; needs the admin key. The new key is returned only here. */
  async createKey(name: string, options: KeyOptions = {}): Promise<CreateKeyResponse> {
    return this.request("/keys", { name, ...options });
  }

  /** List the API keys, newest first, and the scopes a key can have; needs the admin key. */
  async listKeys(): Promise<KeyListResponse> {
    return this.request("/keys");
  }

  /** Revoke an API key and cancel its running jobs; needs the admin key. */
  async revokeKey(keyId: string): Promise<{ success: boolean; id: string }> {
    return this.request(itemPath("/keys", keyId), undefined, "DELETE");
  }

  /** List recent requests to the server, newest first. */
  async listActivity(filter: ActivityFilter = {}): Promise<ActivityResponse> {
    return this.request(`/activity${queryString(filter)}`);
  }

  /** Get whether a worker is running and how many jobs are in each status. */
  async queueStatus(): Promise<QueueStatus> {
    return this.request("/queue/status");
  }

  /** List the webhook deliveries of the last seven days, newest first. */
  async listWebhookDeliveries(filter: DeliveryFilter = {}): Promise<DeliveryListResponse> {
    return this.request(`/webhooks/deliveries${queryString(filter)}`);
  }

  /** Get a webhook delivery with its payload and attempts. */
  async getWebhookDelivery(deliveryId: string): Promise<WebhookDelivery> {
    return this.request(itemPath("/webhooks/deliveries", deliveryId));
  }

  /** Send a webhook delivery again now, with the same payload and id. */
  async redeliverWebhook(deliveryId: string): Promise<WebhookDelivery> {
    return this.request(`${itemPath("/webhooks/deliveries", deliveryId)}/redeliver`, undefined, "POST");
  }

  /** Send a sample payload to a URL and report what the receiver answered. */
  async testWebhook(url: string): Promise<TestWebhookResponse> {
    return this.request("/webhooks/test", { url });
  }

  /** Read a page as Markdown, HTML or plain text. */
  async read(url: string, options: ReadOptions = {}): Promise<string> {
    const target = encodeURIComponent(url.includes("://") ? url : `https://${url}`);
    const query = Object.fromEntries(Object.entries(options).map(([name, value]) => [`_${name}`, value]));
    return (await this.fetchRaw(`/r/${target}${queryString(query)}`, {}, patience(options))).text();
  }

  /** Search the web and return the results as one Markdown text; read adds the Markdown of each result page. */
  async searchText(query: string, options: SearchTextOptions = {}): Promise<string> {
    return (await this.fetchRaw(`${itemPath("/s", query)}${queryString(options)}`)).text();
  }
}

export default PawgrabClient;
