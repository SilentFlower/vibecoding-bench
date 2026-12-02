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
plugin._compile(fs.readFileSync(file, 'utf8') + '\nmodule.exports = opening', file)
const opening = plugin.exports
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
  invalid:[start,tool,{...delta,index:1}],
  fragment:[start,tool,'data: {"type":'],
  cancelled:[start,tool,delta],
  stalled:[start,tool,delta],
  large:[start,tool,{...delta,delta:{type:'input_json_delta',partial_json:'x'.repeat(256*1024)}}],
}
;(async () => {
  const result = {}
  for (const [name, events] of Object.entries(cases)) {
    for (const entry of fs.readdirSync(process.env.CLAUDE_CONFIG_DIR)) fs.unlinkSync(process.env.CLAUDE_CONFIG_DIR+'/'+entry)
    const parts = events.map(e => Buffer.from(typeof e === 'string' ? e : 'data: '+JSON.stringify(e)+'\n\n'))
    const raw = new ReadableStream({start(c) {for (const bytes of parts) c.enqueue(bytes); if(name !== 'stalled') c.close()}})
    const reader = opening(raw, 'req_fixture').getReader()
    const received = []
    for (const bytes of parts) received.push((await reader.read()).value)
    if (!Buffer.concat(received).equals(Buffer.concat(parts))) throw Error('原字节发生变化')
    if (name === 'cancelled') await reader.cancel()
    else if(name !== 'stalled') await reader.read()
    const progress = JSON.parse(fs.readFileSync(process.env.CLAUDE_CONFIG_DIR+'/flower-tool-progress.json'))
    result[name] = {recoverable:progress.recoverable,interrupted:progress.interrupted,
      legacy:fs.existsSync(process.env.CLAUDE_CONFIG_DIR+'/flower-interrupted-tool.json')}
    if(name === 'stalled') await reader.cancel()
  }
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
        for name in ("server", "invalid", "fragment", "cancelled"):
            self.assertFalse(states[name]["recoverable"], name)
        self.assertTrue(states["partial"]["legacy"])
        self.assertFalse(states["closed"]["legacy"])
        self.assertFalse(states["complete"]["interrupted"])
        self.assertFalse(states["stalled"]["interrupted"])
