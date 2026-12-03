// 只观察当前原版外层 PTY 发出的回环搜索子请求。夹具变体仍走该进程的原生 HTTP。
const { appendFileSync } = require('node:fs')
const mode = process.env.FLOWER_SEARCH_CASE
const output = process.env.FLOWER_SEARCH_WIRE
const NativeSession = Bun.FetchSession

Bun.FetchSession = class extends NativeSession {
  async fetch(input, init) {
    const url = new URL(String(input?.url ?? input))
    if (url.origin !== 'http://127.0.0.1:18090' || url.pathname !== '/v1/messages'
        || init?.method !== 'POST' || typeof init.body !== 'string') return super.fetch(input, init)
    const body = JSON.parse(init.body)
    const search = body.tools?.find(tool => tool.type === 'web_search_20250305')
    if (!search) return super.fetch(input, init)

    const before = JSON.stringify(body)
    if (mode === 'json' || mode === 'zero-json') body.stream = false
    if (mode === 'invalid-domains') Object.assign(search, { allowed_domains: ['example.org'], blocked_domains: ['example.net'] })
    if (mode === 'invalid-max') search.max_uses = 0
    if (mode === 'max' || mode === 'overflow') search.max_uses = 1
    if (mode === 'disabled') body.tool_choice = { type: 'none' }
    const headers = new Headers(init.headers)
    if (mode === 'foreign') {
      headers.set('authorization', 'Bearer ' + process.env.FLOWER_SEARCH_FOREIGN)
      headers.delete('x-api-key')
    }
    const after = JSON.stringify(body)
    let options = init
    if (before !== after || mode === 'foreign') {
      headers.delete('content-length')
      options = { ...init, headers, body: after }
    }
    const response = await super.fetch(input, options)
    const reply = await response.clone().text()
    appendFileSync(output, JSON.stringify({ status: response.status,
      requestId: response.headers.get('x-cc2api-request-id'), stream: body.stream, tool: search, reply }) + '\n')
    return response
  }
}
