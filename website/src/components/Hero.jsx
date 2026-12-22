import gsap from 'gsap'
import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { useWebGraph } from '../hooks/useWebGraph'
import { CopyIcon, GitHubIcon } from './icons'

export default function Hero() {
  const canvasRef = useWebGraph()
  const inner = useRef(null)
  const [copied, setCopied] = useState(false)

  const handleCopy = useCallback(() => {
    navigator.clipboard.writeText('pip install pawgrab')
    setCopied(true)
    setTimeout(() => setCopied(false), 1500)
  }, [])

  useEffect(() => {
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return
    const ctx = gsap.context(() => {
      const tl = gsap.timeline({ delay: 0.3, defaults: { ease: 'power3.out' } })
      tl.fromTo('.hero__badge', { y: 16, opacity: 0 }, { y: 0, opacity: 1, duration: 0.5 })
        .fromTo('.hero__title', { y: 24, opacity: 0 }, { y: 0, opacity: 1, duration: 0.6 }, '-=0.3')
        .fromTo('.hero__subtitle', { y: 20, opacity: 0 }, { y: 0, opacity: 1, duration: 0.5 }, '-=0.35')
        .fromTo('.hero__install', { y: 16, opacity: 0 }, { y: 0, opacity: 1, duration: 0.5 }, '-=0.3')
        .fromTo('.hero__actions', { y: 12, opacity: 0 }, { y: 0, opacity: 1, duration: 0.4 }, '-=0.25')
    }, inner)
    return () => ctx.revert()
  }, [])

  return (
    <section className="hero">
      <canvas ref={canvasRef} className="hero__canvas" />
      <div className="hero__fade" />

      <div ref={inner} className="hero__content">
        <div className="hero__badge">
          <span className="hero__badge-dot" />
          Open Source &middot; Production Ready
        </div>

        <h1 className="hero__title">
          Turn any URL into<br />
          <span className="hero__title-accent">clean, structured data</span>
        </h1>

        <p className="hero__subtitle">
          Professional-grade web scraping API with anti-bot evasion,
          multiple output formats, async crawling, and LLM-ready extraction.
        </p>

        <div className="hero__install" onClick={handleCopy}>
          <code>
            <span className="hero__install-prompt">$</span> pip install pawgrab
          </code>
          <button className="hero__install-copy" aria-label="Copy">
            <CopyIcon copied={copied} size={16} />
          </button>
        </div>

        <div className="hero__actions">
          <Link to="/docs" className="hero__btn hero__btn--primary">
            Get Started
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" aria-hidden="true">
              <path d="M5 12h14M12 5l7 7-7 7" />
            </svg>
          </Link>
          <a
            href="https://github.com/jaywyawhare/Pawgrab"
            target="_blank"
            rel="noopener noreferrer"
            className="hero__btn hero__btn--ghost"
          >
            <GitHubIcon />
            View on GitHub
          </a>
        </div>
      </div>
    </section>
  )
}
