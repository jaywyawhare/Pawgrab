import gsap from 'gsap'
import { Link } from 'react-router-dom'
import { useGsap } from '../hooks/useGsap'

export default function CTA() {
  const ref = useGsap((el) => {
    gsap.fromTo(el.children,
      { y: 20, opacity: 0 },
      { y: 0, opacity: 1, duration: 0.5, stagger: 0.08, ease: 'power2.out',
        scrollTrigger: { trigger: el, start: 'top 85%' } }
    )
  })

  return (
    <div ref={ref} className="cta">
      <h2 className="cta__title">Start scraping.</h2>
      <p className="cta__desc">
        Install, start, and make your first API call. No configuration required.
      </p>
      <div className="cta__actions">
        <Link to="/docs/quickstart" className="cta__btn cta__btn--primary">
          Get Started
        </Link>
        <a
          href="https://github.com/jaywyawhare/Pawgrab"
          target="_blank"
          rel="noopener noreferrer"
          className="cta__btn"
        >
          View on GitHub
        </a>
      </div>
    </div>
  )
}
