// 官方启动请求继续由本进程建立 TLS，本机入口仅发放独立的连接许可。
const http = require('node:http')
const https = require('node:https')
const net = require('node:net')
const { readFileSync, writeFileSync, renameSync, unlinkSync } = require('node:fs')
const { urlToHttpOptions } = require('node:url')

const origin = 'https://api.anthropic.com'
const reads = new Map([
  ['/api/claude_code/policy_limits', '/policy-limits'],
  ['/api/oauth/profile', '/oauth-profile'],
  ['/api/claude_code/settings', '/managed-settings'],
])
const startupContext = Symbol('flowerStartupContext')
let startupSerial = 0

/** 保存启动读取的阶段元数据。@param req 原请求。@param stage 当前阶段。
 * @param fields 受控状态字段。@return 无。
 */
function observe(req, stage, fields = {}) {
  const context = req[startupContext]
  const path = context?.binding.startupTracePath
  if (!path) return
  const group = context.group
  if (context.registry.get(context.path) !== group) return
  if (fields.failed) group.failed = true
  if (stage === 'response' && (fields.status === 200 || fields.status === 304)) group.succeeded = true
  if ((stage === 'response' || stage === 'error') && !context.settled) {
    context.settled = true
    group.pending--
  }
  const temporary = path + '.' + process.pid + '.' + context.serial + '.tmp'
  try {
    let records = {}
    try { records = JSON.parse(readFileSync(path, 'utf8')) } catch {}
    const previous = records[context.path]
    const prior = previous?.serial === context.serial ? previous : {}
    const elapsed = Date.now() - context.startedAt
    records[context.path] = {...prior, id:context.scope?.id, reservation_id:context.scope?.reservation_id,
      started_at:context.startedAt, serial:context.serial, at:Date.now(), stage, duration_ms:elapsed,
      timings_ms:{...prior.timings_ms, [stage]:elapsed}, ...fields,
      pending:group.pending, failed:group.pending === 0 && group.failed && !group.succeeded}
    // 只保存三个固定 GET 的状态，原请求头、凭据和正文始终留在原客户端。
    writeFileSync(temporary, JSON.stringify(records), {mode:0o600, flag:'wx'})
    renameSync(temporary, path)
  } catch {} finally {
    try { unlinkSync(temporary) } catch {}
  }
}

/** 为本会话的官方启动 GET 管理 HTTPS 连接。@param binding 本机绑定。
 * @param options 原客户端的连接选项。@return 独立启动 Agent。
 */
class StartupAgent extends https.Agent {
  constructor(binding, options) {
    super(options)
    this.binding = binding
    this.tunnelBearer = null
  }

  /** 在每个请求加密前核对原预留，复用连接也走相同入口。
   * @param req 原 HTTP 请求。@param options 原连接选项。@return 无。
   */
  addRequest(req, options) {
    queueMicrotask(() => {
      if (req.destroyed) { req.onSocket(); return }
      let settled = false, permit
      const destroy = req.destroy
      const fail = error => {
        if (settled) return
        settled = true
        req.destroy = destroy
        if (permit) permit.destroy()
        // Agent 尚未分配 socket 时，onSocket 的原错误路径负责发出 error／close。
        req.onSocket(undefined, error)
      }
      req.destroy = function(error) {
        const result = destroy.call(this, error)
        fail(error)
        return result
      }
      let localPath
      try { localPath = reads.get(new URL(req.path, origin).pathname) }
      catch (error) { fail(error); return }
      if (req.method !== 'GET' || !localPath) {
        fail(new Error('当前请求不属于官方启动读取'))
        return
      }
      const endpoint = new URL(this.binding.endpoint)
      observe(req, 'permit')
      permit = http.request({
        hostname: endpoint.hostname, port: endpoint.port, path: localPath, method: 'GET', agent: false,
        headers: {
          Authorization: req.getHeader('authorization') ?? '',
          'X-Flower-Policy-Bearer': this.binding.bearer,
          'X-Flower-Startup-Permit': '1',
        },
      }, response => {
        const parts = []
        response.on('data', part => parts.push(part))
        response.on('error', fail)
        response.on('end', () => {
          if (settled) return
          try {
            if (response.statusCode !== 200) {
              observe(req, 'permit_denied', {failed:true, permit_status:response.statusCode})
              throw new Error('官方启动读取未取得账号许可')
            }
            observe(req, 'permit_ok', {permit_status:response.statusCode})
            const value = JSON.parse(Buffer.concat(parts).toString())
            if (typeof value.tunnel_bearer !== 'string') throw new Error('官方启动连接缺少本机许可')
            if (this.tunnelBearer && this.tunnelBearer !== value.tunnel_bearer) {
              // 代理配置换代后只清理空闲连接，在途请求继续沿原通道收尾。
              for (const entries of Object.values(this.freeSockets)) {
                for (const socket of entries) socket.destroy()
              }
            }
            this.tunnelBearer = value.tunnel_bearer
            settled = true
            req.destroy = destroy
            super.addRequest(req, { ...options, flowerStartupKey: value.tunnel_bearer, flowerStartupRequest: req })
          } catch (error) {
            if (settled) req.destroy(error)
            else fail(error)
          }
        })
      })
      const cancel = () => permit.destroy()
      req.once('close', cancel)
      permit.once('close', () => req.off('close', cancel))
      permit.on('error', fail)
      permit.end()
    })
  }

  /** 将代理配置代次纳入连接复用身份。@param options 当前请求选项。@return 连接缓存键。
   */
  getName(options) {
    return super.getName(options) + ':' + (options.flowerStartupKey ?? '')
  }

  /** 取得本机 CONNECT 后，由原 HTTPS Agent 在同一 CLI 内建立 TLS。
   * @param options 原 TLS／连接选项。@param callback Agent 的异步建连回执。@return 无。
   */
  createConnection(options, callback) {
    const endpoint = new URL(this.binding.endpoint)
    const socket = net.connect({ host: endpoint.hostname, port: Number(endpoint.port) })
    const { flowerStartupRequest: request, ...connectionOptions } = options
    observe(request, 'connect')
    const destroy = request.destroy
    let replied = false
    let buffered = Buffer.alloc(0)
    const fail = error => {
      if (replied) return
      replied = true
      request.destroy = destroy
      socket.destroy()
      callback(error)
    }
    // 异步 CONNECT 尚未交回 socket 时，原请求的取消也必须结束这条正在建立的连接。
    request.destroy = function(error) {
      const result = destroy.call(this, error)
      fail(error ?? new Error('官方启动请求已取消'))
      return result
    }
    socket.once('error', fail)
    const closed = () => {
      if (!replied) fail(new Error('官方启动连接在代理握手前关闭'))
    }
    socket.once('close', closed)
    socket.once('connect', () => {
      socket.write('CONNECT api.anthropic.com:443 HTTP/1.1\r\n'
        + 'Host: api.anthropic.com:443\r\n'
        + 'Proxy-Authorization: Bearer ' + options.flowerStartupKey + '\r\n\r\n')
    })
    const receive = part => {
      buffered = Buffer.concat([buffered, part])
      const end = buffered.indexOf('\r\n\r\n')
      if (end < 0) return
      if (!/^HTTP\/1\.[01] 200(?: |\r\n)/.test(buffered.subarray(0, end + 2).toString('latin1'))) {
        const status = /^HTTP\/1\.[01] (\d{3})/.exec(buffered.subarray(0, end + 2).toString('latin1'))
        observe(request, 'connect_denied', {failed:true, connect_status:status ? Number(status[1]) : null})
        fail(new Error('账号代理拒绝官方启动连接'))
        return
      }
      socket.off('data', receive)
      socket.off('error', fail)
      socket.off('close', closed)
      const tail = buffered.subarray(end + 4)
      observe(request, 'connect_ok', {connect_status:200})
      if (tail.length) socket.unshift(tail)
      try {
        // TLS 连接可能长期复用，握手期的原请求引用在交接后退出连接选项。
        const secured = super.createConnection({ ...connectionOptions, socket })
        replied = true
        request.destroy = destroy
        callback(null, secured)
      } catch (error) { fail(error) }
    }
    socket.on('data', receive)
  }
}

/** 安装三个官方 GET 的本机授权和原生 HTTPS 路径。
 * @param bindingPath 当前会话绑定文件。@return 无。
 */
function installStartupHTTPS(bindingPath) {
  const original = https.request
  const agents = new WeakMap()
  const registry = new Map()
  https.request = function(input, options, callback) {
    const extra = options && typeof options === 'object' ? options : {}
    const target = typeof input === 'string' || input instanceof URL
      ? { ...urlToHttpOptions(new URL(input)), ...extra } : { ...input, ...extra }
    let pathname
    try { pathname = new URL(target.path ?? '/', origin).pathname }
    catch { return original.apply(this, arguments) }
    if (target.protocol !== 'https:' || String(target.hostname).toLowerCase().replace(/\.$/, '') !== 'api.anthropic.com'
        || (target.port && Number(target.port) !== 443) || String(target.method ?? 'GET').toUpperCase() !== 'GET'
        || !reads.has(pathname)) return original.apply(this, arguments)
    const binding = JSON.parse(readFileSync(bindingPath, 'utf8'))
    const endpoint = new URL(binding.endpoint)
    if (endpoint.protocol !== 'http:' || endpoint.hostname !== '127.0.0.1' || !endpoint.port) {
      throw new Error('官方启动读取缺少本会话控制入口')
    }
    const previous = target.agent && typeof target.agent === 'object' ? target.agent : https.globalAgent
    let agent = agents.get(previous)
    if (!agent || agent.binding.endpoint !== binding.endpoint || agent.binding.bearer !== binding.bearer) {
      if (agent) agent.destroy()
      agent = new StartupAgent(binding, { ...previous.options, keepAlive: target.agent !== false })
      if (target.agent !== false) agents.set(previous, agent)
    }
    // 请求头与原路径直接进入原客户端。私有授权仅在本机 GET 和 CONNECT 中使用。
    const request = original.call(this, { ...target, agent, createConnection: undefined },
      typeof options === 'function' ? options : callback)
    let scope
    if (binding.controlPath) {
      try { scope = JSON.parse(readFileSync(binding.controlPath, 'utf8')) } catch {}
    }
    const path = reads.get(pathname)
    let group = registry.get(path)
    if (!group || group.id !== scope?.id || group.pending === 0) {
      group = {id:scope?.id, pending:0, failed:false, succeeded:false}
      registry.set(path, group)
    }
    group.pending++
    request[startupContext] = {binding, scope, path, group, registry, serial:++startupSerial, startedAt:Date.now()}
    observe(request, 'request')
    request.once('response', response => observe(request, 'response', {
      status:response.statusCode, failed:response.statusCode >= 400,
    }))
    request.once('error', error => observe(request, 'error', {failed:true,
      error_code:typeof error?.code === 'string' && /^[A-Z][A-Z0-9_]{0,63}$/.test(error.code) ? error.code : 'local_error',
    }))
    return request
  }
}

module.exports = { installStartupHTTPS }
