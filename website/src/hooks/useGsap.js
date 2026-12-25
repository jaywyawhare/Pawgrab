import gsap from 'gsap'
import { ScrollTrigger } from 'gsap/ScrollTrigger'
import { useEffect, useRef } from 'react'

gsap.registerPlugin(ScrollTrigger)

/** Run GSAP animations inside the element that gets the returned ref, unless the visitor prefers reduced motion. */
export function useGsap(animate) {
  const ref = useRef(null)
  const first = useRef(animate)

  useEffect(() => {
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return
    const ctx = gsap.context(() => first.current(ref.current), ref)
    return () => ctx.revert()
  }, [])

  return ref
}
