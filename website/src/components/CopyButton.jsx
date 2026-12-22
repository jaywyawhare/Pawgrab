import { memo, useState } from 'react'
import { CopyIcon } from './icons'

export default memo(function CopyButton({ text, className }) {
  const [copied, setCopied] = useState(false)
  const handleCopy = () => {
    navigator.clipboard.writeText(text)
    setCopied(true)
    setTimeout(() => setCopied(false), 1500)
  }
  return (
    <button className={className} onClick={handleCopy} aria-label="Copy code">
      <CopyIcon copied={copied} />
    </button>
  )
})
