// 从同一 CLI 响应旁读用量和思考进度计数，业务分片原样交回 CLI。
const { closeSync, openSync, renameSync, unlinkSync, writeFileSync } = require('node:fs')
const { randomUUID } = require('node:crypto')
const { join } = require('node:path')
const keys = ['input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens']
const SAFEGUARD_RESULTS_LIMIT = 256 * 1024
const SAFEGUARD_RESULTS_MAX_ITEMS = 32
const SAFEGUARD_TRANSPORT_TIMEOUT_MS = 5000

// 官方启动读取先取得独立许可，再由本 CLI 持有 HTTPS，保留原生客户端的响应与缓存。
if (process.env.FLOWER_TUI_DIRECT_REQUIRED === '1') {
  require('./startup-https.cjs').installStartupHTTPS(process.env.FLOWER_TUI_DIRECT_BINDING)
}

/** 合并同次模型响应的累计计数。@param source 本帧用量。@param opening 可选开场用量。@return 已知计数或空。 */
function counts(source, opening) {
  // SDK 的末帧输入与缓存计数可为 null，表示沿用开场。输出计数必须在本帧明确给出。
  if (source?.output_tokens == null) return
  const usage = {}
  for (const key of keys) {
    const count = source[key] ?? opening?.[key]
    if (count == null && key.startsWith('cache_')) continue
    if (!Number.isSafeInteger(count) || count < 0) return
    usage[key] = count
  }
  const split = source.cache_creation ?? opening?.cache_creation
  if (split && Number.isSafeInteger(split.ephemeral_5m_input_tokens) && split.ephemeral_5m_input_tokens >= 0
      && Number.isSafeInteger(split.ephemeral_1h_input_tokens) && split.ephemeral_1h_input_tokens >= 0
      && split.ephemeral_5m_input_tokens + split.ephemeral_1h_input_tokens === usage.cache_creation_input_tokens) {
    usage.cache_creation = { ephemeral_5m_input_tokens: split.ephemeral_5m_input_tokens, ephemeral_1h_input_tokens: split.ephemeral_1h_input_tokens }
  }
  return usage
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

const observedEvents = new Set(['message_start', 'content_block_start', 'content_block_delta',
  'content_block_stop', 'message_delta', 'message_stop', 'error'])
let activeReadScope

function streamObservation(scope) {
  activeReadScope = scope
  if (typeof scope !== 'string' || !/^[a-f0-9]{32}$/.test(scope)) return
  const state = {scope, pid:process.pid, bytes_read:0, tool_blocks_opened:0, tool_blocks_closed:0,
    input_deltas:0, input_bytes:0}
  let timer
  function flush() {
    timer = undefined
    if (activeReadScope !== scope) return
    try { store('flower-stream-read.json', {...state, sampled_at_ms:Date.now()}) } catch {}
  }
  return { state, sample(immediate = false) {
    // 连续分片共用一次取样。待读即使一直不返回，也会被定时写出。
    if (immediate) {
      clearTimeout(timer)
      flush()
    } else if (timer === undefined) {
      timer = setTimeout(flush, 1000)
      timer.unref?.()
    }
  } }
}

/** 旁读同一响应的计数和工具边界。@param body 原始字节流。@param request 上游回执 ID。
 * @param signal 原请求的取消信号。@param searchTicket 获准搜索的原生响应票据。
 * @param observation 本次模型许可的流观测。@param ticket 原进程本次模型许可。@return 原字节流。
 */
function opening(body, request, signal, searchTicket, observation, ticket) {
  const decoder = new TextDecoder()
  let prefix = '', thinking = null, searchUsage = null, searchReply = null
  let openingUsage, emptyContext, contextError
  let safeguardResults = null, safeguardInvalid = false, sawMessageStop = false
  let started = false, observedTool = false, blocked = false, nextIndex = 0, cancelled = false
  let legacyBlocked = false, complete = false, ended = false, lastProgress
  const openBlocks = new Map()
  const searchBlocks = searchTicket ? [] : null
  const searchText = searchBlocks ? new Map() : null
  const progress = observation?.state
  if (progress) progress.request = request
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
    if (progress && event && typeof event.type === 'string') {
      const at = Date.now()
      if (event.type === 'ping') progress.last_ping_at_ms = at
      else {
        progress.last_event_at_ms = at
        progress.last_event = observedEvents.has(event.type) ? event.type : 'other'
      }
      if (event.type === 'content_block_start' && event.content_block?.type === 'tool_use') progress.tool_blocks_opened++
      if (event.type === 'content_block_stop' && openBlocks.get(event.index) === 'tool_use') progress.tool_blocks_closed++
      if (event.type === 'content_block_delta' && event.delta?.type === 'input_json_delta'
          && typeof event.delta.partial_json === 'string') {
        progress.input_deltas++
        progress.input_bytes += Buffer.byteLength(event.delta.partial_json)
      }
      if (event.type === 'message_stop' && progress.message_stop_at_ms === undefined) {
        progress.message_stop_at_ms = at
        observation.sample(true)
      }
    }
    if (searchBlocks) {
      if (event.type === 'ping') return
      if (complete) { blocked = true; return }
      if (event.type === 'message_start') searchUsage = event.message?.usage ?? {}
      else if (event.type === 'content_block_start') {
        const block = event.content_block
        if (block?.type === 'server_tool_use' && block.name === 'web_search') {
          searchBlocks.push({ type: block.type, id: block.id })
        } else if (block?.type === 'web_search_tool_result') {
          const error = Array.isArray(block.content) ? null : block.content?.error_code
          if (error !== null && (block.content?.type !== 'web_search_tool_result_error' || typeof error !== 'string')) {
            throw new Error('搜索结果类型无效')
          }
          searchBlocks.push({ type: block.type, tool_use_id: block.tool_use_id, error_code: error })
        } else if (block?.type === 'text') {
          if (!Number.isSafeInteger(event.index) || searchText.has(event.index) || typeof block.text !== 'string') {
            throw new Error('搜索文本开场无效')
          }
          const text = { type: 'text', text: block.text }
          searchText.set(event.index, text)
          searchBlocks.push(text)
        }
      } else if (event.type === 'content_block_delta' && event.delta?.type === 'text_delta') {
        const text = searchText.get(event.index)
        if (!text || typeof event.delta.text !== 'string') throw new Error('搜索文本分片无效')
        text.text += event.delta.text
      } else if (event.type === 'content_block_stop') {
        searchText.delete(event.index)
      } else if (searchUsage && event.type === 'message_delta') {
        searchUsage = { ...searchUsage, ...event.usage }
      } else if (searchUsage && event.type === 'message_stop') {
        complete = true
        // 原始块顺序区分模型文本和工具错误。终帧放行前将两者一并绑定到本轮票据。
        if (!searchText.size) {
          searchReply = { usage: searchUsage, search: { blocks: searchBlocks, requests: searchUsage.server_tool_use?.web_search_requests } }
        }
      }
      return
    }
    if (emptyContext && !blocked && !complete && !nextIndex && event.type === 'error') {
      // 上游已明确报错。只带回固定错误类型，避免 CLI 在零块终态后继续等待。
      contextError = errorSummary(event.error ?? {}).type
    }
    observeToolBoundary(event)
    if (event.type === 'message_start' && event.message?.type === 'message') {
      openingUsage = counts(event.message.usage)
      if (openingUsage && request) store('flower-agent-opening.json', { pid: process.pid, request, usage: openingUsage })
      return
    }
    // 2.1.293 在零内容块时丢失结束用量。只保留同一原流中明确给出最终输出计数的上下文上限。
    if (ticket && !nextIndex && event.type === 'message_delta') {
      const limit = event.delta?.stop_reason === 'model_context_window_exceeded'
      const unique = emptyContext === undefined && limit && openingUsage
      emptyContext = unique ? counts(event.usage, openingUsage) ?? null : null
    }
    // 收敛同流内可能分多帧到达的真实 safeguard_results；一旦观察到非法/超限结果则标记 fail-closed，绝不静默降级。
    if (ticket && event.type === 'message_delta' && event.delta
        && Object.prototype.hasOwnProperty.call(event.delta, 'safeguard_results')
        && event.delta.safeguard_results !== null && event.delta.safeguard_results !== undefined) {
      const results = event.delta.safeguard_results
      const valid = Array.isArray(results) && results.length <= SAFEGUARD_RESULTS_MAX_ITEMS
        && results.every(item => item && typeof item === 'object' && !Array.isArray(item))
        && Buffer.byteLength(JSON.stringify(results)) <= SAFEGUARD_RESULTS_LIMIT
      if (valid && !safeguardInvalid) safeguardResults = results
      else {
        safeguardInvalid = true
        safeguardResults = null
      }
    }
    if (event.type === 'message_stop') sawMessageStop = true
    // 缺少提供方回执时仅使用上面的单次许可。磁盘快照仍须有原始请求标识。
    if (!request) return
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
    if (!request || (!observedTool && !blocked)) return
    const recoverable = !cancelled && !signal?.aborted && !blocked && !prefix
    const state = JSON.stringify({ pid: process.pid, request, recoverable, interrupted, blocked })
    if (state === lastProgress) return
    // 只在边界状态变化时落盘。先保存事实再交付字节，进程退场后仍能核对超时位置。
    try { store('flower-tool-progress.json', JSON.parse(state)); lastProgress = state } catch {}
  }
  function recordCut() {
    ended = true
    if (!request) return
    prefix += decoder.decode()
    // 保留半帧断流的事实，SDK 主动取消仍沿旧恢复边界。
    publishProgress(!complete && !cancelled && (!signal?.aborted || signal.reason?.name === 'TimeoutError'))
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
  function readEnd(end) {
    if (!progress) return
    progress.read_state = 'returned'
    progress.end = end
    progress.ended_at_ms = Date.now()
    observation.sample(true)
  }
  return new ReadableStream({
    async pull(controller) {
      let part
      if (progress) {
        progress.read_started_at_ms = Date.now()
        progress.read_state = 'waiting'
        observation.sample()
      }
      try { part = await reader.read() } catch (error) {
        if (!cancelled) readEnd(signal?.aborted ? 'cancelled' : 'read_error')
        recordCut()
        controller.error(error)
        return
      }
      if (cancelled) return
      if (part.done) {
        readEnd('eof')
        recordCut()
        controller.close()
        return
      }
      if (progress) {
        progress.last_read_at_ms = Date.now()
        progress.bytes_read += part.value.byteLength
        progress.read_state = 'returned'
      }
      inspect(part.value)
      if (emptyContext && !nextIndex && !signal?.aborted && (contextError || (complete && !blocked))) {
        const reply = contextError ? { error:contextError } : { opening:openingUsage, usage:emptyContext }
        emptyContext = null
        // 先让当前票据收到原流末帧的证明，再把字节交给可能省略这些字段的 CLI。
        await transport('empty-context', { ticket, ...reply }).catch(() => {})
      }
      if (searchReply) {
        const reply = searchReply
        searchReply = null
        if (!blocked && !signal?.aborted) {
          await transport('web-search-reply', { ticket: searchTicket, reply }).catch(() => {})
        }
      }
      if (sawMessageStop && !signal?.aborted) {
        if (safeguardInvalid) {
          safeguardInvalid = false
          controller.error(new Error('上游安全审查结果无效或超限'))
          return
        }
        if (safeguardResults !== null && ticket) {
          const results = safeguardResults
          safeguardResults = null
          // 真实安全审查结果必须在放行 message_stop 前交付，且回调失败必须 fail-closed 禁止落入下游 mock。
          try {
            await transport('safeguard-results', { ticket, results }, SAFEGUARD_TRANSPORT_TIMEOUT_MS)
          } catch (error) {
            controller.error(error)
            return
          }
        }
      }
      if (cancelled) return
      controller.enqueue(part.value)
    },
    cancel(reason) {
      cancelled = true
      if (!ended) readEnd('cancelled')
      if (!ended) publishProgress()
      return reader.cancel(reason)
    },
  }, { highWaterMark: 0 })
}

/** 标记可公开的错误原因。自由文本可能包含用户输入，跨进程只传固定类别和字段位置。
 * @param error 模型返回的标准错误。@return 脱敏摘要。
 */
function errorSummary(error) {
  const types = ['invalid_request_error', 'authentication_error', 'permission_error', 'not_found_error',
    'request_too_large', 'rate_limit_error', 'api_error', 'overloaded_error', 'billing_error',
    'timeout_error', 'gateway_timeout']
  const type = types.includes(error.type) ? error.type : 'api_error'
  const codes = [error.code, error.upstream_code, error.type]
  if (codes.includes('authentication_error')) return { type: 'authentication_error' }
  // 结构化策略拒绝优先于说明中提到的参数错误，与网关对同一标准信封的分类一致。
  const policy = codes.find(code => ['content_policy', 'content_filter', 'content_filter_refusal',
    'cyber_policy', 'moderation_blocked', 'safety_violation', 'usage_policy', 'reasoning_extraction'].includes(code))
  if (policy) return { type, policy }
  const text = error.message
  const reasons = [
    ['signature', /(?:invalid|missing|required|incorrect|mismatch)[^\n]{0,48}signature|signature[^\n]{0,32}(?:invalid|required|mismatch)/i],
    ['tool_pair', /tool_use[^\n]{0,128}(?:without|followed by|match)[^\n]{0,64}tool_result|unexpected .*tool_use_id|tool_result[^\n]{0,96}(?:correspond|match|without)[^\n]{0,48}tool_use/i],
    ['context_length', /context (?:window|length).*(?:exceed|too (?:large|long))|(?:prompt|input) is too long|exceeds? the context window/i],
    ['token_limit', /max_tokens[^\n]{0,64}(?:greater|less|least|most|exceed|must|range)/i],
    ['schema', /(?:invalid|malformed) (?:json|schema)|(?:input_schema|schema) (?:is invalid|must)/i],
    ['required', /field (?:is )?required|missing required (?:field|parameter)/i],
  ]
  const reason = reasons.find(([, pattern]) => pattern.test(text))?.[0]
  const field = /^(messages|tools|system|tool_choice|thinking|output_config|max_tokens|model|metadata|temperature|cache_control)(?:(?:\.(?:[0-9]{1,7}|content|tool_use_id|input_schema|type|name|signature))|(?:\[[0-9]{1,7}\]))*(?=\s*:)/.exec(text)?.[0]
  return { type, reason, field }
}

/** 在既有时间和字节预算内读取同一响应的错误。@param response 上游响应。@param request 响应头中的请求号。@return 无。 */
async function observeModelError(response, request) {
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
    if (data?.type !== 'error' || typeof data.error?.type !== 'string' || typeof data.error.message !== 'string'
        || (data.request_id !== undefined && data.request_id !== request)) return
    store('flower-model-error.json', { pid: process.pid, request, status: response.status,
      ...errorSummary(data.error) })
    if (response.status !== 400 || data.error.type !== 'invalid_request_error' || !/signature/i.test(data.error.message)) return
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
function transport(action, data, timeoutMs) {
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
    if (Number.isFinite(timeoutMs) && timeoutMs > 0) {
      req.setTimeout(timeoutMs, () => req.destroy(new Error('原进程传输回执超时')))
    }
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
      let ticket, webSearch, observation
      if (processEgress && new URL(url).hostname.toLowerCase().replace(/\.$/, '') === 'api.anthropic.com') {
        if (!model || init?.method !== 'POST' || typeof init.body !== 'string') throw new Error('模型目标未获准')
        let permit
        if (init.body.length <= 512 * 1024) {
          permit = await transport('offer', {url, body: init.body})
        } else {
          // 大上下文二次 JSON 编码会放大转义体积；按完整 UTF-16 码点分段交付许可副本，原 HTTPS 正文保持完整。
          for (let offset = 0, part = 0; offset < init.body.length; part++) {
            let end = Math.min(offset + 512 * 1024, init.body.length)
            const tail = init.body.charCodeAt(end - 1)
            if (end < init.body.length && end - offset > 1 && tail >= 0xD800 && tail <= 0xDBFF) end--
            permit = await transport('offer', {url, body_part: init.body.slice(offset, end), part, last: end === init.body.length})
            offset = end
          }
        }
        ticket = permit.ticket
        webSearch = permit.webSearch
        observation = streamObservation(permit.streamDiagnostics)
        if (typeof ticket !== 'string') throw new Error('模型步骤缺少传输票据')
      }
      const response = await super.fetch(input, init)
      try {
        const id = response.headers.get('request-id')
        const request = /^req_[A-Za-z0-9]{1,124}$/.test(id ?? '') ? id : undefined
        if (model && response.status >= 400 && response.status < 600 && request
            && /^application\/json\b/i.test(response.headers.get('content-type') ?? '') && response.body) {
          await observeModelError(response, request)
        }
        if (model && response.status === 200 && (ticket || request)
            && /^text\/event-stream\b/i.test(response.headers.get('content-type') ?? '') && response.body) {
          let delivered = response.body
          // 先确认响应接受此只读属性，再接入原流。观察端失败时 CLI 仍可直接读取原字节。
          Object.defineProperty(response, 'body', { get: () => delivered, configurable: true })
          delivered = opening(delivered, request, init?.signal ?? input?.signal, webSearch ? ticket : undefined, observation, ticket)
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
