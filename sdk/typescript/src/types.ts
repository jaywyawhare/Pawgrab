import type { ScrapeOptions, ScrapeResponse } from "./index";

export type Availability =
  | "in_stock"
  | "limited"
  | "preorder"
  | "backorder"
  | "made_to_order"
  | "in_store_only"
  | "out_of_stock"
  | "discontinued"
  | "reserved";

export type ProductSource = "shopify" | "json_ld" | "microdata" | "embedded_state" | "opengraph";

export type MonitorStatus = "active" | "paused";

export type RunStatus = "queued" | "running" | "completed" | "failed" | "skipped";

export type Format = "markdown" | "html" | "text" | "json" | "csv" | "xml";

export type JobStatus = "queued" | "in_progress" | "completed" | "failed" | "cancelled";

export type SitemapMode = "include" | "skip" | "only";

export type WebhookEvent = "started" | "page" | "completed" | "failed" | "cancelled";

export type DeliveryStatus = "pending" | "delivered" | "retrying" | "failed";

export type OcrMode = "off" | "local" | "auto" | "force";

export type ActionType =
  | "click"
  | "type"
  | "scroll"
  | "wait"
  | "wait_for"
  | "screenshot"
  | "execute_js"
  | "select"
  | "check"
  | "uncheck"
  | "focus"
  | "hover"
  | "fill_form"
  | "submit_form"
  | "press_key";

export type StopReason = "completed" | "step_limit" | "token_limit" | "time_limit" | "invalid_answer" | "llm_error";

export interface ParseRule {
  selector?: string | null;
  attribute?: string | null;
  multiple?: boolean;
  rules?: Record<string, string | ParseRule> | null;
  type?: "string" | "number" | "integer" | "boolean" | "url" | "html" | null;
}

export interface PageTarget {
  type: "page";
  url: string;
  include_selectors?: string[];
  exclude_selectors?: string[];
  only_main_content?: boolean;
  ignore_patterns?: string[];
  wait_for_js?: boolean | null;
}

export interface SitemapTarget {
  type: "sitemap";
  url: string;
  include_path_patterns?: string[];
  exclude_path_patterns?: string[];
}

export interface ExtractTarget {
  type: "extract";
  url: string;
  json_schema: Record<string, unknown>;
  prompt?: string;
  ignore_patterns?: string[];
  wait_for_js?: boolean | null;
}

export interface SearchTarget {
  type: "search";
  query: string;
  num_results?: number;
  time_range?: "day" | "week" | "month" | "year" | null;
  region?: string;
  include_domains?: string[];
  exclude_domains?: string[];
}

export type MonitorTarget = PageTarget | SitemapTarget | ExtractTarget | SearchTarget;

export interface MonitorSchedule {
  interval_minutes?: number | null;
  cron?: string | null;
  timezone?: string;
}

export interface RawBody {
  content_type: string | null;
  size: number;
  base64: string;
}

export interface PageLink {
  url: string;
  text: string;
  rel: string[];
  internal: boolean;
}

export interface PageImage {
  url: string;
  alt: string | null;
  width: number | null;
  height: number | null;
  dimensions: "declared" | "probed" | null;
  source: "img" | "background" | "poster" | "svg";
}

export interface PhoneNumber {
  number: string;
  text: string;
  extension: string | null;
}

export interface PageHeading {
  level: number;
  text: string;
  id: string | null;
}

export interface PageDetails {
  title: string | null;
  description: string | null;
  language: string | null;
  canonical: string | null;
  favicon: string | null;
  robots: string | null;
  keywords: string | null;
  open_graph: Record<string, string | string[]>;
  twitter: Record<string, string | string[]>;
  headings: PageHeading[];
  json_ld: unknown[];
  microdata: Array<Record<string, unknown>>;
}

export interface SearchResult {
  position: number;
  title: string;
  link: string;
  snippet: string;
  type: string;
  engines: string[];
  score?: number;
  published_at?: string | null;
  source?: string | null;
  highlights?: string[];
  [key: string]: unknown;
}

export interface Paper {
  paper_id: string;
  title: string;
  link: string;
  authors: string[];
  abstract: string;
  published_at?: string | null;
  source?: string | null;
  citation_count?: number | null;
  ids: Record<string, string>;
  full_text_url?: string | null;
  [key: string]: unknown;
}

export interface SearchResponse {
  success: boolean;
  query: string;
  results: ScrapeResponse[];
  total: number;
  failed_urls: string[];
  search_results: SearchResult[];
  answers: string[];
  infoboxes: Array<Record<string, unknown>>;
  suggestions: string[];
  corrections: string[];
  unresponsive_engines: string[];
  served_by: string[];
  timings: Array<Record<string, unknown>>;
  page: number;
  error: string | null;
  [key: string]: unknown;
}

export interface AnswerCitation {
  number: number;
  url: string;
  title: string | null;
  published_at: string | null;
  passage: string;
}

export interface AnswerSource {
  url: string;
  title: string | null;
  published_at: string | null;
  cited: boolean;
  highlights: string[];
}

export interface AnswerResponse {
  success: boolean;
  question: string;
  answer: string | null;
  citations: AnswerCitation[];
  data: unknown | null;
  field_sources: Record<string, number[]>;
  unsupported: string[];
  dropped_citations: number;
  sources: AnswerSource[];
  queries: string[];
  partial: boolean;
  warnings: string[];
  error: string | null;
}

export interface PaperPassage {
  text: string;
  score: number;
}

export interface PaperResponse {
  success: boolean;
  paper: Paper;
  query: string | null;
  full_text: boolean | null;
  full_text_url: string | null;
  passages: PaperPassage[];
}

export interface RelatedPapersResponse {
  success: boolean;
  paper_id: string;
  mode: string;
  results: Paper[];
  total: number;
}

export interface Sourced {
  value: string;
  source: string;
  confidence: number;
}

export interface BrandLogo {
  url: string;
  type: "logo" | "icon";
  format: string;
  width: number | null;
  height: number | null;
  background: "light" | "dark" | "any" | null;
  colors: string[];
  source: string;
  confidence: number;
}

export interface BrandColor {
  hex: string;
  role: "primary" | "secondary" | "accent" | "background" | "surface" | "text" | "link" | "border" | null;
  sources: string[];
  confidence: number;
}

export interface FontFace {
  url: string;
  format: string | null;
  weight: string | null;
  style: string | null;
  unicode_range: string | null;
}

export interface BrandFont {
  family: string;
  source: "google" | "adobe" | "hosted" | null;
  used_for: string[];
  faces: FontFace[];
}

export interface SocialLink {
  platform: string;
  url: string;
  source: string;
  confidence: number;
}

export interface ContactDetail extends Sourced {
  kind: "email" | "phone";
  page_url: string;
}

export interface BrandAddress {
  formatted: string;
  street: string | null;
  city: string | null;
  region: string | null;
  postal_code: string | null;
  country: string | null;
  source: string;
  confidence: number;
  page_url: string;
}

export interface BrandResponse {
  success: boolean;
  domain: string;
  url: string;
  method: "computed" | "css";
  name: Sourced | null;
  description: Sourced | null;
  slogan: Sourced | null;
  language: Sourced | null;
  industry: Sourced | null;
  logos: BrandLogo[];
  social_image: Sourced | null;
  colors: BrandColor[];
  fonts: BrandFont[];
  socials: SocialLink[];
  contacts: ContactDetail[];
  address: BrandAddress | null;
  links: Record<string, string>;
  warnings: string[];
  cache_hit: boolean;
}

export interface TextStyle {
  font_family: string | null;
  font_stack: string[];
  font_size: string | null;
  font_weight: string | null;
  line_height: string | null;
  letter_spacing: string | null;
  text_transform: string | null;
  color: string | null;
  samples: number;
  confidence: number;
}

export interface ComponentStyle extends TextStyle {
  background_color: string | null;
  background_image: string | null;
  border: string | null;
  border_radius: string | null;
  padding: string | null;
  box_shadow: string | null;
  css: string;
}

export interface ScaleStep {
  value: string;
  count: number;
}

export interface Components {
  button_primary: ComponentStyle | null;
  button_secondary: ComponentStyle | null;
  input: ComponentStyle | null;
  card: ComponentStyle | null;
}

export interface StyleguideResponse {
  success: boolean;
  domain: string;
  url: string;
  method: "computed" | "css";
  mode: "light" | "dark" | null;
  typography: Record<string, TextStyle>;
  colors: BrandColor[];
  spacing: ScaleStep[];
  radii: ScaleStep[];
  shadows: ScaleStep[];
  fonts: BrandFont[];
  components: Components;
  warnings: string[];
  cache_hit: boolean;
}

export interface ProductVariant {
  id: string | null;
  name: string | null;
  sku: string | null;
  gtin: string | null;
  price: number | null;
  list_price: number | null;
  currency: string | null;
  availability: Availability | null;
  options: Record<string, string>;
  image: string | null;
  url: string | null;
}

export interface Product {
  name: string;
  brand: string | null;
  description: string | null;
  price: number | null;
  price_high: number | null;
  list_price: number | null;
  currency: string | null;
  availability: Availability | null;
  rating: number | null;
  best_rating: number | null;
  review_count: number | null;
  sku: string | null;
  gtin: string | null;
  mpn: string | null;
  images: string[];
  variants: ProductVariant[];
}

export interface ProductResponse {
  success: boolean;
  url: string;
  is_product_page: boolean;
  product: Product | null;
  sources: Record<string, ProductSource>;
  reason: string | null;
  warnings: string[];
}

export interface SiteInfo {
  name: string;
  description: string;
  example: string;
}

export interface SiteList {
  success: boolean;
  count: number;
  parsers: SiteInfo[];
}

export interface SiteResponse {
  success: boolean;
  url: string;
  parser: string;
  data: Record<string, unknown>;
}

export interface MonitorError {
  code: string;
  message: string;
}

export interface MonitorInfo {
  name: string;
  target: MonitorTarget;
  schedule: MonitorSchedule;
  goal: string | null;
  webhook_url: string | null;
  monitor_id: string;
  status: MonitorStatus;
  created_at: number;
  updated_at: number;
  next_run_at: number | null;
  last_run_at: number | null;
  last_change_at: number | null;
  baseline_at: number | null;
  consecutive_failures: number;
  last_error: MonitorError | null;
  undelivered_events: number;
  active_run_id: string | null;
}

export interface MonitorDetail extends MonitorInfo {
  snapshot: Record<string, unknown> | null;
}

export interface MonitorListResponse {
  monitors: MonitorInfo[];
  total: number;
  page: number;
  limit: number;
  has_next: boolean;
}

export interface Judgment {
  matters: boolean;
  reason: string;
}

export interface MonitorRun {
  run_id: string;
  monitor_id: string;
  trigger: "schedule" | "manual";
  status: RunStatus;
  created_at: number;
  started_at: number | null;
  finished_at: number | null;
  baseline: boolean;
  change_id: string | null;
  judgment: Judgment | null;
  error: MonitorError | null;
}

export interface MonitorRunList {
  runs: MonitorRun[];
  total: number;
  page: number;
  limit: number;
  has_next: boolean;
}

export interface FieldChange {
  path: string;
  change: "added" | "removed" | "modified";
  old: unknown;
  new: unknown;
}

export interface SearchHit {
  url: string;
  title: string;
  snippet: string;
}

export interface MonitorChange {
  change_id: string;
  monitor_id: string;
  run_id: string;
  detected_at: number;
  target_type: "page" | "sitemap" | "extract" | "search";
  summary: string;
  added_count: number;
  removed_count: number;
  modified_count: number;
  diff: string | null;
  fields: FieldChange[];
  added_urls: string[];
  removed_urls: string[];
  new_results: SearchHit[];
  truncated: boolean;
  judgment: Judgment | null;
}

export interface MonitorChangeList {
  changes: MonitorChange[];
  total: number;
  page: number;
  limit: number;
  has_next: boolean;
}

export interface PageOutputOptions {
  links?: boolean;
  images?: boolean;
  emails?: boolean;
  phone_numbers?: boolean;
  page_metadata?: boolean;
  include_links?: boolean;
  include_images?: boolean;
  parse_rules?: Record<string, string | ParseRule> | null;
}

export interface PageOutputs {
  links?: PageLink[] | null;
  images?: PageImage[] | null;
  emails?: string[] | null;
  phone_numbers?: PhoneNumber[] | null;
  page_metadata?: PageDetails | null;
  parsed?: Record<string, unknown> | null;
}

export interface AnswerOptions {
  schema?: Record<string, unknown> | null;
  urls?: string[];
  include_domains?: string[] | null;
  exclude_domains?: string[] | null;
  time_range?: "day" | "week" | "month" | "year" | null;
  region?: string;
  depth?: "fast" | "standard" | "deep";
  timeout?: number | null;
}

export interface PaperOptions {
  query?: string;
  limit?: number;
}

export interface RelatedPapersOptions extends PaperOptions {
  mode?: "similar" | "citations" | "references";
}

interface SiteReadOptions {
  timeout?: number;
  cache_ttl?: number | null;
}

export type StyleguideRequest = ({ domain: string } | { url: string }) & SiteReadOptions;

export type BrandRequest = StyleguideRequest | ({ email: string } & SiteReadOptions);

export interface LogoOptions {
  type?: "logo" | "icon";
  background?: "light" | "dark";
}

export interface Logo {
  data: Uint8Array;
  content_type: string;
  type: "logo" | "icon";
  source: string;
  background: "light" | "dark" | "any" | "unknown";
}

export interface ProductOptions {
  wait_for_js?: boolean | null;
  timeout?: number;
  headers?: Record<string, string> | null;
  cookies?: Record<string, string> | null;
}

export interface SiteOptions {
  parser?: string | null;
  limit?: number;
}

export interface MonitorOptions {
  schedule?: MonitorSchedule;
  goal?: string | null;
  webhook_url?: string | null;
}

export interface MonitorUpdate extends MonitorOptions {
  name?: string;
  target?: MonitorTarget;
  status?: MonitorStatus;
}

export interface MonitorFilter {
  status?: MonitorStatus;
  target_type?: MonitorTarget["type"];
  page?: number;
  limit?: number;
}

export interface PageAction {
  type: ActionType;
  selector?: string | null;
  text?: string | null;
  direction?: "up" | "down" | null;
  amount?: number | null;
  form_data?: Record<string, string> | null;
}

export interface Viewport {
  width: number;
  height: number;
}

export interface ClipRect {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface ScreenshotOptions {
  selector?: string | null;
  clip?: ClipRect | null;
  format?: "png" | "jpeg" | "webp";
  quality?: number | null;
  settle_animations?: boolean;
}

export interface PdfOptions {
  format?: "Letter" | "Legal" | "Tabloid" | "A3" | "A4" | "A5";
  landscape?: boolean;
}

export interface DocumentOptions {
  pages?: string | null;
  ocr?: OcrMode;
  include_pages?: boolean;
}

export interface NetworkResponse {
  url: string;
  method: string;
  resource_type: string;
  status: number;
  headers: Record<string, string>;
  content_type: string | null;
  body: unknown;
  encoding: "json" | "text" | "base64" | null;
  size: number | null;
  truncated: boolean;
  error?: string;
}

export interface DocumentPage {
  number: number;
  title: string | null;
  ocr: boolean;
  markdown: string;
}

export interface DocumentInfo {
  format: string | null;
  filename: string | null;
  size_bytes: number;
  title: string | null;
  author: string | null;
  subject: string | null;
  keywords: string | null;
  language: string | null;
  created: string | null;
  modified: string | null;
  page_unit: string | null;
  page_count: number | null;
  pages_read: number | null;
  ocr_pages: number[];
  ocr_engine: string | null;
  width: number | null;
  height: number | null;
  has_macros: boolean;
  pages: DocumentPage[] | null;
}

export interface FileOptions {
  formats?: Format[];
  pages?: string | null;
  ocr?: OcrMode;
  include_pages?: boolean;
  only_main_content?: boolean;
}

export interface FormatInfo {
  format: string;
  extensions: string[];
  mime_types: string[];
  available: boolean;
  reason: string | null;
}

export interface OcrInfo {
  local: boolean;
  llm: boolean;
  languages: string[];
  max_pages: number;
}

export interface ParseFormatsResponse {
  formats: FormatInfo[];
  ocr: OcrInfo;
  max_upload_bytes: number;
  max_pages: number;
}

export interface CrawlSettings {
  include_path_patterns: string[] | null;
  exclude_path_patterns: string[] | null;
  max_pages: number | null;
  max_depth: number | null;
  sitemap: SitemapMode | null;
  ignore_query_parameters: boolean | null;
  strategy: "bfs" | "dfs" | "best_first" | null;
  keywords: string[] | null;
  delay: number | null;
}

export interface CrawlPreviewResponse {
  success: boolean;
  url: string;
  settings: CrawlSettings;
}

export interface ActiveCrawl {
  job_id: string;
  url: string;
  status: JobStatus;
  pages_scraped: number;
  max_pages: number;
  max_depth: number;
  created_at: number;
}

export interface ActiveCrawlsResponse {
  crawls: ActiveCrawl[];
  total: number;
}

export interface JobError {
  url: string;
  error: string;
  code: string;
  status_code: number | null;
  at: number;
}

export interface JobErrorsResponse {
  job_id: string;
  status: JobStatus;
  errors: JobError[];
  total: number;
  page: number;
  limit: number;
  has_next: boolean;
}

export interface CancelResponse {
  job_id: string;
  status: string;
}

export interface BatchScrapeOptions {
  formats?: Format[];
  scrape_options?: ScrapeOptions;
  include_metadata?: boolean;
  wait_for_js?: boolean | null;
  webhook_url?: string | null;
  webhook_events?: WebhookEvent[] | null;
  max_concurrency?: number | null;
  ignore_invalid_urls?: boolean;
}

export interface InvalidUrl {
  url: string;
  error: string;
}

export interface BatchScrapeResponse {
  job_id: string;
  status: JobStatus;
  total_urls: number;
  invalid_urls: InvalidUrl[];
}

export interface MapOptions {
  include_subdomains?: boolean;
  limit?: number;
  search?: string | null;
  sitemap?: SitemapMode | null;
  include_path_patterns?: string[] | null;
  exclude_path_patterns?: string[] | null;
  ignore_query_parameters?: boolean;
  include_metadata?: boolean;
}

export interface MapLink {
  url: string;
  title: string | null;
  description: string | null;
  lastmod: string | null;
}

export interface MapResponse {
  success: boolean;
  url: string;
  urls: string[];
  scores: number[] | null;
  links: MapLink[] | null;
  total: number;
  source: string;
  error: string | null;
}

export interface AgentStep {
  action: string;
  url: string | null;
  query: string | null;
  reason: string;
  tokens: number;
  ok: boolean;
  elapsed_ms: number;
}

export interface AgentResponse {
  success: boolean;
  data: Record<string, unknown> | null;
  sources: string[];
  steps: AgentStep[];
  total_tokens: number;
  error: string | null;
  field_sources: Record<string, string[]>;
  partial: Record<string, unknown> | null;
  llm_tokens: number;
  stop_reason: StopReason | null;
}

export interface AgentJob {
  job_id: string;
  status: JobStatus;
  prompt: string;
  created_at: number;
  finished_at: number | null;
  error: string | null;
}

export interface AgentJobStatus extends AgentJob {
  steps_taken: number;
  result: AgentResponse | null;
}

export interface AgentJobList {
  jobs: AgentJob[];
  total: number;
  page: number;
  limit: number;
  has_next: boolean;
}

export interface AgentTrace {
  job_id: string;
  status: JobStatus;
  results: AgentStep[];
  error: string | null;
  page: number | null;
  limit: number | null;
  total_results: number | null;
  has_next: boolean | null;
  error_count: number;
  stop_reason: string | null;
}

export interface AgentOutcome {
  job_id: string;
  status: JobStatus;
  steps: number;
  error: string | null;
}

export type AgentEvent =
  | { event: "step"; id: number; data: AgentStep }
  | { event: "completed" | "failed" | "cancelled"; data: AgentOutcome };

export interface BrowserSessionOptions {
  url?: string | null;
  formats?: Format[];
  timeout?: number;
  ttl?: number | null;
  idle_ttl?: number | null;
  profile?: string | null;
  save_profile?: boolean;
}

export interface BrowserSessionPage {
  success: boolean;
  id: string;
  title: string;
  current_url: string;
  markdown: string | null;
  html: string | null;
  text: string | null;
  expires_at: number;
  screenshot_url: string;
}

export interface BrowserSessionInfo {
  id: string;
  current_url: string;
  created_at: number;
  last_used_at: number;
  expires_at: number;
  idle_ttl: number;
  busy: boolean;
  profile: string | null;
  save_profile: boolean;
}

export interface BrowserSessionList {
  sessions: BrowserSessionInfo[];
  total: number;
  limit: number;
}

export interface InteractOptions {
  mode?: "code" | "ai";
  actions?: PageAction[];
  prompt?: string | null;
  formats?: Format[];
  timeout?: number;
  url?: string | null;
}

export interface SessionInteractResponse extends BrowserSessionPage {
  action_warnings: string[];
  planned_actions: Array<Record<string, unknown>>;
}

export interface BrowserSessionClosed {
  success: boolean;
  id: string;
  profile_saved: boolean;
}

export interface ProfileCookie {
  name: string;
  value: string;
  domain: string;
  path?: string;
  expires?: number;
  http_only?: boolean;
  secure?: boolean;
  same_site?: "Strict" | "Lax" | "None";
}

export interface ProfileOptions {
  cookies?: ProfileCookie[];
  local_storage?: Record<string, Record<string, string>>;
  description?: string;
}

export interface ProfileInfo {
  name: string;
  description: string;
  domains: string[];
  cookie_count: number;
  local_storage_count: number;
  size_bytes: number;
  encrypted: boolean;
  in_use: boolean;
  created_at: number;
  saved_at: number;
}

export interface ProfileList {
  profiles: ProfileInfo[];
  total: number;
  page: number;
  limit: number;
  has_next: boolean;
}

export interface KeyOptions {
  scopes?: string[];
  allowed_domains?: string[];
  blocked_domains?: string[];
  rate_limit_rpm?: number | null;
  max_concurrency?: number | null;
  expires_in_days?: number | null;
}

export interface KeyInfo {
  id: string;
  name: string;
  scopes: string[];
  allowed_domains: string[];
  blocked_domains: string[];
  rate_limit_rpm: number | null;
  max_concurrency: number | null;
  created_at: number;
  expires_at: number | null;
  expired: boolean;
}

export interface CreateKeyResponse extends KeyInfo {
  key: string;
  webhook_secret: string | null;
}

export interface KeyListResponse {
  keys: KeyInfo[];
  total: number;
  available_scopes: string[];
}

export interface ActivityFilter {
  key_id?: string;
  endpoint?: string;
  host?: string;
  status?: number;
  errors_only?: boolean;
  tag?: string;
  page?: number;
  limit?: number;
}

export interface ActivityEntry {
  request_id: string;
  timestamp: number;
  method: string;
  endpoint: string;
  status: number;
  duration_ms: number;
  key_id: string | null;
  target_hosts: string[];
  cache_hit: boolean;
  tags: string[];
}

export interface ActivityResponse {
  requests: ActivityEntry[];
  total: number;
  page: number;
  limit: number;
  has_next: boolean;
}

export interface QueueStatus {
  worker_running: boolean;
  waiting: number | null;
  jobs: Record<string, Record<string, number>>;
}

export interface DeliveryFilter {
  job_id?: string;
  status?: DeliveryStatus;
  page?: number;
  limit?: number;
}

export interface DeliveryAttempt {
  at: number;
  status_code: number | null;
  error: string | null;
  duration_ms: number;
}

export interface WebhookDelivery {
  id: string;
  target: string;
  status: DeliveryStatus;
  attempts: DeliveryAttempt[];
  created_at: number;
  next_attempt_at: number | null;
  payload: Record<string, unknown>;
}

export interface DeliveryListResponse {
  deliveries: WebhookDelivery[];
  total: number;
  page: number;
  limit: number;
  has_next: boolean;
}

export interface TestWebhookResponse extends DeliveryAttempt {
  delivered: boolean;
  signed: boolean;
}

export interface ReadOptions {
  format?: "markdown" | "html" | "text";
  selector?: string;
  exclude?: string;
  main?: boolean;
  js?: boolean;
  timeout?: number;
  cache_ttl?: number;
  session?: string;
}

export interface SearchTextOptions {
  num?: number;
  page?: number;
  site?: string[];
  time_range?: "day" | "week" | "month" | "year";
  region?: string;
  read?: boolean;
}
