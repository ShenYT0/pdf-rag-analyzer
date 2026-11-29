import { isValidElement, useState } from 'react'
import type { ReactNode } from 'react'
import ReactMarkdown from 'react-markdown'
import type { Components } from 'react-markdown'
import remarkGfm from 'remark-gfm'

interface MarkdownProps {
  /** Raw markdown text streamed from the LLM */
  content: string
}

/** Recursively collect the plain text of a React node tree (used for "copy"). */
function nodeToText(node: ReactNode): string {
  if (node === null || node === undefined || typeof node === 'boolean') return ''
  if (typeof node === 'string' || typeof node === 'number') return String(node)
  if (Array.isArray(node)) return node.map(nodeToText).join('')
  if (isValidElement<{ children?: ReactNode }>(node)) return nodeToText(node.props.children)
  return ''
}

/** Copy text to the clipboard, falling back to a hidden textarea if needed. */
async function copyText(text: string) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return
    }
  } catch {
    // Fall through to the legacy fallback below.
  }

  const textarea = document.createElement('textarea')
  textarea.value = text
  textarea.style.position = 'fixed'
  textarea.style.opacity = '0'
  document.body.appendChild(textarea)
  textarea.select()
  document.execCommand('copy')
  document.body.removeChild(textarea)
}

/**
 * Wrapper around fenced code blocks that adds a language label and a copy button.
 * `react-markdown` renders block code as `<pre><code class="language-xxx">…</code></pre>`,
 * so the language and raw text can be read straight from the single child element.
 */
function CodeBlock({ children }: { children?: ReactNode }) {
  const [copied, setCopied] = useState(false)

  const codeElement = isValidElement<{ className?: string; children?: ReactNode }>(children)
    ? children
    : null
  const language = /language-([\w-]+)/.exec(codeElement?.props.className ?? '')?.[1] ?? 'text'
  const code = nodeToText(codeElement?.props.children ?? children).replace(/\n$/, '')

  const handleCopy = async () => {
    await copyText(code)
    setCopied(true)
    window.setTimeout(() => setCopied(false), 1500)
  }

  return (
    <div className="md-code-block">
      <div className="md-code-header">
        <span className="md-code-lang">{language}</span>
        <button
          type="button"
          className="md-code-copy"
          onClick={handleCopy}
          disabled={!code}
        >
          {copied ? 'Copied!' : 'Copy'}
        </button>
      </div>
      <pre>{children}</pre>
    </div>
  )
}

const components: Components = {
  // Fenced code blocks get a header with language + copy button.
  pre: ({ children }) => <CodeBlock>{children}</CodeBlock>,
  // Open links in a new tab so the chat session is not lost.
  // `node` is an AST prop from react-markdown and must not reach the DOM.
  a: ({ node: _node, children, ...props }) => (
    <a {...props} target="_blank" rel="noopener noreferrer">
      {children}
    </a>
  ),
}

/**
 * Renders LLM markdown (headings, lists, tables, code blocks, …) instead of
 * showing the raw formatting characters. Safe by default: raw HTML is not rendered.
 */
function Markdown({ content }: MarkdownProps) {
  return (
    <div className="markdown-body">
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>
        {content}
      </ReactMarkdown>
    </div>
  )
}

export default Markdown
