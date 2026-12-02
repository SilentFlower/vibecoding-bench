// 从同一 CLI 响应旁读用量和思考进度计数，业务分片原样交回 CLI。
const { closeSync, openSync, readFileSync, renameSync, unlinkSync, writeFileSync } = require('node:fs')
const { randomUUID } = require('node:crypto')
const { join } = require('node:path')
const keys = ['input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens']

// Team 启动时先读取组织策略；模型许可此时尚未建立。只把固定 GET 交给账号控制通道。
if (process.env.FLOWER_TUI_DIRECT_REQUIRED === '1') {
  const https = require('node:https')
  const { request } = require('node:http')
  const { urlToHttpOptions } = require('node:url')
  const original = https.request
  const startupReads = new Map([
    ['/api/claude_code/policy_limits', '/policy-limits'],
    ['/api/oauth/profile', '/oauth-profile'],
    ['/api/claude_code/settings', '/managed-settings'],
  ])
  /** 转交原版 CLI 的固定策略查询。@param input 官方目标。@param options 原选项或回调。
   * @param callback 原响应回调。@return 保留取消和回复事件的 Node 请求。
   */
  https.request = function(input, options, callback) {
    const extra = options && typeof options === 'object' ? options : {}
    const target = typeof input === 'string' || input instanceof URL
      ? { ...urlToHttpOptions(new URL(input)), ...extra } : { ...input, ...extra }
    const localPath = startupReads.get(target.path)
    if (target.protocol !== 'https:' || target.hostname !== 'api.anthropic.com'
        || (target.port && Number(target.port) !== 443) || (target.method ?? 'GET') !== 'GET'
        || !localPath) return original.apply(this, arguments)
    const binding = JSON.parse(readFileSync(process.env.FLOWER_TUI_DIRECT_BINDING, 'utf8'))
    const endpoint = new URL(binding.endpoint)
    if (endpoint.protocol !== 'http:' || endpoint.hostname !== '127.0.0.1' || !endpoint.port) {
      throw new Error('官方组织策略查询缺少本会话控制入口')
    }
    const headers = { ...target.headers, 'X-Flower-Policy-Bearer': binding.bearer }
    delete headers.host
    delete headers.Host
    return request({ ...target, protocol: 'http:', hostname: endpoint.hostname,
      host: endpoint.hostname, port: endpoint.port, path: localPath,
      agent: false, createConnection: undefined, headers }, typeof options === 'function' ? options : callback)
  }
}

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

/** 旁读同一响应的计数和工具边界。@param body 原始字节流。@param request 上游回执 ID。
 * @param signal 原请求的取消信号。@return 原字节流。
 */
function opening(body, request, signal) {
  const decoder = new TextDecoder()
  let prefix = '', thinking = null
  let started = false, observedTool = false, blocked = false, nextIndex = 0, cancelled = false
  let legacyBlocked = false, complete = false, ended = false, lastProgress
  const openBlocks = new Map()
  function observeToolBoundary(event) {
    if (blocked || event.type === 'ping') return
    if (complete) { blocked = true; return }
    if (event.type === 'message_start' && !started && Array.isArray(event.message?.content)
        && event.message.content.length === 0) {
      started = true
      return
    }
    const { type, index } = event
    if (started && type === 'content_block_start' && index === nextIndex) {
      const block = event.content_block
      if (block?.type === 'tool_use' && typeof block.id === 'string' && block.id
          && typeof block.name === 'string' && block.name && block.input && typeof block.input === 'object'
          && !Array.isArray(block.input)) {
        observedTool = true
        if (Object.keys(block.input).length) legacyBlocked = true
      } else if (!['text', 'thinking', 'redacted_thinking'].includes(block?.type)) {
        blocked = true
        return
      }
      openBlocks.set(index, block.type)
      nextIndex++
      return
    }
    if (type === 'content_block_delta' && openBlocks.has(index)) {
      const delta = event.delta
      const kind = openBlocks.get(index)
      if ((kind === 'tool_use' && delta?.type === 'input_json_delta' && typeof delta.partial_json === 'string')
          || (kind === 'thinking' && delta?.type === 'thinking_delta' && typeof delta.thinking === 'string')
          || (kind === 'thinking' && delta?.type === 'signature_delta' && typeof delta.signature === 'string')
          || (kind === 'text' && delta?.type === 'text_delta' && typeof delta.text === 'string')
          || (kind === 'text' && delta?.type === 'citations_delta' && delta.citation)) return
    }
    // 原生闭合只说明参数完整。客户端执行资格由发送器的公开交付边界核对。
    if (type === 'content_block_stop' && openBlocks.has(index)) {
      if (openBlocks.get(index) === 'tool_use') legacyBlocked = true
      openBlocks.delete(index)
      return
    }
    if (started && openBlocks.size === 0 && type === 'message_delta') return
    if (started && openBlocks.size === 0 && type === 'message_stop') { complete = true; return }
    blocked = true
  }
  function observe(frame) {
    const data = frame.split(/\r?\n/).filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n')
    if (!data) return
    const event = JSON.parse(data)
    observeToolBoundary(event)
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
  function inspect(bytes) {
    const text = prefix + decoder.decode(bytes, { stream: true })
    const separator = /\r?\n\r?\n/g
    let start = 0, match
    while ((match = separator.exec(text))) {
      try { observe(text.slice(start, match.index)) } catch {
        thinking = null
        blocked = true
      }
      start = separator.lastIndex
    }
    // 与原生 SSE 消费者一样等待完整帧，大参数不会因旁读片段长度丢失工具边界。
    prefix = text.slice(start)
    publishProgress()
  }
  function publishProgress(interrupted = false) {
    if (!observedTool) return
    const recoverable = !cancelled && !signal?.aborted && !blocked && !prefix
    const state = JSON.stringify({ pid: process.pid, request, recoverable, interrupted })
    if (state === lastProgress) return
    // 只在边界状态变化时落盘。先保存事实再交付字节，进程退场后仍能核对超时位置。
    try { store('flower-tool-progress.json', JSON.parse(state)); lastProgress = state } catch {}
  }
  function recordCut() {
    ended = true
    if (decoder.decode()) blocked = true
    publishProgress(!complete)
    if (!cancelled && !signal?.aborted && observedTool && !blocked && !prefix
        && !legacyBlocked && !complete) {
      try {
        store('flower-interrupted-tool.json', { pid: process.pid, request })
      } catch {}
    }
    // 原生 SDK 可以在断流后继续等待。由同一进程报告已截断响应，唤醒公开流。
    if (!complete && processEgress && observedTool && !blocked && !cancelled && !signal?.aborted) {
      transport('interrupted-tool', { request }).catch(() => {})
    }
  }
  const reader = body.getReader()
  return new ReadableStream({
    async pull(controller) {
      let part
      try { part = await reader.read() } catch (error) {
        recordCut()
        controller.error(error)
        return
      }
      if (cancelled) return
      if (part.done) {
        recordCut()
        controller.close()
        return
      }
      inspect(part.value)
      controller.enqueue(part.value)
    },
    cancel(reason) {
      cancelled = true
      if (!ended) publishProgress()
      return reader.cancel(reason)
    },
  }, { highWaterMark: 0 })
}

/** 只旁读短小的 Messages 错误，按实际返回的请求 ID 交付签名错误依据。 */
async function observeSignatureError(response, request) {
  const limit = 16384
  const length = response.headers.get('content-length')
  if (length !== null && (!/^\d+$/.test(length) || Number(length) > limit)) return
  const reader = response.clone().body.getReader()
  let timer
  const timeout = new Promise(resolve => { timer = setTimeout(() => resolve(null), 300) })
  try {
    const bytes = new Uint8Array(limit)
    let size = 0
    for (;;) {
      const part = await Promise.race([reader.read(), timeout])
      if (part === null) return
      if (part.done) break
      if (size + part.value.byteLength > limit) return
      bytes.set(part.value, size)
      size += part.value.byteLength
    }
    const data = JSON.parse(new TextDecoder().decode(bytes.subarray(0, size)))
    // 带拒答内容或其他流信封的消息不能作为单纯的签名错误修复。
    if (data?.stop_reason === 'refusal' || data?.delta?.stop_reason === 'refusal'
        || data?.content_block?.type === 'refusal' || (Array.isArray(data?.content) && data.content.some(b => b?.type === 'refusal'))) return
    if (data?.type !== 'error' || data.error?.type !== 'invalid_request_error'
        || typeof data.error.message !== 'string' || !/signature/i.test(data.error.message)
        || (data.request_id !== undefined && data.request_id !== request)) return
    // 原提供方正文只在当前进程中解码。策略拒绝的判据跟随同一错误传递。
    const {type, message, code, upstream_code, details} = data.error
    store('flower-signature-error.json', { pid: process.pid, request,
      error: {type, message, code, upstream_code, details: {error_code: details?.error_code}} })
  } finally {
    clearTimeout(timer)
    reader.cancel().catch(() => {})
  }
}

// 293 由已注册的组织回合和原进程共同认领。传输通道只核对目的地、正文和回复状态。
const processEgress = process.env.FLOWER_TUI_PROCESS_EGRESS
delete process.env.FLOWER_TUI_PROCESS_EGRESS
function transport(action, data) {
  const { request } = require('node:http')
  const raw = Buffer.from(JSON.stringify(data))
  return new Promise((resolve, reject) => {
    const req = request({
      hostname: '127.0.0.1', port: Number(process.env.FLOWER_TUI_LOOPBACK_PORT),
      path: '/transport/' + action, method: 'POST', agent: false,
      headers: {'Content-Type': 'application/json', 'Content-Length': raw.length, Authorization: 'Bearer ' + processEgress},
    }, res => {
      const pieces = []
      let length = 0
      res.on('error', reject)
      res.on('data', part => {
        length += part.length
        if (length > 4096) res.destroy(new Error('原进程传输回执过大'))
        else pieces.push(part)
      })
      res.on('end', () => {
        try {
          if (res.statusCode !== 200) throw new Error('当前模型请求未取得账号许可')
          resolve(JSON.parse(Buffer.concat(pieces).toString()))
        } catch (error) { reject(error) }
      })
    })
    req.on('error', reject)
    req.end(raw)
  })
}

const NativeSession = globalThis.Bun?.FetchSession
if (NativeSession && process.env.FLOWER_TUI_DIRECT_REQUIRED === '1') {
  Bun.FetchSession = class extends NativeSession {
    async fetch(input, init) {
      const url = String(input?.url ?? input)
      const model = url === 'https://api.anthropic.com/v1/messages' || url === 'https://api.anthropic.com/v1/messages?beta=true'
      let ticket
      if (processEgress && new URL(url).hostname.toLowerCase().replace(/\.$/, '') === 'api.anthropic.com') {
        if (!model || init?.method !== 'POST' || typeof init.body !== 'string') throw new Error('模型目标未获准')
        ticket = (await transport('offer', {url, body: init.body})).ticket
        if (typeof ticket !== 'string') throw new Error('模型步骤缺少传输票据')
      }
      const response = await super.fetch(input, init)
      try {
        const id = response.headers.get('request-id')
        if (model && response.status === 400 && /^req_[A-Za-z0-9]{1,124}$/.test(id ?? '')
            && /^application\/json\b/i.test(response.headers.get('content-type') ?? '') && response.body) {
          await observeSignatureError(response, id)
        }
        if (model && response.status === 200 && /^req_[A-Za-z0-9]{1,124}$/.test(id ?? '')
            && /^text\/event-stream\b/i.test(response.headers.get('content-type') ?? '') && response.body) {
          let delivered = response.body
          // 先确认响应接受此只读属性，再接入原流。观察端失败时 CLI 仍可直接读取原字节。
          Object.defineProperty(response, 'body', { get: () => delivered, configurable: true })
          delivered = opening(delivered, id, init?.signal ?? input?.signal)
        }
      } catch {}
      if (ticket !== undefined) {
        const quotaHeaders = Array.from(response.headers).filter(([key]) =>
          /^anthropic-ratelimit-unified-(5h|7d|7d_oi)-(utilization|reset|status|surpassed-threshold)$/.test(key))
        await transport('status', {ticket, status: response.status, requestId: response.headers.get('request-id'),
          streaming: /^text\/event-stream\b/i.test(response.headers.get('content-type') ?? ''), quotaHeaders})
      }
      return response
    }
  }
}
