// 账号 CLI 原连接交付消息开场时，只取四个计数字段。分片按原顺序原样交回 CLI。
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
  const path = join(process.env.CLAUDE_CONFIG_DIR, 'flower-agent-opening.json')
  const temp = path + '.' + randomUUID()
  const fd = openSync(temp, 'wx', 0o600)
  try {
    try { writeFileSync(fd, JSON.stringify({ pid: process.pid, request, usage })) }
    finally { closeSync(fd) }
    renameSync(temp, path)
  } catch (error) {
    try { unlinkSync(temp) } catch {}
    throw error
  }
}

/** 只旁读第一个消息开场。@param body 原始响应流。@param request 上游回执 ID。@return 原字节流。 */
function opening(body, request) {
  let prefix = '', left = 65536
  const decoder = new TextDecoder()
  return body.pipeThrough(new TransformStream({
    transform(bytes, controller) {
      if (left > 0) {
        try {
          const count = Math.min(left, bytes.byteLength)
          prefix += decoder.decode(bytes.subarray(0, count), { stream: true })
          left -= count
          let separator
          while ((separator = /\r?\n\r?\n/.exec(prefix))) {
            const frame = prefix.slice(0, separator.index)
            prefix = prefix.slice(separator.index + separator[0].length)
            const data = frame.split(/\r?\n/).filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n')
            if (!data) continue
            const event = JSON.parse(data)
            if (event.type === 'ping') continue
            save(request, event)
            left = 0
            break
          }
        } catch { left = 0 }
        if (!left) prefix = ''
      }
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
