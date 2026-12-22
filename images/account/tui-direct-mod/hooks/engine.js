// 2027-01-05 起经代理或自定义 CA 的付费订阅请求会使用 /v1/messages/ 尾斜杠前缀；仅放行精确模型端点，拒绝子路径。
const modelURLs = new Set([
  'https://api.anthropic.com/v1/messages',
  'https://api.anthropic.com/v1/messages?beta=true',
  'https://api.anthropic.com/v1/messages/',
  'https://api.anthropic.com/v1/messages/?beta=true',
])

async function controlScope($, binding) {
  return typeof binding.controlPath === 'string' ? JSON.parse(await $.fs.read(binding.controlPath)) : null
}

async function controlFetch($, binding, scope, url, init) {
  for (;;) {
    try { return await $.http.fetch(url, init) }
    catch (error) {
      if (!scope || !String(error).includes("Couldn't verify your organization's policy")) throw error
      const current = await controlScope($, binding)
      if (current.id !== scope.id || current.cancelled || Date.now() >= current.deadline_unix_ms) throw error
      let trace
      try { trace = JSON.parse(await $.fs.read(binding.startupTracePath))['/policy-limits'] } catch {}
      if (trace?.id === scope.id && trace.failed) throw error
      // 受管 Mod 独立分发；等待仅重验本次未发出的控制消息。
      await new Promise(resolve => setTimeout(resolve, Math.min(100, current.deadline_unix_ms - Date.now())))
      const resumed = await controlScope($, binding)
      if (resumed.id !== scope.id || resumed.cancelled || Date.now() >= resumed.deadline_unix_ms) throw error
    }
  }
}

async function post($, binding, scope, action, payload) {
  let response
  try { response = await controlFetch($, binding, scope, binding.endpoint + '/direct/' + action, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + binding.bearer },
    body: JSON.stringify(payload),
  })
    if (!response.ok) throw new Error(`直发回调 ${action} 返回 HTTP ${response.status}`)
  } catch (error) {
    if (scope && typeof binding.failurePath === 'string') {
      try {
        let prior
        try { prior = JSON.parse(await $.fs.read(binding.failurePath)) } catch {}
        if (prior?.id !== scope.id) await $.fs.write(binding.failurePath,
          JSON.stringify({id:scope.id, at:Date.now(), action, error:String(error)}))
      } catch {}
    }
    throw error
  }
  return JSON.parse(response.text)
}

/** 在正式托管策略中注册模型引擎的单次许可。@param on 官方 Mod 注册器。@return 无。 */
export function register(on) {
  let scopedBinding
  on('session.start', async ($, e, next) => {
    const path = await $.env.get('FLOWER_TUI_DIRECT_BINDING')
    try {
      const result = await next(e)
      if (typeof path === 'string') {
        const binding = JSON.parse(await $.fs.read(path))
        await post($, binding, await controlScope($, binding), 'ready', {})
        if (binding.authorize_turn === true) scopedBinding = binding
      }
      return result
    } catch (error) {
      // HTTP 或组织策略失败时仍能报告首错；路径只沿本进程的受信绑定派生。
      if (typeof path === 'string') {
        try {
          await $.fs.write(path.replace(/[^/]+$/, 'flower-direct-start-error.json'),
            JSON.stringify({ at: Date.now(), error: String(error) }))
        } catch {}
      }
      throw error
    }
  })
  on('turn.step', async function* ($, e, next) {
    if (!scopedBinding) return yield* next(e)
    if (e.agentId || next.origin?.plugin !== 'engine' || next.origin?.tier !== 'core') {
      throw new Error('只允许原版 CLI 的主模型步骤申请账号传输')
    }
    const scope = {turn: e.turnId, step: e.index}
    const control = await controlScope($, scopedBinding)
    await post($, scopedBinding, control, 'turn', scope)
    try { return yield* next(e) }
    finally { await post($, scopedBinding, control, 'turn', {...scope, close: true}) }
  })
  on('http.fetch', { url: /^https?:\/\/(?:[^/?#]*@)?api\.anthropic\.com\.?(?::\d+)?(?:[/?#]|$)/i }, async ($, e, next) => {
    const address = String(e.url ?? e.init?.url)
    if (!/^https?:\/\/(?:[^/?#]*@)?api\.anthropic\.com\.?(?::\d+)?(?:[/?#]|$)/i.test(address)) return next(e)
    const path = await $.env.get('FLOWER_TUI_DIRECT_BINDING')
    const required = await $.env.get('FLOWER_TUI_DIRECT_REQUIRED')
    // 同一账号 sender 仍可服务独立的原生 V1，只有隔离直发进程安装本轮准入。
    if (typeof path !== 'string' && required !== '1') return next(e)
    const origin = next.origin
    if (origin?.plugin !== 'engine' || origin.tier !== 'core' || !modelURLs.has(address)
        || e.init?.method !== 'POST' || typeof e.init.body !== 'string') {
      return { deny: '当前会话仅允许通过已认领的 Messages 请求访问模型' }
    }
    if (typeof path !== 'string') return { deny: '当前账号缺少直发绑定' }
    const binding = JSON.parse(await $.fs.read(path))
    const control = await controlScope($, binding)
    let permitted
    if (e.init.body.length <= 256 * 1024) {
      permitted = await post($, binding, control, 'permit', { url: address, body: e.init.body })
    } else {
      // 分段只交付许可副本，原版 CLI 的实际 HTTPS 正文保持完整。
      for (let offset = 0, part = 0; offset < e.init.body.length; part++) {
        let end = Math.min(offset + 256 * 1024, e.init.body.length)
        // UTF-16 代理对随同一段交付，避免 JSON 解码后改变签名或用户文字。
        const tail = e.init.body.charCodeAt(end - 1)
        if (tail >= 0xD800 && tail <= 0xDBFF) end--
        permitted = await post($, binding, control, 'permit', { url: address,
          body_part: e.init.body.slice(offset, end), part, last: end === e.init.body.length })
        offset = end
      }
    }
    const { ticket } = permitted
    if (typeof ticket !== 'string') return { deny: '当前模型请求缺少发送许可' }
    // 内层继续持有原 HTTPS 连接。响应状态通过一次性票据回到同一个 sender 预留。
    const reply = await next(e)
    const value = reply?.value
    const headers = value?.headers
    const pairs = Array.isArray(headers) ? headers : Object.entries(headers ?? {})
    let requestId
    const quotaHeaders = []
    for (const pair of pairs) {
      if (!Array.isArray(pair) || pair.length !== 2) continue
      const [name, value] = pair
      if (typeof name !== 'string' || typeof value !== 'string') continue
      const lower = name.toLowerCase()
      if (lower === 'request-id' && requestId === undefined) requestId = value
      // 保留重复项，由接收端按已有额度规则确定该窗口是否可用。
      if (/^anthropic-ratelimit-unified-(5h|7d|7d_oi)-(utilization|reset|status|surpassed-threshold)$/.test(lower)) {
        quotaHeaders.push([lower, value])
      }
    }
    await post($, binding, control, 'response', { ticket, status: value?.status ?? null,
      streaming: value?.isStreaming === true, requestId, quotaHeaders })
    return reply
  }).catch(() => ({ deny: '当前模型请求的受管直发校验失败' }))
}
