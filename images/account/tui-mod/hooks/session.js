// 绑定文件由发送器在本次会话专属目录生成，服务端地址和授权均不取自 Messages。
import { endpoint, bearer, direct, startupFailurePath, controlPath, failurePath, startupTracePath } from './binding.js'

async function controlScope($) {
  return JSON.parse(await $.fs.read(controlPath))
}

async function reportFailure($, scope, action, error) {
  if (!scope) return
  try {
    let prior
    try { prior = JSON.parse(await $.fs.read(failurePath)) } catch {}
    if (prior?.id === scope.id) return
    // 通知保留捕获时的预留，迟到错误由监护按该归属处理。
    await $.fs.write(failurePath, JSON.stringify({id:scope.id, at:Date.now(), action, error:String(error)}))
  } catch {}
}

async function controlFetch($, scope, url, init) {
  for (;;) {
    try { return await $.http.fetch(url, init) }
    catch (error) {
      if (!String(error).includes("Couldn't verify your organization's policy")) throw error
      if (!scope) throw error
      const current = await controlScope($)
      if (current.id !== scope.id || current.cancelled || Date.now() >= current.deadline_unix_ms) throw error
      let trace
      try { trace = JSON.parse(await $.fs.read(startupTracePath))['/policy-limits'] } catch {}
      if (trace?.id === scope.id && trace.failed) throw error
      // 只在官方明确拒绝发送前让出调度；下一次调用仍由官方策略判定。
      await new Promise(resolve => setTimeout(resolve, Math.min(100, current.deadline_unix_ms - Date.now())))
      const resumed = await controlScope($)
      if (resumed.id !== scope.id || resumed.cancelled || Date.now() >= resumed.deadline_unix_ms) throw error
    }
  }
}

async function post($, scope, action, value = {}) {
  let response
  try { response = await controlFetch($, scope, endpoint + '/' + action, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + bearer },
    body: JSON.stringify(value),
  })
    if (!response.ok) throw new Error('发送器已结束本次会话')
  } catch (error) {
    await reportFailure($, scope, action, error)
    throw error
  }
  const reply = JSON.parse(response.text)
  if (typeof reply.reply !== 'string') return reply
  // 大历史和图像回执沿同一回调分段读取，完整参数仍只应用一次。
  const parts = [reply.part]
  let offset = reply.next
  while (Number.isSafeInteger(offset)) {
    const more = await post($, scope, 'reply', { reply: reply.reply, offset })
    parts.push(more.part)
    offset = more.next
  }
  return JSON.parse(parts.join(''))
}

// 由原版 SDK 用本轮选项组装正文及签名。发送仍由 CLI 的受管出站许可控制。
async function search($, scope, webSearch) {
  const hasOptions = Boolean(webSearch.options && Object.keys(webSearch.options).length)
  const hasBetas = Boolean(webSearch.betas?.length)
  const original = hasOptions ? await $.env.get('CLAUDE_CODE_EXTRA_BODY') : undefined
  const originalBetas = hasBetas ? await $.env.get('ANTHROPIC_BETAS') : undefined
  let result, failed = false
  try {
    if (hasOptions) {
      const options = { ...webSearch.options, ...JSON.parse(original ?? '{}') }
      const change = await $.env.set('CLAUDE_CODE_EXTRA_BODY', JSON.stringify(options))
      if (change?.deny) throw new Error('搜索参数与账号策略冲突')
    }
    if (hasBetas) {
      const configured = (originalBetas ?? '').split(',').map(value => value.trim()).filter(Boolean)
      const change = await $.env.set('ANTHROPIC_BETAS', [...new Set([...configured, ...webSearch.betas])].join(','))
      if (change?.deny) throw new Error('搜索能力与账号策略冲突')
    }
    const reply = await $.tool.call(webSearch.arguments)
    failed = Boolean(reply?.deny || reply?.isError)
    result = reply?.result
  } catch {
    failed = true
  } finally {
    if (hasOptions) await $.env.set('CLAUDE_CODE_EXTRA_BODY', original)
    if (hasBetas) await $.env.set('ANTHROPIC_BETAS', originalBetas)
  }
  await post($, scope, 'web-search-result', { failed, receipt: result })
}

const callbackPath = controlPath.replace(/[^/]+$/, 'flower-stream-callback.json')
let activeCallback, pendingCallback, callbackWriting = false

function observeCallback($, scope, event) {
  activeCallback = undefined
  if (!direct || scope.stream_diagnostics !== true) return
  const identity = {id:scope.id, turn:event.turnId, step:event.index}
  let timer
  const observation = { record: {...identity, retrying:false},
    update(phase, fields, immediate = false) {
      Object.assign(observation.record, {phase}, fields)
      // 迭代器或回调挂起时仍可落盘。高频分片在同一秒合并，终态优先保留。
      if (immediate) {
        clearTimeout(timer)
        void flush()
      } else if (timer === undefined) timer = setTimeout(flush, 1000)
    },
    retry() { observation.record = {...identity, retrying:true} },
  }
  async function flush() {
    timer = undefined
    if (activeCallback !== observation) return
    // 同一路径只有一个在途写入。等旧步骤写完后才允许更新当前快照。
    if (callbackWriting) {
      pendingCallback = flush
      return
    }
    callbackWriting = true
    try { await $.fs.write(callbackPath, JSON.stringify({...observation.record, sampled_at_ms:Date.now()})) }
    catch {}
    finally {
      callbackWriting = false
      const nextWrite = pendingCallback
      pendingCallback = undefined
      if (nextWrite) void nextWrite()
    }
  }
  activeCallback = observation
  return observation
}

/** 安装该进程的回合观察和外部工具回执钩子。@param on 官方事件注册器。@return 无。 */
export function register(on) {
  let pendingBlocks = null
  let directStep = null
  let stepScope = null
  let activeSearch = null
  on('session.start', async ($, e, next) => {
    try {
      const scope = await controlScope($)
      const result = await next(e)
      await post($, scope, 'ready')
      return result
    } catch (error) {
      // 启动回调本身失联时，独立文件仍可唤醒监护线程。
      try { await $.fs.write(startupFailurePath, JSON.stringify({ at: Date.now(), error: String(error) })) } catch {}
      throw error
    }
  })
  on('prompt.submit', async ($, e, next) => {
    // 终端只输入发送器产生的固定标记。客户文本到达这里时已经越过终端命令解析。
    const scope = await controlScope($)
    const { prompt, guard, blocks, media, webSearch } = await post($, scope, 'prompt', { marker: e.text })
    if (webSearch) {
      activeSearch = webSearch.arguments
      try {
        await search($, scope, webSearch)
      } finally {
        activeSearch = null
      }
      // 该输入已经交给原版 WebSearch，避免引擎再提交一笔普通生成。
      return { drop: 'WebSearch 已接收' }
    }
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
    const message = e.message
    const isAssistant = message?.role === 'assistant' || message?.type === 'assistant'
    if (direct && directStep && !e.agentId && isAssistant && Array.isArray(message?.content)) {
      const blocks = message.content.filter(b => ['thinking', 'redacted_thinking'].includes(b.type))
      if (blocks.length) await post($, directStep.scope, 'direct-signed', { turn:directStep.turn, step:directStep.step, blocks })
      // 2.1.354 无 preload 时，HTTP 400 经合成 assistant 文本块交付；仅保留有界前缀并在 /end 同步交接分类与签名修复。
      if (directStep.errorText === null) {
        const textBlock = message.content.find(b => b?.type === 'text' && typeof b.text === 'string' && b.text.startsWith('API Error: '))
        if (textBlock) {
          directStep.errorTextTruncated = textBlock.text.length > 4096
          directStep.errorText = textBlock.text.slice(0, 4096)
        }
      }
    }
    return next(e)
  })

  on('turn.step', async function* ($, e, next) {
    if (e.agentId) throw new Error('当前会话不接受子代理回合')
    const scope = await controlScope($)
    stepScope = {turn:e.turnId, step:e.index, scope}
    const { modelOptions, modelBetas } = await post($, scope, 'begin', { turn: e.turnId, step: e.index, model: e.model })
    if (direct) directStep = { turn: e.turnId, step: e.index, scope, errorText: null, errorTextTruncated: false }
    const callback = observeCallback($, scope, e)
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
        const repair = await post($, scope, 'repair-history', {turn:directStep.turn, step:directStep.step})
        if (repair?.managed === true) {
          // 2.1.354 下由 append 层受管钩子在重入的核心步骤写入修复历史，避免 user 层触碰受管环境变量。
          retrying = true
          directStep.errorText = null
          directStep.errorTextTruncated = false
          callback?.retry()
          stream = next(e)
          return true
        }
        let messages = repair.messages
        if (typeof repair.part === 'string') {
          const parts = [repair.part]
          let offset = repair.next
          while (Number.isSafeInteger(offset)) {
            const more = await post($, scope, 'repair-history', {turn:directStep.turn, step:directStep.step, offset})
            if (typeof more.part !== 'string' || (more.next !== null && more.next <= offset)) throw new Error('修复历史分段无效')
            parts.push(more.part)
            offset = more.next
          }
          messages = JSON.parse(parts.join(''))
        }
        if (!Array.isArray(messages)) return false
        retrying = true
        directStep.errorText = null
        directStep.errorTextTruncated = false
        callback?.retry()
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
        callback?.update('iterator_wait', {iterator_wait_at_ms:Date.now()})
        try { item = await stream.next() }
        catch (error) {
          callback?.update('iterator_error', {}, true)
          if (await retryHistory()) continue
          throw error
        }
        if (item.done) {
          const response = item.value
          callback?.update('end_wait', {iterator_returned_at_ms:Date.now(), end_sent_at_ms:Date.now()}, true)
          const ended = await post($, scope, 'end', { turn: e.turnId, step: e.index, reason: response.stopReason,
            ...(direct ? {
              answer: response.answer, stopSequence: response.stopSequence,
              ...(directStep?.errorText !== null ? {
                errorText: directStep.errorText,
                errorTextTruncated: directStep.errorTextTruncated,
              } : {}),
            } : {}),
            usage: response.usage, serverTools: response.serverToolUses?.length ?? 0 })
          callback?.update('end_ack', {end_ack_at_ms:Date.now()}, true)
          if (ended?.repair && await retryHistory()) continue
          if (direct) directStep = null
          if (pending) for (const part of pending) yield part
          return item.value
        }
        const chunk = item.value
        const projected = direct && ['text', 'tool', 'input', 'thinking', 'stop'].includes(chunk.kind)
        callback?.update('chunk_returned', {iterator_returned_at_ms:Date.now(), last_chunk:projected ? chunk.kind : 'other'})
        if (projected) {
          callback?.update('chunk_wait', {chunk_sent_at_ms:Date.now()})
          const observed = await post($, scope, 'direct-chunk', { turn:directStep.turn, step:directStep.step, chunk })
          callback?.update('chunk_ack', {chunk_ack_at_ms:Date.now()})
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
    const scope = stepScope?.turn === e.turnId && stepScope?.step === e.index ? stepScope.scope : null
    await reportFailure($, scope, 'turn.step', new Error('原生模型步骤失败'))
    try { await post($, scope, 'failed') } catch (_) {}
    return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], stopReason: null, usage: null }
  })

  on('turn.complete', async ($, e, next) => {
    const result = await next(e)
    if (!e.agentId) {
      const scope = stepScope?.turn === e.turnId ? stepScope.scope : await controlScope($)
      await post($, scope, 'complete', { turn: e.turnId, aborted: e.isAborted })
    }
    return result
  })

  // 独立搜索仅开放给已消费本轮 PTY 标记的插件调用，仍由原版权限链核准。
  on('tool.call', ($, e, next) => activeSearch && next.origin?.plugin === 'flower-tui-session'
    && !e.agentId && e.tool === 'WebSearch' && e.query === activeSearch.query
    ? next(e) : { deny: '工具由客户端执行' })
    .catch(() => ({ deny: '工具由客户端执行' }))
  on('tool.check', ($, e, next) => activeSearch && next.origin?.plugin === 'flower-tui-session'
    && !e.agentId && e.tool === 'WebSearch' && e.input?.query === activeSearch.query
    ? next(e) : { decision: 'deny', reason: '工具由客户端执行' })
    .catch(() => ({ decision: 'deny' }))
  on('session.append', { door: 'tool-result' }, async ($, e, next) => {
    const ids = e.message.content.filter(b => b.type === 'tool_result').map(b => b.tool_use_id)
    let reply = await post($, await controlScope($), 'results', { ids })
    while (reply.pending) {
      reply = await post($, await controlScope($), 'results', { ids, ticket: reply.pending })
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
