export type Format = "markdown" | "html" | "text" | "json" | "csv" | "xml";

export interface ScrapeOptions {
  formats?: Format[];
  wait_for_js?: boolean | null;
  timeout?: number;
  include_metadata?: boolean;
  summary?: boolean;
  question?: string | null;
  highlights?: boolean;
  actions?: Array<Record<string, unknown>>;
  css_selector?: string | null;
  excluded_tags?: string[] | null;
  excluded_selector?: string | null;
  follow_next?: number;
  session_id?: string | null;
  cache_ttl?: number | null;
  [key: string]: unknown;
}

export interface ScrapeResponse {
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
  warnings?: string[];
  error?: string | null;
  [key: string]: unknown;
}

export interface ParseOptions {
  url?: string | null;
  formats?: Format[];
  css_selector?: string | null;
  excluded_tags?: string[] | null;
  excluded_selector?: string | null;
}

export interface AgentOptions {
  urls?: string[];
  schema?: Record<string, unknown> | null;
  effort?: "low" | "medium" | "high";
  max_steps?: number | null;
  allowed_domains?: string[];
  timeout?: number;
}

export interface AgentResponse {
  success: boolean;
  data?: Record<string, unknown> | null;
  sources: string[];
  steps: Array<Record<string, unknown>>;
  total_tokens: number;
  error?: string | null;
}

export interface SearchOptions {
  num_results?: number;
  formats?: Format[];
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
  resume_job_id?: string | null;
  formats?: Format[];
}

export interface CrawlJob {
  job_id: string;
  status: "queued" | "in_progress" | "completed" | "failed" | "cancelled";
  url?: string;
}

export interface CrawlStatus extends CrawlJob, ResultPage<ScrapeResponse> {
  pages_scraped: number;
}

export interface BatchScrapeOptions {
  formats?: Format[];
  include_metadata?: boolean;
  wait_for_js?: boolean | null;
  webhook_url?: string | null;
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
}

export interface BatchStatus extends BatchJob, ResultPage<ScrapeResponse> {
  urls_scraped: number;
}

export interface BatchExtractStatus extends BatchJob, ResultPage<Record<string, unknown>> {
  urls_extracted: number;
}

export interface CancelResponse {
  job_id: string;
  status: string;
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

export class PawgrabClient {
  private readonly baseUrl: string;
  private readonly apiKey: string | null;

  constructor(baseUrl = "http://localhost:8000", apiKey: string | null = null) {
    this.baseUrl = baseUrl.replace(/\/$/, "");
    this.apiKey = apiKey || envApiKey() || null;
  }

  private async request<T>(path: string, body?: unknown, method = body === undefined ? "GET" : "POST"): Promise<T> {
    const headers: Record<string, string> = { "Content-Type": "application/json" };
    if (this.apiKey) headers["Authorization"] = `Bearer ${this.apiKey}`;

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), DEFAULT_TIMEOUT_MS);
    let res: Response;
    try {
      res = await fetch(`${this.baseUrl}${path}`, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: controller.signal,
      });
    } finally {
      clearTimeout(timer);
    }

    const data = await res.json().catch(() => ({}));
    const isUnhealthyReport = path === "/health" && "checks" in (data as object);
    if (!res.ok && !isUnhealthyReport) {
      throw new PawgrabError(
        (data as { error?: string }).error ?? `Request failed (${res.status})`,
        res.status,
        (data as { code?: string }).code ?? null,
      );
    }
    return data as T;
  }

  async health(): Promise<Record<string, unknown>> {
    return this.request("/health");
  }

  async scrape(url: string, options: ScrapeOptions = {}): Promise<ScrapeResponse> {
    return this.request("/scrape", { url, ...options });
  }

  /** Run raw HTML through the extraction pipeline without fetching. */
  async parse(html: string, options: ParseOptions = {}): Promise<ScrapeResponse> {
    return this.request("/parse", { html, ...options });
  }

  async crawl(url: string, options: CrawlOptions = {}): Promise<CrawlJob> {
    return this.request("/crawl", { url, ...options });
  }

  async crawlStatus(jobId: string, page = 1, limit = 50): Promise<CrawlStatus> {
    return this.request(`/crawl/${encodeURIComponent(jobId)}?page=${page}&limit=${limit}`);
  }

  /** Ask a running crawl to stop. */
  async cancelCrawl(jobId: string): Promise<CancelResponse> {
    return this.request(`/crawl/${encodeURIComponent(jobId)}`, undefined, "DELETE");
  }

  /** Start a crawl, poll until it finishes, and return it with every page of results. */
  async crawlAndWait(url: string, options: CrawlOptions = {}, pollMs = 2000): Promise<CrawlStatus> {
    const { job_id } = await this.crawl(url, options);
    let status = await this.crawlStatus(job_id);
    while (status.status === "queued" || status.status === "in_progress") {
      await new Promise((r) => setTimeout(r, pollMs));
      status = await this.crawlStatus(job_id);
    }
    const results = [...status.results];
    for (let next = status; next.has_next; ) {
      next = await this.crawlStatus(job_id, next.page + 1);
      results.push(...next.results);
    }
    return { ...status, results };
  }

  async batchScrape(urls: string[], options: BatchScrapeOptions = {}): Promise<BatchJob> {
    return this.request("/batch/scrape", { urls, ...options });
  }

  async batchStatus(jobId: string, page = 1, limit = 50): Promise<BatchStatus> {
    return this.request(`/batch/${encodeURIComponent(jobId)}?page=${page}&limit=${limit}`);
  }

  /** Ask a running batch scrape to stop; finished results are kept. */
  async cancelBatch(jobId: string): Promise<CancelResponse> {
    return this.request(`/batch/${encodeURIComponent(jobId)}`, undefined, "DELETE");
  }

  /** Start a batch extraction; its strategy needs prompt (llm), selectors (css), xpath_queries (xpath) or patterns (regex). */
  async batchExtract(urls: string[], options: BatchExtractOptions): Promise<BatchJob> {
    return this.request("/batch/extract", { urls, ...options });
  }

  async batchExtractStatus(jobId: string, page = 1, limit = 50): Promise<BatchExtractStatus> {
    return this.request(`/batch/extract/${encodeURIComponent(jobId)}?page=${page}&limit=${limit}`);
  }

  /** Ask a running batch extraction to stop; finished results are kept. */
  async cancelBatchExtract(jobId: string): Promise<CancelResponse> {
    return this.request(`/batch/extract/${encodeURIComponent(jobId)}`, undefined, "DELETE");
  }

  async search(query: string, options: SearchOptions = {}): Promise<Record<string, unknown>> {
    return this.request("/search", { query, ...options });
  }

  /** Navigate and search until the prompt (and optional JSON schema) is satisfied. */
  async agent(prompt: string, options: AgentOptions = {}): Promise<AgentResponse> {
    return this.request("/agent", { prompt, ...options });
  }

  async map(url: string, options: Record<string, unknown> = {}): Promise<Record<string, unknown>> {
    return this.request("/map", { url, ...options });
  }
}

export default PawgrabClient;
