// 绑定文件由发送器在本次会话专属目录生成，服务端地址和授权均不取自 Messages。
import { endpoint, bearer, direct, startupFailurePath } from './binding.js'

async function post($, action, value = {}) {
  const response = await $.http.fetch(endpoint + '/' + action, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + bearer },
    body: JSON.stringify(value),
  })
  if (!response.ok) throw new Error('发送器已结束本次会话')
  const reply = JSON.parse(response.text)
  if (typeof reply.reply !== 'string') return reply
  // 大历史和图像回执沿同一回调分段读取，完整参数仍只应用一次。
  const parts = [reply.part]
  let offset = reply.next
  while (Number.isSafeInteger(offset)) {
    const more = await post($, 'reply', { reply: reply.reply, offset })
    parts.push(more.part)
    offset = more.next
  }
  return JSON.parse(parts.join(''))
}

/** 安装该进程的回合观察和外部工具回执钩子。@param on 官方事件注册器。@return 无。 */
export function register(on) {
  let pendingBlocks = null
  let directStep = null
  on('session.start', async ($, e, next) => {
    try {
      const result = await next(e)
      await post($, 'ready')
      return result
    } catch (error) {
      // 启动回调本身失联时，独立文件仍可唤醒监护线程。
      try { await $.fs.write(startupFailurePath, JSON.stringify({ at: Date.now(), error: String(error) })) } catch {}
      throw error
    }
  })
  on('prompt.submit', async ($, e, next) => {
    // 终端只输入发送器产生的固定标记。客户文本到达这里时已经越过终端命令解析。
    const { prompt, guard, blocks, media } = await post($, 'prompt', { marker: e.text })
    if (blocks) pendingBlocks = { marker: prompt, blocks, media }
    return next({ ...e, text: prompt, context: [...(e.context ?? []), guard] })
  }).catch(() => ({ drop: '交互请求归属已失效' }))

  on('session.append', { door: 'prompt' }, ($, e, next) => {
    if (!pendingBlocks || e.agentId) return next(e)
    const { content } = e.message
    const { marker, blocks, media } = pendingBlocks
    const index = content.findIndex(block => block.type === 'text' && block.text === marker)
    if (index < 0) return next(e)
    // 图像取自 CLI 实际粘贴的块。仅按公开输入顺序放回对应位置，仍由 CLI 保存和组装。
    pendingBlocks = null
    const images = media ? content.filter(block => block.type === 'image') : []
    let imageIndex = 0
    const submitted = blocks.map(block => media && block.type === 'image' ? images[imageIndex++] : block)
    if (imageIndex !== images.length || submitted.includes(undefined)) throw new Error('本轮图像未完整粘贴')
    const replaced = content.flatMap((block, slot) =>
      slot === index ? submitted : media && block.type === 'image' ? [] : [block])
    return next({ ...e, message: { ...e.message, content: replaced } })
  })

  on('session.append', { door: 'response' }, async ($, e, next) => {
    if (direct && directStep && !e.agentId && e.message.role === 'assistant') {
      const blocks = e.message.content.filter(b => ['thinking', 'redacted_thinking'].includes(b.type))
      if (blocks.length) await post($, 'direct-signed', { ...directStep, blocks })
    }
    return next(e)
  })

  on('turn.step', async function* ($, e, next) {
    if (e.agentId) throw new Error('当前会话不接受子代理回合')
    const { modelOptions, modelBetas } = await post($, 'begin', { turn: e.turnId, step: e.index, model: e.model })
    if (direct) directStep = { turn: e.turnId, step: e.index }
    // 提供方参数由引擎在组装时读取。下一步须用本轮原回执的参数，不能继承上一步的选择。
    let originalOptions, originalBetas, repairedOptions = false
    try {
      if (modelOptions) {
        originalOptions = await $.env.get('CLAUDE_CODE_EXTRA_BODY')
        const adminOptions = originalOptions === undefined ? {} : JSON.parse(originalOptions)
        const change = await $.env.set('CLAUDE_CODE_EXTRA_BODY', JSON.stringify({ ...modelOptions, ...adminOptions }))
        if (change?.deny) throw new Error('本轮模型参数与管理员设置冲突')
      }
      if (modelBetas?.length) {
        originalBetas = await $.env.get('ANTHROPIC_BETAS')
        const configured = (originalBetas ?? '').split(',').map(value => value.trim()).filter(Boolean)
        const change = await $.env.set('ANTHROPIC_BETAS', [...new Set([...configured, ...modelBetas])].join(','))
        if (change?.deny) throw new Error('本轮原生能力与管理员设置冲突')
      }
      let stream = next(e), retrying = false
      async function retryHistory() {
        if (!direct || retrying) return false
        const repair = await post($, 'repair-history', directStep)
        let messages = repair.messages
        if (typeof repair.part === 'string') {
          const parts = [repair.part]
          let offset = repair.next
          while (Number.isSafeInteger(offset)) {
            const more = await post($, 'repair-history', {...directStep, offset})
            if (typeof more.part !== 'string' || (more.next !== null && more.next <= offset)) throw new Error('修复历史分段无效')
            parts.push(more.part)
            offset = more.next
          }
          messages = JSON.parse(parts.join(''))
        }
        if (!Array.isArray(messages)) return false
        retrying = true
        const current = await $.env.get('CLAUDE_CODE_EXTRA_BODY')
        if (!modelOptions) originalOptions = current
        repairedOptions = true
        const change = await $.env.set('CLAUDE_CODE_EXTRA_BODY', JSON.stringify({...JSON.parse(current ?? '{}'), messages}))
        if (change?.deny) throw new Error('管理员设置拒绝修复后的历史')
        // 重新进入原版模型步骤。网络请求、账号权限和工具调用仍由 CLI 正常处理。
        stream = next(e)
        return true
      }
      // 内层一见完整工具块就会等待客户端回执。先公开原生增量并读到同一步的真实用量，
      // 再把这一工具之后的原始分片按原序交给内层，避免两个终端互等结束事件。
      let pending = null
      let pendingUnits = 0
      for (;;) {
        let item
        try { item = await stream.next() }
        catch (error) { if (await retryHistory()) continue; throw error }
        if (item.done) {
          const response = item.value
          const ended = await post($, 'end', { turn: e.turnId, step: e.index, reason: response.stopReason,
            ...(direct ? { answer: response.answer, stopSequence: response.stopSequence } : {}),
            usage: response.usage, serverTools: response.serverToolUses?.length ?? 0 })
          if (ended?.repair && await retryHistory()) continue
          if (direct) directStep = null
          if (pending) for (const part of pending) yield part
          return item.value
        }
        const chunk = item.value
        if (direct && ['text', 'tool', 'input', 'thinking', 'stop'].includes(chunk.kind)) {
          const observed = await post($, 'direct-chunk', { ...directStep, chunk })
          if (observed?.repair) {
            await stream.return()
            if (await retryHistory()) continue
            throw new Error('签名恢复的原模型步骤已终止')
          }
        }
        if (chunk.kind === 'tool' && !pending) pending = []
        if (pending) {
          // 预留正文的相同上限也约束完整工具等待，无法作为后续正文回传的调用不驻留。
          pendingUnits += JSON.stringify(chunk).length
          if (pendingUnits > 10 * 1024 * 1024) throw new Error('待交接的原生工具轮过大')
          pending.push(chunk)
        } else yield chunk
      }
    } finally {
      if (modelBetas?.length) await $.env.set('ANTHROPIC_BETAS', originalBetas)
      if (modelOptions || repairedOptions) await $.env.set('CLAUDE_CODE_EXTRA_BODY', originalOptions)
    }
  }).catch(async function* ($, e) {
    // 失败前如已提交，这里绝不再调用 next() 触发第二个模型请求。
    try { await post($, 'failed') } catch (_) {}
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: null, usage: null }
  })

  on('turn.complete', async ($, e, next) => {
    const result = await next(e)
    if (!e.agentId) await post($, 'complete', { turn: e.turnId, aborted: e.isAborted })
    return result
  })

  // 内建工具在此直接拒绝。即使回执不可用也不进入服务器工具实现。
  on('tool.call', () => ({ deny: '工具由客户端执行' }))
    .catch(() => ({ deny: '工具由客户端执行' }))
  on('tool.check', () => ({ decision: 'deny', reason: '工具由客户端执行' }))
    .catch(() => ({ decision: 'deny' }))
  on('session.append', { door: 'tool-result' }, async ($, e, next) => {
    const ids = e.message.content.filter(b => b.type === 'tool_result').map(b => b.tool_use_id)
    let reply = await post($, 'results', { ids })
    while (reply.pending) {
      reply = await post($, 'results', { ids, ticket: reply.pending })
    }
    const { results } = reply
    const content = e.message.content.map(b => {
      if (b.type !== 'tool_result') return b
      const answer = results.find(r => r.tool_use_id === b.tool_use_id)
      if (!answer) throw new Error('客户端工具回执缺失')
      return { ...b, content: answer.content, is_error: answer.is_error === true }
    })
    return next({ ...e, message: { ...e.message, content } })
  })
}
