import { memo, useMemo } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import remarkMath from 'remark-math'
import rehypeKatex from 'rehype-katex'
import 'katex/dist/katex.min.css'

// Module-level so ReactMarkdown sees stable props across renders.
const REMARK_PLUGINS = [remarkGfm, remarkMath]
const REHYPE_PLUGINS = [[rehypeKatex, { throwOnError: false, strict: false }]]

// Models mix $...$ with \(...\) / \[...\]; remark-math only reads dollars.
function normalizeDelimiters(text) {
  return text
    .replace(/\\\[([\s\S]+?)\\\]/g, (_, m) => `\n$$\n${m.trim()}\n$$\n`)
    .replace(/\\\(([\s\S]+?)\\\)/g, (_, m) => `$${m.trim()}$`)
}

// Memoized: proof-length LaTeX is expensive to re-typeset, and parents
// re-render on every keystroke and progress event.
function MathText({ children, className = '' }) {
  const source = useMemo(() => (children ? normalizeDelimiters(String(children)) : ''), [children])
  if (!source) return null
  return (
    <div className={`math-text ${className}`}>
      <ReactMarkdown remarkPlugins={REMARK_PLUGINS} rehypePlugins={REHYPE_PLUGINS}>
        {source}
      </ReactMarkdown>
    </div>
  )
}

export default memo(MathText)
