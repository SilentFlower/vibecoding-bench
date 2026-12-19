/** 发布说明安全 Markdown 行内片段（零 v-html，杜绝 XSS）。 */
export interface MarkdownInline {
  kind: 'text' | 'strong' | 'code'
  text: string
}

/** 发布说明安全 Markdown 块级节点。 */
export type MarkdownBlock =
  | { kind: 'heading'; text: string }
  | { kind: 'paragraph'; runs: MarkdownInline[] }
  | { kind: 'list'; items: MarkdownInline[][] }

const INLINE_TOKEN = /(`[^`\n]+`|\*\*[^*\n]+\*\*)/g

/**
 * 解析单行文本中的行内代码与加粗标记，保持纯文本结构不产出任何 HTML。
 * @param line 原始纯文本行。
 * @return 顺序排列的行内片段列表。
 */
export function parseInlineMarkdown(line: string): MarkdownInline[] {
  const runs: MarkdownInline[] = []
  let cursor = 0
  INLINE_TOKEN.lastIndex = 0
  let match: RegExpExecArray | null
  while ((match = INLINE_TOKEN.exec(line)) !== null) {
    if (match.index > cursor) {
      runs.push({ kind: 'text', text: line.slice(cursor, match.index) })
    }
    const token = match[0]
    if (token.startsWith('`') && token.endsWith('`')) {
      runs.push({ kind: 'code', text: token.slice(1, -1) })
    } else if (token.startsWith('**') && token.endsWith('**')) {
      runs.push({ kind: 'strong', text: token.slice(2, -2) })
    } else {
      runs.push({ kind: 'text', text: token })
    }
    cursor = match.index + token.length
  }
  if (cursor < line.length) {
    runs.push({ kind: 'text', text: line.slice(cursor) })
  }
  return runs.length ? runs : [{ kind: 'text', text: line }]
}

/**
 * 将已验签的纯文本发布说明解析为安全的结构化 Markdown 块（标题、列表、段落）。
 * @param text 已去掉首行版本号的发布说明正文。
 * @return 结构化块列表。
 */
export function parseReleaseMarkdown(text: string): MarkdownBlock[] {
  const blocks: MarkdownBlock[] = []
  const lines = text.replace(/\r\n?/g, '\n').split('\n')
  let paragraph: string[] = []
  let listItems: MarkdownInline[][] = []

  const flushParagraph = (): void => {
    if (!paragraph.length) return
    blocks.push({ kind: 'paragraph', runs: parseInlineMarkdown(paragraph.join('\n')) })
    paragraph = []
  }
  const flushList = (): void => {
    if (!listItems.length) return
    blocks.push({ kind: 'list', items: listItems })
    listItems = []
  }

  for (const raw of lines) {
    const trimmed = raw.trim()
    if (!trimmed) {
      flushParagraph()
      flushList()
      continue
    }
    const heading = /^#{1,6}\s+(.+)$/.exec(trimmed)
    if (heading) {
      flushParagraph()
      flushList()
      blocks.push({ kind: 'heading', text: heading[1]!.trim() })
      continue
    }
    const bullet = /^[-*•]\s+(.+)$/.exec(trimmed)
    if (bullet) {
      flushParagraph()
      listItems.push(parseInlineMarkdown(bullet[1]!.trim()))
      continue
    }
    flushList()
    paragraph.push(trimmed)
  }
  flushParagraph()
  flushList()
  return blocks
}
