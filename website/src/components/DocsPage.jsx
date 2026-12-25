import { useEffect, useRef, useState } from 'react'
import ReactMarkdown from 'react-markdown'
import { Link, useLocation, useParams } from 'react-router-dom'
import { Prism as SyntaxHighlighter } from 'react-syntax-highlighter'
import rehypeRaw from 'rehype-raw'
import rehypeSanitize, { defaultSchema } from 'rehype-sanitize'
import remarkGfm from 'remark-gfm'
import { codeTheme } from '../codeTheme'
import CopyButton from './CopyButton'

const sanitizeSchema = {
  ...defaultSchema,
  attributes: {
    ...defaultSchema.attributes,
    code: [...(defaultSchema.attributes?.code || []), 'className'],
    span: [...(defaultSchema.attributes?.span || []), 'className'],
  },
}

const mdCache = new Map()

const DOC_SECTIONS = [
  {
    title: 'Getting Started',
    items: [
      { slug: 'index', label: 'Overview' },
      { slug: 'quickstart', label: 'Quick Start' },
    ],
  },
  {
    title: 'Guides',
    items: [
      { slug: 'scraping', label: 'Scraping' },
      { slug: 'crawling', label: 'Crawling' },
      { slug: 'documents', label: 'Documents' },
      { slug: 'extraction', label: 'Extraction' },
      { slug: 'search', label: 'Search & Answers' },
      { slug: 'site-data', label: 'Product & Site Data' },
      { slug: 'brand', label: 'Brand & Style Guide' },
      { slug: 'monitors', label: 'Monitors' },
      { slug: 'agent', label: 'Agent' },
      { slug: 'interact', label: 'Live Interact' },
      { slug: 'browser-sessions', label: 'Browser Sessions' },
      { slug: 'index-search', label: 'Content Index' },
      { slug: 'anti-bot', label: 'Anti-Bot' },
      { slug: 'webhooks', label: 'Webhooks' },
      { slug: 'access', label: 'API Keys & Activity' },
    ],
  },
  {
    title: 'API Reference',
    items: [
      { slug: 'api', label: 'API Endpoints' },
      { slug: 'mcp', label: 'MCP Server' },
      { slug: 'cli', label: 'CLI' },
    ],
  },
  {
    title: 'Configuration',
    items: [
      { slug: 'configuration', label: 'Configuration' },
    ],
  },
  {
    title: 'Advanced',
    items: [
      { slug: 'architecture', label: 'Architecture' },
      { slug: 'reliability', label: 'Reliability' },
      { slug: 'deployment', label: 'Deployment' },
    ],
  },
]

const ALL_DOCS = DOC_SECTIONS.flatMap((s) => s.items)

function mkdocsToMarkdown(text) {
  return text
    .replace(/^---[\s\S]*?---\n*/, '')
    .replace(/\{ \.md-button[^}]*\}/g, '')
    .replace(/^ {4}---\n/gm, '')
    .replace(
      /^(?:===|!!!) "?(\w[^"\n]*)"?\n((?:\n| {4}.*\n?)+)/gm,
      (_, title, body) =>
        `**${title[0].toUpperCase()}${title.slice(1)}**\n\n${body.replace(/^ {4}/gm, '')}`,
    )
}

function generateId(text) {
  return text
    .toLowerCase()
    .replace(/[^a-z0-9\s-]/g, '')
    .replace(/\s+/g, '-')
    .replace(/-+/g, '-')
    .trim()
}

export default function DocsPage() {
  const { slug } = useParams()
  const activeSlug = slug || 'index'
  const { hash } = useLocation()
  const [content, setContent] = useState('')
  const [loading, setLoading] = useState(true)
  const [toc, setToc] = useState([])
  const [activeHeading, setActiveHeading] = useState('')
  const [sidebarOpen, setSidebarOpen] = useState(false)
  const contentRef = useRef(null)

  useEffect(() => {
    setSidebarOpen(false)
    const base = import.meta.env.BASE_URL || '/'

    const show = ({ stripped, headings }) => {
      setContent(stripped)
      setToc(headings)
      setLoading(false)
      if (contentRef.current) contentRef.current.scrollTo(0, 0)
      window.scrollTo(0, 0)
    }

    if (mdCache.has(activeSlug)) {
      show(mdCache.get(activeSlug))
      return
    }

    setLoading(true)
    fetch(`${base}docs/${activeSlug}.md`)
      .then((res) => {
        if (!res.ok) throw new Error('Not found')
        return res.text()
      })
      .then((text) => {
        const stripped = mkdocsToMarkdown(text)
        const headings = []
        const regex = /^#{2,3}\s+(.+)$/gm
        let match
        while ((match = regex.exec(stripped)) !== null) {
          const level = match[0].startsWith('###') ? 3 : 2
          headings.push({ text: match[1], id: generateId(match[1]), level })
        }

        mdCache.set(activeSlug, { stripped, headings })
        show({ stripped, headings })
      })
      .catch(() => {
        setContent('# Page Not Found\n\nThe requested documentation page could not be found.')
        setToc([])
        setLoading(false)
      })
  }, [activeSlug])

  useEffect(() => {
    if (hash) document.getElementById(hash.slice(1))?.scrollIntoView()
  }, [hash, content])

  useEffect(() => {
    if (!contentRef.current || toc.length === 0) return
    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) {
            setActiveHeading(entry.target.id)
          }
        }
      },
      { rootMargin: '-80px 0px -70% 0px' }
    )
    const headingEls = contentRef.current.querySelectorAll('h2[id], h3[id]')
    headingEls.forEach((el) => observer.observe(el))
    return () => observer.disconnect()
  }, [toc, content])

  const currentIdx = ALL_DOCS.findIndex((d) => d.slug === activeSlug)
  const prev = currentIdx > 0 ? ALL_DOCS[currentIdx - 1] : null
  const next = currentIdx < ALL_DOCS.length - 1 ? ALL_DOCS[currentIdx + 1] : null

  const currentSection = DOC_SECTIONS.find((s) => s.items.some((i) => i.slug === activeSlug))
  const currentDoc = ALL_DOCS.find((d) => d.slug === activeSlug)

  return (
    <div className="docs">
      <button
        className="docs__sidebar-toggle"
        onClick={() => setSidebarOpen(!sidebarOpen)}
        aria-label="Toggle sidebar"
      >
        <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
          <line x1="3" y1="6" x2="21" y2="6" />
          <line x1="3" y1="12" x2="21" y2="12" />
          <line x1="3" y1="18" x2="21" y2="18" />
        </svg>
      </button>

      <aside className={`docs__sidebar ${sidebarOpen ? 'docs__sidebar--open' : ''}`}>
        <div className="docs__sidebar-inner">
          {DOC_SECTIONS.map((section) => (
            <div className="docs__section" key={section.title}>
              <h4 className="docs__section-title">
                {section.title}
              </h4>
              {section.items.map((item) => (
                <Link
                  key={item.slug}
                  to={`/docs/${item.slug}`}
                  className={`docs__nav-link ${activeSlug === item.slug ? 'docs__nav-link--active' : ''}`}
                >
                  {item.label}
                </Link>
              ))}
            </div>
          ))}
        </div>
      </aside>

      <main className="docs__content" ref={contentRef}>
        <div className="docs__breadcrumb">
          <Link to="/docs" className="docs__breadcrumb-link">Docs</Link>
          {currentSection && (
            <>
              <span className="docs__breadcrumb-sep">/</span>
              <span className="docs__breadcrumb-section">{currentSection.title}</span>
            </>
          )}
          {currentDoc && (
            <>
              <span className="docs__breadcrumb-sep">/</span>
              <span className="docs__breadcrumb-current">{currentDoc.label}</span>
            </>
          )}
        </div>

        {loading ? (
          <div className="docs__loading">
            <div className="docs__loading-spinner" />
          </div>
        ) : (
          <div className="docs__markdown">
            <ReactMarkdown
              remarkPlugins={[remarkGfm]}
              rehypePlugins={[rehypeRaw, [rehypeSanitize, sanitizeSchema]]}
              components={{
                h2: ({ children }) => <h2 id={generateId(String(children))}>{children}</h2>,
                h3: ({ children }) => <h3 id={generateId(String(children))}>{children}</h3>,
                code: ({ inline, className, children, ...props }) => {
                  const match = /language-(\w+)/.exec(className || '')
                  const codeStr = String(children).replace(/\n$/, '')
                  if (!inline && match) {
                    return (
                      <div className="docs__code-block">
                        <div className="docs__code-header">
                          <span className="docs__code-lang">{match[1]}</span>
                          <CopyButton className="docs-copy-btn" text={codeStr} />
                        </div>
                        <SyntaxHighlighter
                          style={codeTheme}
                          language={match[1]}
                          PreTag="div"
                          codeTagProps={{style: {fontFamily: 'var(--font-mono)', fontSize: '0.8rem'} }}
                          customStyle={{
                            margin: 0,
                            borderRadius: '0 0 8px 8px',
                            background: 'var(--bg-code)',
                            fontSize: '0.875rem',
                          }}
                          {...props}
                        >
                          {codeStr}
                        </SyntaxHighlighter>
                      </div>
                    )
                  }
                  return <code className="docs__inline-code" {...props}>{children}</code>
                },
                a: ({ href, children, ...props }) => {
                  const doc = /^(?:\.\/)?([\w-]+)\.md(#.*)?$/.exec(href || '')
                  if (doc) return <Link to={`/docs/${doc[1]}${doc[2] || ''}`}>{children}</Link>
                  if (/^https?:\/\//.test(href || '')) {
                    return <a href={href} target="_blank" rel="noopener noreferrer" {...props}>{children}</a>
                  }
                  return <a href={href} {...props}>{children}</a>
                },
                table: ({ children }) => (
                  <div className="docs__table-wrap">
                    <table>{children}</table>
                  </div>
                ),
                blockquote: ({ children }) => (
                  <blockquote className="docs__blockquote">{children}</blockquote>
                ),
              }}
            >
              {content}
            </ReactMarkdown>
          </div>
        )}

        <div className="docs__nav-footer">
          {prev ? (
            <Link to={`/docs/${prev.slug}`} className="docs__nav-prev">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                <path d="M19 12H5M12 19l-7-7 7-7" />
              </svg>
              <div>
                <span className="docs__nav-label">Previous</span>
                <span className="docs__nav-title">{prev.label}</span>
              </div>
            </Link>
          ) : <div />}
          {next ? (
            <Link to={`/docs/${next.slug}`} className="docs__nav-next">
              <div>
                <span className="docs__nav-label">Next</span>
                <span className="docs__nav-title">{next.label}</span>
              </div>
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                <path d="M5 12h14M12 5l7 7-7 7" />
              </svg>
            </Link>
          ) : <div />}
        </div>
      </main>

      {toc.length > 0 && (
        <aside className="docs__toc">
          <h4 className="docs__toc-title">On this page</h4>
          {toc.map((heading) => (
            <a
              key={heading.id}
              href={`#${heading.id}`}
              className={`docs__toc-link ${heading.level === 3 ? 'docs__toc-link--sub' : ''} ${
                activeHeading === heading.id ? 'docs__toc-link--active' : ''
              }`}
            >
              {heading.text}
            </a>
          ))}
        </aside>
      )}
    </div>
  )
}
