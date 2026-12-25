import gsap from 'gsap'
import { Link } from 'react-router-dom'
import { useGsap } from '../hooks/useGsap'

const features = [
  {
    title: 'Anti-Bot Evasion',
    desc: 'TLS fingerprint impersonation with curl_cffi, stealth browser profiles, and automatic challenge detection for Cloudflare, reCAPTCHA, and more.',
    tags: ['TLS Fingerprint', 'Stealth', 'curl_cffi'],
    link: '/docs/scraping',
  },
  {
    title: '6 Output Formats',
    desc: 'Markdown, HTML, plain text, JSON, CSV, or XML. Readability-based extraction leaves out menus and other boilerplate.',
    tags: ['Markdown', 'JSON', 'CSV'],
    link: '/docs/scraping',
  },
  {
    title: 'Smart JS Detection',
    desc: 'Starts with fast curl_cffi. Automatically escalates to headless Patchright only when a page needs JavaScript.',
    tags: ['Auto-Escalation', 'Patchright'],
    link: '/docs/architecture',
  },
  {
    title: 'Async Crawling',
    desc: 'BFS, DFS, and BestFirst strategies with page, depth, path and duplicate rules. Redis-backed job queue with SSE streaming and crash recovery.',
    tags: ['BFS', 'DFS', 'Redis Queue'],
    link: '/docs/crawling',
  },
  {
    title: 'Documents',
    desc: 'PDF, Word, Excel, PowerPoint, OpenDocument, EPUB, email, and image files as Markdown or JSON, by URL or upload. OCR for scans and images.',
    tags: ['PDF', 'Office', 'OCR'],
    link: '/docs/documents',
  },
  {
    title: 'Browser Sessions',
    desc: 'Keep a browser page open across requests and drive it with actions or an AI prompt. Save its login in a named profile for later scrapes.',
    tags: ['Sessions', 'Profiles', 'Actions'],
    link: '/docs/browser-sessions',
  },
  {
    title: 'LLM Extraction',
    desc: 'Describe the data you want and the agent finds it, with JSON schema enforcement. Or use CSS selectors, XPath, and regex without one.',
    tags: ['Agent', 'CSS/XPath', 'Schema'],
    link: '/docs/extraction',
  },
  {
    title: 'Search & Cited Answers',
    desc: 'Search the web, news, papers, developer sources, and government sites. With an LLM key, answers come with citations checked against the page.',
    tags: ['Verticals', 'Highlights', 'Citations'],
    link: '/docs/search',
  },
  {
    title: 'Product, Site & Brand Data',
    desc: "Products, packages, apps, and posts as structured fields. Logos, colors, and fonts from a brand's website. No LLM required.",
    tags: ['Products', '20 Site Parsers', 'Logos'],
    link: '/docs/site-data',
  },
  {
    title: 'Monitors',
    desc: 'Watch pages, sitemaps, extracted fields, or searches on a schedule. Every difference is read twice before it is reported by webhook.',
    tags: ['Cron', 'Diffs', 'Signed Webhooks'],
    link: '/docs/monitors',
  },
  {
    title: 'Proxy Rotation',
    desc: 'Built-in proxy pool with round-robin, random, and least-used policies. Health checking, backoff, and runtime management via API.',
    tags: ['Round-Robin', 'Health Check'],
    link: '/docs/configuration',
  },
  {
    title: 'Rate Limiting',
    desc: 'Per-domain and API-level rate limiting with configurable RPM. Returns proper 429 + Retry-After headers.',
    tags: ['Per-Domain', '429 Headers'],
    link: '/docs/api',
  },
  {
    title: 'API Keys & Activity',
    desc: 'Give each client its own key with scopes, request limits, and allowed domains. See what it did in the activity log.',
    tags: ['Scopes', 'Domain Limits', 'Activity Log'],
    link: '/docs/access',
  },
  {
    title: 'robots.txt Compliant',
    desc: 'Automatic robots.txt checking with 1-hour cache. Respects crawl rules by default. One setting turns it off.',
    tags: ['Auto-Cache', 'Respectful'],
    link: '/docs/configuration',
  },
  {
    title: 'Docker Ready',
    desc: 'Full Docker Compose stack: API server, ARQ workers, and Redis. Health checks, memory limits, and auto-restart included.',
    tags: ['Compose', 'ARQ Workers', 'Redis'],
    link: '/docs/deployment',
  },
]

export default function Features() {
  const ref = useGsap((el) => {
    gsap.fromTo('.features__card',
      { y: 30, opacity: 0 },
      { y: 0, opacity: 1, duration: 0.5, stagger: 0.04, ease: 'power2.out',
        scrollTrigger: { trigger: el, start: 'top 75%' } }
    )
  })

  return (
    <section className="features" id="features" ref={ref}>
      <div className="features__inner">
        <div className="section-header" style={{marginBottom: 48 }}>
          <div className="section-label">Capabilities</div>
          <h2 className="section-title">What it does</h2>
          <p className="section-desc">
            From anti-bot evasion to structured extraction.
          </p>
        </div>

        <div className="features__grid">
          {features.map((f, i) => (
            <Link to={f.link} className="features__card" key={i}>
              <h3 className="features__card-title">{f.title}</h3>
              <p className="features__card-desc">{f.desc}</p>
              <div className="features__card-tags">
                {f.tags.map((t, j) => <span key={j} className="features__card-tag">{t}</span>)}
              </div>
            </Link>
          ))}
        </div>
      </div>
    </section>
  )
}
