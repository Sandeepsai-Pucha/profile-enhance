// src/components/BackButton.tsx
// ────────────────────────────
// Reusable back-navigation arrow (icon only — sits before a page title).
// Uses browser history by default; pass `to` to navigate to a specific route.

import { useNavigate } from 'react-router-dom'
import { ArrowLeft } from 'lucide-react'
import clsx from 'clsx'

interface Props {
  to?:        string  // explicit route; omit to use browser history (-1)
  label?:     string  // tooltip + accessible name, e.g. "Back to Home"
  size?:      number  // match the title icon next to it (page titles use 24)
  className?: string  // colour overrides, e.g. on a dark background
}

export default function BackButton({ to, label = 'Back', size = 24, className }: Props) {
  const navigate = useNavigate()

  // No padding/box/offset: the arrow starts exactly at the page content's
  // left edge — the same edge as the description and cards below — and is
  // the same size as the title icon beside it.
  return (
    <button
      type="button"
      onClick={() => (to ? navigate(to) : navigate(-1))}
      title={label}
      aria-label={label}
      className={clsx(
        'inline-flex items-center shrink-0 p-0 leading-none rounded transition-colors',
        'focus:outline-none focus-visible:ring-2 focus-visible:ring-sky-500',
        className ?? 'text-slate-500 hover:text-blue-900',
      )}
    >
      <ArrowLeft size={size} />
    </button>
  )
}
