"""用真实 Node 流核对原生旁读快照，保持模型字节及公开执行边界。"""

import json
import os
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
from unittest import TestCase


class OpeningTests(TestCase):
    """验证断流和超时之前已经持久保存的边界事实。"""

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
