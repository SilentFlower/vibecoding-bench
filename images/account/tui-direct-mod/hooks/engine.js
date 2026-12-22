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

async function reportFailure($, binding, scope, action, error) {
  if (!scope || typeof binding.failurePath !== 'string') return
  try {
    let prior
    try { prior = JSON.parse(await $.fs.read(binding.failurePath)) } catch {}
    if (prior?.id !== scope.id) await $.fs.write(binding.failurePath,
      JSON.stringify({id:scope.id, at:Date.now(), action, error:String(error)}))
  } catch {}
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
    await reportFailure($, binding, scope, action, error)
    throw error
  }
  const reply = JSON.parse(response.text)
  if (typeof reply.reply !== 'string') return reply
  // 大工具表或签名修复历史沿同一受管回调分段读取，完整参数仍只应用一次。
  if (typeof reply.part !== 'string') {
    const error = new Error('直发回调分段缺少首段')
    await reportFailure($, binding, scope, action, error)
    throw error
  }
  const parts = [reply.part]
  let offset = reply.next
  while (Number.isSafeInteger(offset)) {
    const more = await post($, binding, scope, 'reply', { reply: reply.reply, offset })
    if (typeof more.part !== 'string' || (more.next !== null && (!Number.isSafeInteger(more.next) || more.next <= offset))) {
      const error = new Error('直发回调分段无效')
      await reportFailure($, binding, scope, 'reply', error)
      throw error
    }
    parts.push(more.part)
    offset = more.next
  }
  return JSON.parse(parts.join(''))
}

/** 在受管 append 层设置本步受保护环境变量，并返回恢复闭包。
 * @param $ 官方 Mod 上下文。
 * @param binding 直发绑定配置。
 * @param scope 当前控制作用域。
 * @param options 服务端下发的 extraBody、override 与 betas。
 * @return 恢复受管环境变量的异步函数。
 */
async function applyExtraEnv($, binding, scope, options) {
  const hasExtra = Boolean(options?.extraBody && Object.keys(options.extraBody).length)
  const hasOverride = Boolean(options?.override && Object.keys(options.override).length)
  const hasBetas = Array.isArray(options?.betas) && options.betas.length > 0
  let originalExtra, originalBetas, changedExtra = false, changedBetas = false
  try {
    if (hasExtra || hasOverride) {
      originalExtra = await $.env.get('CLAUDE_CODE_EXTRA_BODY')
      const admin = originalExtra === undefined ? {} : JSON.parse(originalExtra)
      const merged = { ...(options.extraBody ?? {}), ...admin, ...(options.override ?? {}) }
      const change = await $.env.set('CLAUDE_CODE_EXTRA_BODY', JSON.stringify(merged))
      if (change?.deny) throw new Error('本轮模型参数与管理员设置冲突')
      changedExtra = true
    }
    if (hasBetas) {
      originalBetas = await $.env.get('ANTHROPIC_BETAS')
      const configured = (originalBetas ?? '').split(',').map(value => value.trim()).filter(Boolean)
      const change = await $.env.set('ANTHROPIC_BETAS', [...new Set([...configured, ...options.betas])].join(','))
      if (change?.deny) throw new Error('本轮原生能力与管理员设置冲突')
      changedBetas = true
    }
  } catch (error) {
    // 若第二个受管变量设置失败，先回滚已写入的 CLAUDE_CODE_EXTRA_BODY，避免污染同进程后续轮次。
    if (changedExtra) await $.env.set('CLAUDE_CODE_EXTRA_BODY', originalExtra)
    await reportFailure($, binding, scope, 'extra-body', error)
    throw error
  }
  return async () => {
    try {
      if (changedBetas) await $.env.set('ANTHROPIC_BETAS', originalBetas)
    } finally {
      if (changedExtra) await $.env.set('CLAUDE_CODE_EXTRA_BODY', originalExtra)
    }
  }
}

/** 在正式托管策略中注册模型引擎的单次许可。@param on 官方 Mod 注册器。@return 无。 */
export function register(on) {
  let scopedBinding
  let manageEnvBinding
  on('session.start', async ($, e, next) => {
    const path = await $.env.get('FLOWER_TUI_DIRECT_BINDING')
    try {
      const result = await next(e)
      if (typeof path === 'string') {
        const binding = JSON.parse(await $.fs.read(path))
        await post($, binding, await controlScope($, binding), 'ready', {})
        if (binding.authorize_turn === true) scopedBinding = binding
        if (binding.manage_env === true) manageEnvBinding = binding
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
    const binding = scopedBinding ?? manageEnvBinding
    if (!binding) return yield* next(e)
    if (e.agentId || next.origin?.plugin !== 'engine' || next.origin?.tier !== 'core') {
      throw new Error('只允许原版 CLI 的主模型步骤申请账号传输')
    }
    const scope = {turn: e.turnId, step: e.index}
    const control = await controlScope($, binding)
    if (scopedBinding) await post($, scopedBinding, control, 'turn', scope)
    let restore
    try {
      if (manageEnvBinding) {
        // 2.1.354 sec-default@builtin 仅放行 append 层修改 CLAUDE_CODE_EXTRA_BODY；重入重试时同样经此注入修复历史。
        const options = await post($, manageEnvBinding, control, 'extra-body', { kind: 'turn', ...scope })
        restore = await applyExtraEnv($, manageEnvBinding, control, options)
      }
      return yield* next(e)
    } finally {
      try {
        if (restore) await restore()
      } finally {
        if (scopedBinding) await post($, scopedBinding, control, 'turn', {...scope, close: true})
      }
    }
  })
  on('tool.call', async ($, e, next) => {
    // 2.1.354 下仅允许已核准的 session 插件发起的独立 WebSearch 在 append 层注入受管搜索参数。
    if (!manageEnvBinding || e.agentId || e.tool !== 'WebSearch' || next.origin?.plugin !== 'flower-tui-session') {
      return next(e)
    }
    const control = await controlScope($, manageEnvBinding)
    const options = await post($, manageEnvBinding, control, 'extra-body', { kind: 'web_search', query: e.query })
    const restore = await applyExtraEnv($, manageEnvBinding, control, options)
    try { return await next(e) }
    finally { await restore() }
  }).catch(() => ({ deny: '当前搜索请求的受管参数注入失败' }))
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
