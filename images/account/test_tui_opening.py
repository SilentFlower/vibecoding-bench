"""用真实 Node 流核对原生旁读快照，保持模型字节及公开执行边界。"""

import json
import os
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
from unittest import TestCase


class OpeningTests(TestCase):
    """验证断流和超时之前已经持久保存的边界事实。"""

    def test_empty_context_requires_original_usage_and_clean_message_stop(self):
        """实际读取零块 SSE，只为同一完整响应回传开场及最终用量。@return 无。"""
        script = r"""
const fs = require('node:fs')
const Module = require('node:module')
const assert = require('node:assert/strict')
const file = process.argv[2]
const plugin = new Module(file, module)
plugin.filename = file
plugin.paths = module.paths
const start = {type:'message_start',message:{type:'message',content:[],usage:{input_tokens:37,output_tokens:1}}}
const delta = {type:'message_delta',delta:{stop_reason:'model_context_window_exceeded'},usage:{output_tokens:0}}
const stop = {type:'message_stop'}
const error = {type:'error',error:{type:'api_error',message:'合成断流'}}
const opening = usage => ({...start,message:{...start.message,usage:{...start.message.usage,...usage}}})
const ending = usage => ({...delta,usage:{...delta.usage,...usage}})
const unknown = {cache_read_input_tokens:null,cache_creation_input_tokens:null,cache_creation:null}
const cached = {cache_read_input_tokens:11,cache_creation_input_tokens:3,
  cache_creation:{ephemeral_5m_input_tokens:2,ephemeral_1h_input_tokens:1}}
const basic = {opening:start.message.usage,usage:{input_tokens:37,output_tokens:0}}
const expected = {
  complete:basic, nullOpening:basic, nullInput:basic, unknownCache:basic,
  nullCache:{opening:opening(cached).message.usage,usage:{...basic.usage,...cached}},
  override:{opening:opening(cached).message.usage,usage:{...basic.usage,...cached,input_tokens:39,cache_read_input_tokens:0}},
}
const cases = {
  complete:[start,delta,stop],
  nullOpening:[opening(unknown),delta,stop],
  nullInput:[start,ending({input_tokens:null}),stop],
  nullCache:[opening(cached),ending(unknown),stop],
  unknownCache:[opening(unknown),ending({...unknown,input_tokens:null}),stop],
  override:[opening(cached),ending({input_tokens:39,cache_read_input_tokens:0}),stop],
  missing:[start,delta],
  noUsage:[start,{...delta,usage:{}},stop],
  noInput:[opening({input_tokens:null}),delta,stop],
  nullOutput:[start,ending({output_tokens:null}),stop],
  fractionalOutput:[start,ending({output_tokens:0.5}),stop],
  invalidInput:[start,ending({input_tokens:'37'}),stop],
  invalidCache:[opening(cached),ending({cache_read_input_tokens:1.5}),stop],
  wrongReason:[start,{...delta,delta:{stop_reason:'refusal'}},stop],
  streamError:[start,delta,error],
  errorThenStop:[start,delta,error,stop],
  duplicate:[start,delta,delta,stop],
  text:[start,{type:'content_block_start',index:0,content_block:{type:'text',text:''}},
        {type:'content_block_stop',index:0},delta,stop],
}
let wire
globalThis.Bun = { FetchSession: class {
  async fetch() { return new Response(wire, {headers:{'content-type':'text/event-stream'}}) }
} }
plugin._compile(fs.readFileSync(file, 'utf8') + '\nmodule.exports = callback => { transport = callback }', file)
;(async () => {
  const session = new Bun.FetchSession()
  for (const [name, events] of Object.entries(cases)) {
    const calls = []
    plugin.exports(async (action, data) => {
      if (action === 'offer') return {ticket:name}
      if (action !== 'status') calls.push({action,data})
      return {}
    })
    wire = events.map(event => 'data: '+JSON.stringify(event)+'\n\n').join('')
    const response = await session.fetch('https://api.anthropic.com/v1/messages', {method:'POST',body:'{}'})
    assert.equal(await new Response(response.body).text(), wire)
    const payload = expected[name] ?? (events.includes(error) ? {error:'api_error'} : null)
    assert.deepEqual(calls, payload ? [{action:'empty-context',data:{ticket:name,...payload}}] : [], name)
  }
})().catch(error => {console.error(error);process.exitCode = 1})
"""
        with TemporaryDirectory() as folder:
            result = run(["node", "-", str(Path(__file__).with_name("tui-mod") / "hooks/opening-usage.cjs")],
                         input=script, text=True, capture_output=True, timeout=10,
                         env={**os.environ, "CLAUDE_CONFIG_DIR": folder, "FLOWER_TUI_DIRECT_REQUIRED": "1",
                              "FLOWER_TUI_PROCESS_EGRESS": "test-only"})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_raw_tool_progress_preserves_bytes_and_distinguishes_client_and_server_tools(self):
        """原生客户端工具闭合可保留未交付快照，服务端工具及未知边界沿原保护。@return 无。"""
        script = r"""
const fs = require('node:fs')
const Module = require('node:module')
const file = process.argv[2]
const plugin = new Module(file, module)
plugin.filename = file
plugin.paths = module.paths
plugin._compile(fs.readFileSync(file, 'utf8') + '\nmodule.exports = { opening, streamObservation }', file)
const { opening, streamObservation } = plugin.exports
const start = {type:'message_start',message:{type:'message',content:[],usage:{input_tokens:1,output_tokens:0}}}
const tool = {type:'content_block_start',index:0,content_block:{type:'tool_use',id:'tool-fixture',name:'Bash',input:{}}}
const delta = {type:'content_block_delta',index:0,delta:{type:'input_json_delta',partial_json:'{}'}}
const close = {type:'content_block_stop',index:0}
const cases = {
  partial:[start,tool,delta],
  closed:[start,tool,delta,close],
  complete:[start,tool,delta,close,{type:'message_delta',delta:{stop_reason:'tool_use'}},{type:'message_stop'}],
  full_input:[start,{...tool,content_block:{...tool.content_block,input:{command:'fixture'}}}],
  server:[start,tool,{type:'content_block_start',index:1,content_block:{type:'server_tool_use'}}],
  server_first:[start,{type:'content_block_start',index:0,content_block:{type:'server_tool_use'}}],
  invalid:[start,tool,{...delta,index:1}],
  after_stop:[start,tool,delta,close,{type:'message_stop'},tool],
  fragment:[start,tool,'data: {"type":'],
  utf8_fragment:[start,tool,Buffer.concat([Buffer.from('data: "'), Buffer.from('字').subarray(0, 1)])],
  cancelled:[start,tool,delta],
  signal_cancel:[start,tool,delta],
  signal_timeout:[start,tool,delta],
  stalled:[start,tool,delta,{type:'ping'}],
  large:[start,tool,{...delta,delta:{type:'input_json_delta',partial_json:'x'.repeat(256*1024)}}],
}
;(async () => {
  const result = {}
  const tracePath = process.env.CLAUDE_CONFIG_DIR+'/flower-stream-read.json'
  let prior
  for (const [name, events] of Object.entries(cases)) {
    for (const entry of fs.readdirSync(process.env.CLAUDE_CONFIG_DIR)) fs.unlinkSync(process.env.CLAUDE_CONFIG_DIR+'/'+entry)
    const parts = events.map(e => Buffer.isBuffer(e) ? e : Buffer.from(typeof e === 'string' ? e : 'data: '+JSON.stringify(e)+'\n\n'))
    const abort = name.startsWith('signal_') ? new AbortController() : undefined
    let controller
    const raw = new ReadableStream({start(c) {
      controller = c
      for (const bytes of parts) c.enqueue(bytes)
      if (name !== 'stalled' && !abort) c.close()
    }})
    const scope = Object.keys(result).length.toString(16).padStart(32, '0')
    const reader = opening(raw, 'req_fixture', abort?.signal, undefined, streamObservation(scope)).getReader()
    const received = []
    for (const bytes of parts) received.push((await reader.read()).value)
    if (!Buffer.concat(received).equals(Buffer.concat(parts))) throw Error('原字节发生变化')
    if (name === 'cancelled') await reader.cancel()
    else if (abort) {
      const error = new DOMException('合成流中断', name === 'signal_timeout' ? 'TimeoutError' : 'AbortError')
      abort.abort(error)
      controller.error(error)
      try { await reader.read() } catch {}
    }
    else if(name !== 'stalled') await reader.read()
    else {
      prior = { reader, pending: reader.read() }
      await new Promise(resolve => setTimeout(resolve, 1050))
    }
    const progress = JSON.parse(fs.readFileSync(process.env.CLAUDE_CONFIG_DIR+'/flower-tool-progress.json'))
    if (name === 'large') {
      // 旧轮仍可取消，迟到的取消不能替换新许可的原始快照。
      await prior.reader.cancel()
      await prior.pending
    }
    result[name] = {recoverable:progress.recoverable,interrupted:progress.interrupted,blocked:progress.blocked,
      legacy:fs.existsSync(process.env.CLAUDE_CONFIG_DIR+'/flower-interrupted-tool.json'),
      trace:JSON.parse(fs.readFileSync(tracePath)), scope}
  }
  fs.unlinkSync(tracePath)
  const disabled = opening(new ReadableStream({start(c){c.close()}}), 'req_fixture').getReader()
  await disabled.read()
  if (fs.existsSync(tracePath)) throw Error('未开启的旁读产生了额外快照')
  process.stdout.write(JSON.stringify(result))
})().catch(error => {process.stderr.write(String(error));process.exitCode=1})
"""
        with TemporaryDirectory() as folder:
            result = run(["node", "-", str(Path(__file__).with_name("tui-mod") / "hooks/opening-usage.cjs")],
                         input=script, text=True, capture_output=True, timeout=10,
                         env={**os.environ, "CLAUDE_CONFIG_DIR": folder, "FLOWER_TUI_DIRECT_REQUIRED": "0",
                              "FLOWER_TUI_PROCESS_EGRESS": ""})
        self.assertEqual(result.returncode, 0, result.stderr)
        states = json.loads(result.stdout)
        for name in ("partial", "closed", "complete", "full_input", "stalled", "large"):
            self.assertTrue(states[name]["recoverable"], name)
        for name in ("server", "server_first", "invalid", "after_stop", "fragment", "utf8_fragment",
                     "cancelled", "signal_cancel", "signal_timeout"):
            self.assertFalse(states[name]["recoverable"], name)
        for name in ("server", "server_first", "invalid", "after_stop"):
            self.assertTrue(states[name]["blocked"], name)
        for name in ("fragment", "utf8_fragment", "signal_timeout"):
            self.assertFalse(states[name]["blocked"], name)
            self.assertTrue(states[name]["interrupted"], name)
        for name in ("cancelled", "signal_cancel"):
            self.assertFalse(states[name]["interrupted"], name)
        self.assertTrue(states["partial"]["legacy"])
        self.assertFalse(states["closed"]["legacy"])
        self.assertFalse(states["complete"]["interrupted"])
        self.assertFalse(states["stalled"]["interrupted"])
        stalled = states["stalled"]["trace"]
        self.assertEqual(stalled["read_state"], "waiting")
        self.assertEqual(stalled["last_event"], "content_block_delta")
        self.assertGreaterEqual(stalled["last_ping_at_ms"], stalled["last_event_at_ms"])
        self.assertEqual((stalled["input_deltas"], stalled["input_bytes"]), (1, 2))
        self.assertNotIn("message_stop_at_ms", stalled)
        complete = states["complete"]["trace"]
        self.assertEqual(complete["last_event"], "message_stop")
        self.assertEqual(complete["end"], "eof")
        self.assertEqual(complete["tool_blocks_closed"], 1)
        self.assertIn("message_stop_at_ms", complete)
        self.assertEqual(states["cancelled"]["trace"]["end"], "cancelled")
        self.assertEqual(states["large"]["trace"]["scope"], states["large"]["scope"])
        self.assertEqual(states["large"]["trace"]["input_bytes"], 256 * 1024)

    def test_error_metadata_is_bounded_redacted_and_bound_to_response(self):
        """核对错误体停滞、越界、错配及正确错误的脱敏摘要。@return 无。"""
        script = r"""
const fs = require('node:fs')
const Module = require('node:module')
const assert = require('node:assert/strict')
const file = process.argv[2], mod = new Module(file, module)
mod.filename=file
mod.paths=module.paths
mod._compile(fs.readFileSync(file,'utf8')+'\nmodule.exports=observeModelError;', file)
const id='req_Example', path=process.env.CLAUDE_CONFIG_DIR+'/flower-model-error.json'
const payload={type:'error',request_id:id,error:{type:'invalid_request_error',
    message:'messages.4.content.0: tool_use without tool_result: private-fixture',details:{secret:'private-fixture'}}}
;(async()=>{
  for(const [name,make] of Object.entries({
    valid:()=>new Response(JSON.stringify(payload),{status:400}),
    stale:()=>new Response(JSON.stringify({...payload,request_id:'req_Old'}),{status:400}),
    malformed:()=>new Response('{',{status:400}),
    excessive:()=>new Response('x'.repeat(17000),{status:400}),
    stalled:()=>new Response(new ReadableStream({start(c){c.enqueue(Buffer.from('{'))}}),{status:400}),
  })) {
    fs.rmSync(path,{force:true})
    const response=make(), start=Date.now()
    try {await mod.exports(response,id)} catch(e){if(name!=='malformed') throw e}
    if(name==='valid') {
      const body=JSON.parse(fs.readFileSync(path))
      assert.deepEqual(body,{pid:process.pid,request:id,status:400,type:'invalid_request_error',reason:'tool_pair',field:'messages.4.content.0'})
      assert.deepEqual(await response.json(),payload)
    } else assert.ok(!fs.existsSync(path),name)
    if(name==='stalled') assert.ok(Date.now()-start<2000)
  }
  process.exit(0)
})().catch(e=>{console.error(e);process.exit(1)})
"""
        with TemporaryDirectory() as folder:
            result = run(["node", "-", str(Path(__file__).with_name("tui-mod") / "hooks/opening-usage.cjs")],
                         input=script, text=True, capture_output=True, timeout=8,
                         env={**os.environ, "CLAUDE_CONFIG_DIR": folder, "FLOWER_TUI_DIRECT_REQUIRED": "0"})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_transport_offer_chunks_large_body_under_limit_without_splitting_surrogates(self):
        """2.1.293 传输层对小正文单发、大正文按 UTF-16 安全边界分段交付 /transport/offer，避免二次 JSON 编码超 10 MiB。@return 无。"""
        script = r"""
const assert = require('node:assert/strict')
const http = require('node:http')
const file = process.argv[2]
const BODY_LIMIT = 10 * 1024 * 1024
const CHUNK = 512 * 1024
const received = []
let maxWireBytes = 0

class FakeFetchSession {
  async fetch(input, init) {
    return new Response(JSON.stringify({ok: true, len: init.body.length}), {
      status: 200,
      headers: {'content-type': 'application/json', 'request-id': 'req_ChunkTest'},
    })
  }
}

;(async () => {
  const server = http.createServer((req, res) => {
    const chunks = []
    req.on('data', c => chunks.push(c))
    req.on('end', () => {
      const raw = Buffer.concat(chunks)
      maxWireBytes = Math.max(maxWireBytes, raw.length)
      assert.ok(raw.length > 0 && raw.length <= BODY_LIMIT, `wire size ${raw.length} exceeded BODY_LIMIT`)
      assert.equal(req.headers.authorization, 'Bearer test-egress-secret')
      const body = JSON.parse(raw.toString('utf8'))
      received.push({path: req.url, body})
      res.writeHead(200, {'Content-Type': 'application/json'})
      if (req.url === '/transport/offer') {
        if (typeof body.body_part === 'string' && body.last !== true) {
          res.end('{}')
        } else {
          res.end(JSON.stringify({ticket: 'tk_ok'}))
        }
      } else {
        res.end('{}')
      }
    })
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()
  process.env.FLOWER_TUI_LOOPBACK_PORT = String(port)
  process.env.FLOWER_TUI_PROCESS_EGRESS = 'test-egress-secret'
  process.env.FLOWER_TUI_DIRECT_REQUIRED = '1'
  globalThis.Bun = { FetchSession: FakeFetchSession }
  require(file)

  const session = new globalThis.Bun.FetchSession()
  const url = 'https://api.anthropic.com/v1/messages?beta=true'

  // 1) 小正文：单次发送 {url, body}
  const smallBody = JSON.stringify({model: 'claude-opus-5-5', messages: [{role: 'user', content: 'hi'}]})
  const r1 = await session.fetch(url, {method: 'POST', body: smallBody})
  assert.equal(r1.status, 200)
  const smallOffers = received.filter(r => r.path === '/transport/offer')
  assert.equal(smallOffers.length, 1)
  assert.equal(smallOffers[0].body.body, smallBody)
  assert.equal(smallOffers[0].body.body_part, undefined)

  // 2) 大正文：在 512 KiB 边界放置 UTF-16 代理对 🪶，并包含高比例引号/反斜杠确保未分段时二次编码将超 10 MiB
  received.length = 0
  const prefix = 'a'.repeat(CHUNK - 1) + '🪶'
  const escapedBlock = '"\\\\n\\"'.repeat(1_200_000)
  const largeBody = JSON.stringify({model: 'claude-opus-5-5', text: prefix + escapedBlock})
  assert.ok(Buffer.byteLength(JSON.stringify({url, body: largeBody})) > BODY_LIMIT, 'fixture must exceed 10 MiB unchunked')
  const r2 = await session.fetch(url, {method: 'POST', body: largeBody})
  assert.equal(r2.status, 200)
  const offers = received.filter(r => r.path === '/transport/offer')
  assert.ok(offers.length > 2, 'large body must be chunked')
  let assembled = ''
  for (let i = 0; i < offers.length; i++) {
    const item = offers[i].body
    assert.equal(item.url, url)
    assert.equal(item.part, i)
    assert.equal(item.last, i === offers.length - 1)
    assert.equal(item.body, undefined)
    // 验证任何分片尾字符都不是未配对的高代理项
    const lastCode = item.body_part.charCodeAt(item.body_part.length - 1)
    assert.ok(!(lastCode >= 0xD800 && lastCode <= 0xDBFF), `split surrogate at part ${i}`)
    assembled += item.body_part
  }
  assert.equal(assembled, largeBody)
  assert.ok(maxWireBytes < BODY_LIMIT, `max wire bytes ${maxWireBytes} must stay under BODY_LIMIT`)
  const statuses = received.filter(r => r.path === '/transport/status')
  assert.equal(statuses.length, 1)
  assert.equal(statuses[0].body.ticket, 'tk_ok')

  server.close()
  process.exit(0)
})().catch(e => { console.error(e); process.exit(1) })
"""
        with TemporaryDirectory() as folder:
            result = run(["node", "-", str(Path(__file__).with_name("tui-mod") / "hooks/opening-usage.cjs")],
                         input=script, text=True, capture_output=True, timeout=20,
                         env={**os.environ, "CLAUDE_CONFIG_DIR": folder})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_safeguard_results_converges_before_stop_and_fails_closed_on_transport_error(self):
        """多帧 safeguard_results 在 message_stop 前收敛一次性交付；回传失败或载荷无效时 fail-closed 中止流。@return 无。"""
        script = r"""
const assert = require('node:assert/strict')
const http = require('node:http')
const file = process.argv[2]

const events = []
let failSafeguard = false
let nextFrames = []

class FakeFetchSession {
  async fetch() {
    const frames = nextFrames.slice()
    const stream = new ReadableStream({
      start(controller) {
        for (const frame of frames) controller.enqueue(new TextEncoder().encode(frame))
        controller.close()
      },
    })
    return new Response(stream, {
      status: 200,
      headers: {'content-type': 'text/event-stream', 'request-id': 'req_Safeguard1'},
    })
  }
}

;(async () => {
  const server = http.createServer((req, res) => {
    const chunks = []
    req.on('data', c => chunks.push(c))
    req.on('end', () => {
      const body = JSON.parse(Buffer.concat(chunks).toString('utf8'))
      events.push({path: req.url, body})
      if (req.url === '/transport/safeguard-results' && failSafeguard) {
        res.writeHead(409, {'Content-Type': 'application/json'})
        res.end('{}')
        return
      }
      res.writeHead(200, {'Content-Type': 'application/json'})
      res.end(req.url === '/transport/offer' ? JSON.stringify({ticket: 'tk_sg'}) : '{}')
    })
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  const { port } = server.address()
  process.env.FLOWER_TUI_LOOPBACK_PORT = String(port)
  process.env.FLOWER_TUI_PROCESS_EGRESS = 'sg-secret'
  process.env.FLOWER_TUI_DIRECT_REQUIRED = '1'
  globalThis.Bun = { FetchSession: FakeFetchSession }
  require(file)

  const session = new globalThis.Bun.FetchSession()
  const url = 'https://api.anthropic.com/v1/messages?beta=true'
  const firstResult = [{type: 'dangerous_tool_use', status: {type: 'available', tool_uses: {toolu_1: {type: 'evaluated', outcome: 'not_flagged'}}}}]
  const finalResult = [{type: 'dangerous_tool_use', status: {type: 'available', tool_uses: {toolu_1: {type: 'evaluated', outcome: 'flagged', explanation: 'danger'}}}}]

  // 1) 多帧 message_delta 跨分片到达，收敛为最终结果并在放行 message_stop 前一次性交付
  nextFrames = [
    'event: message_start\ndata: {"type":"message_start","message":{"type":"message","content":[],"usage":{"input_tokens":5,"output_tokens":0}}}\n\n',
    'event: message_delta\ndata: ' + JSON.stringify({type: 'message_delta', delta: {stop_reason: 'tool_use', safeguard_results: firstResult}, usage: {output_tokens: 3}}) + '\n\n',
    'event: message_delta\ndata: ' + JSON.stringify({type: 'message_delta', delta: {safeguard_results: finalResult}}) + '\n\n',
    'event: message_stop\ndata: {"type":"message_stop"}\n\n',
  ]
  const res1 = await session.fetch(url, {method: 'POST', body: '{"model":"claude-opus-5-5"}'})
  const reader1 = res1.body.getReader()
  let seenStopBeforeCallback = false
  let text1 = ''
  for (;;) {
    const part = await reader1.read()
    if (part.done) break
    const chunk = new TextDecoder().decode(part.value)
    text1 += chunk
    if (chunk.includes('message_stop')) {
      const sent = events.filter(e => e.path === '/transport/safeguard-results')
      seenStopBeforeCallback = sent.length === 0
    }
  }
  assert.equal(seenStopBeforeCallback, false, 'safeguard-results must arrive before message_stop reaches CLI')
  assert.ok(text1.includes('message_stop'))
  const sent1 = events.filter(e => e.path === '/transport/safeguard-results')
  assert.equal(sent1.length, 1)
  assert.deepEqual(sent1[0].body, {ticket: 'tk_sg', results: finalResult})

  // 2) 回调失败时必须 fail-closed 报错，严禁放行 message_stop 导致下游 mock_allow 反转真 flagged
  events.length = 0
  failSafeguard = true
  const res2 = await session.fetch(url, {method: 'POST', body: '{"model":"claude-opus-5-5"}'})
  const reader2 = res2.body.getReader()
  let failed = false
  let sawStopOnFail = false
  try {
    for (;;) {
      const part = await reader2.read()
      if (part.done) break
      if (new TextDecoder().decode(part.value).includes('message_stop')) sawStopOnFail = true
    }
  } catch {
    failed = true
  }
  assert.equal(failed, true, 'stream must fail closed when safeguard-results transport fails')
  assert.equal(sawStopOnFail, false, 'message_stop must not be enqueued when safeguard-results fails')

  // 3) 上游给出畸形 safeguard_results 时同样 fail-closed
  events.length = 0
  failSafeguard = false
  nextFrames = [
    'event: message_start\ndata: {"type":"message_start","message":{"type":"message","content":[],"usage":{"input_tokens":5,"output_tokens":0}}}\n\n',
    'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn","safeguard_results":"bad"}}\n\n',
    'event: message_stop\ndata: {"type":"message_stop"}\n\n',
  ]
  const res3 = await session.fetch(url, {method: 'POST', body: '{"model":"claude-opus-5-5"}'})
  const reader3 = res3.body.getReader()
  let invalidFailed = false
  try {
    for (;;) {
      const part = await reader3.read()
      if (part.done) break
    }
  } catch {
    invalidFailed = true
  }
  assert.equal(invalidFailed, true, 'malformed safeguard_results must fail closed')
  assert.equal(events.filter(e => e.path === '/transport/safeguard-results').length, 0)

  server.close()
  process.exit(0)
})().catch(e => { console.error(e); process.exit(1) })
"""
        with TemporaryDirectory() as folder:
            result = run(["node", "-", str(Path(__file__).with_name("tui-mod") / "hooks/opening-usage.cjs")],
                         input=script, text=True, capture_output=True, timeout=20,
                         env={**os.environ, "CLAUDE_CONFIG_DIR": folder})
        self.assertEqual(result.returncode, 0, result.stderr)

