// 从同一 CLI 响应旁读用量和思考进度计数，业务分片原样交回 CLI。
const { closeSync, openSync, renameSync, unlinkSync, writeFileSync } = require('node:fs')
const { randomUUID } = require('node:crypto')
const { join } = require('node:path')
const keys = ['input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens']

/** 将同一子进程的开场用量原子交给投影器。@param request 上游回执 ID。@param value 原始开场。 */
function save(request, value) {
  if (value?.type !== 'message_start' || value.message?.type !== 'message') return
  const source = value.message.usage
  if (!source || !Number.isSafeInteger(source.input_tokens) || !Number.isSafeInteger(source.output_tokens)) return
  const usage = {}
  for (const key of keys) {
    if (source[key] === undefined) continue
    if (!Number.isSafeInteger(source[key]) || source[key] < 0) return
    usage[key] = source[key]
  }
  const split = source.cache_creation
  if (split && Number.isSafeInteger(split.ephemeral_5m_input_tokens) && split.ephemeral_5m_input_tokens >= 0
      && Number.isSafeInteger(split.ephemeral_1h_input_tokens) && split.ephemeral_1h_input_tokens >= 0
      && split.ephemeral_5m_input_tokens + split.ephemeral_1h_input_tokens === usage.cache_creation_input_tokens) {
    usage.cache_creation = { ephemeral_5m_input_tokens: split.ephemeral_5m_input_tokens, ephemeral_1h_input_tokens: split.ephemeral_1h_input_tokens }
  }
  store('flower-agent-opening.json', { pid: process.pid, request, usage })
}

/** 原子交付有界的计数快照。 */
function store(name, record) {
  const path = join(process.env.CLAUDE_CONFIG_DIR, name)
  const temp = path + '.' + randomUUID()
  const fd = openSync(temp, 'wx', 0o600)
  try {
    try { writeFileSync(fd, JSON.stringify(record)) }
    finally { closeSync(fd) }
    renameSync(temp, path)
  } catch (error) {
    try { unlinkSync(temp) } catch {}
    throw error
  }
}

/** 按供应商块索引及分片序号关联计数；正文仍由官方 turn.step 回调交付。 */
function opening(body, request) {
  const decoder = new TextDecoder()
  let prefix = '', skipping = false, thinking = null
  function observe(frame) {
    const data = frame.split(/\r?\n/).filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n')
    if (!data) return
    const event = JSON.parse(data)
    if (event.type === 'message_start') return save(request, event)
    if (event.type === 'content_block_start' && event.content_block?.type === 'thinking') {
      thinking = { index: event.index, ordinal: 0, counts: [], display: event.content_block.display }
      if (thinking.display === 'omitted' || thinking.display === 'summarized') publishCounts()
    }
    if (thinking && event.index === thinking.index) {
      if (event.type === 'content_block_stop') { thinking = null; return }
      if (event.type !== 'content_block_delta' || event.delta?.type !== 'thinking_delta') return
      const count = event.delta.estimated_tokens
      thinking.ordinal++
      if (!Number.isSafeInteger(count) || count < 0) return
      thinking.counts.push([thinking.ordinal, count])
      if (thinking.counts.length > 64) thinking.counts.shift()
      publishCounts()
    }
  }
  function publishCounts() {
    store('flower-thinking-progress.json', { pid: process.pid, request, index: thinking.index,
      counts: thinking.counts, display: thinking.display })
  }
  return body.pipeThrough(new TransformStream({
    transform(bytes, controller) {
      const text = prefix + decoder.decode(bytes, { stream: true })
      const separator = /\r?\n\r?\n/g
      let start = 0, match
      while ((match = separator.exec(text))) {
        if (!skipping && match.index - start <= 65536) {
          try { observe(text.slice(start, match.index)) } catch { thinking = null }
        } else {
          // 一帧超出预览上限后，该块后续的序号就不再可靠。
          thinking = null
        }
        start = separator.lastIndex
        skipping = false
      }
      if (text.length - start > 65536) skipping = true
      prefix = skipping ? text.slice(Math.max(start, text.length - 3)) : text.slice(start)
      controller.enqueue(bytes)
    },
  }))
}

const NativeSession = globalThis.Bun?.FetchSession
if (NativeSession && process.env.FLOWER_TUI_DIRECT_REQUIRED === '1') {
  Bun.FetchSession = class extends NativeSession {
    async fetch(input, init) {
      const response = await super.fetch(input, init)
      try {
        const url = String(input?.url ?? input)
        const id = response.headers.get('request-id')
        if ((url === 'https://api.anthropic.com/v1/messages' || url === 'https://api.anthropic.com/v1/messages?beta=true')
            && response.status === 200 && /^req_[A-Za-z0-9]{1,124}$/.test(id ?? '')
            && /^text\/event-stream\b/i.test(response.headers.get('content-type') ?? '') && response.body) {
          let delivered = response.body
          // 先确认响应接受此只读属性，再接入原流。观察端失败时 CLI 仍可直接读取原字节。
          Object.defineProperty(response, 'body', { get: () => delivered, configurable: true })
          delivered = opening(delivered, id)
        }
      } catch {}
      return response
    }
  }
}
