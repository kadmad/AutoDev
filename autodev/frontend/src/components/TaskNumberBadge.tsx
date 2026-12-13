import { useState } from 'react'
import { Check, Copy } from 'lucide-react'

type Props = {
  number: string
  /** Extra classes for the chip (attention cards use different colors). */
  className?: string
  stopPropagation?: boolean
}

export default function TaskNumberBadge({ number, className, stopPropagation = true }: Props) {
  const [copied, setCopied] = useState(false)

  const copy = async (e: React.MouseEvent) => {
    if (stopPropagation) e.stopPropagation()
    e.preventDefault()
    try {
      await navigator.clipboard.writeText(number)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1500)
    } catch {
      // ignore — clipboard may be blocked
    }
  }

  return (
    <button
      type="button"
      onClick={copy}
      title={copied ? 'Copied' : `Copy ${number}`}
      className={
        className ??
        'inline-flex shrink-0 items-center gap-1 rounded-full bg-blue-50 border border-blue-200 px-2 py-0.5 text-xs font-mono font-medium text-blue-700 hover:bg-blue-100'
      }
    >
      #{number}
      {copied ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3 opacity-60" />}
    </button>
  )
}
