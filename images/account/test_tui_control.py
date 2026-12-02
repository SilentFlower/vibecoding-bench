"""核对两个实际 Mod 的控制等待、取消和失败归属。"""

from pathlib import Path
from shutil import which
from subprocess import run
from unittest import TestCase


class ControlWaitTests(TestCase):
    """用实际钩子函数和确定性时钟核对重试边界。"""

    def test_both_mods_wait_only_for_unsent_policy_checks(self):
        """策略等待可取消，普通失败一次收口，正常投递直接返回。@return 无。"""
        node = which("node")
        if node is None:
            self.skipTest("本机没有 Node")
        script = r"""
const fs = require('node:fs')
const assert = require('node:assert/strict')
;(async () => {
for (const path of process.argv.slice(1)) {
  const direct = path.includes('tui-direct-mod')
  const original = fs.readFileSync(path,'utf8').split('export function register')[0]
      .split('\n').filter(line => !line.startsWith('import ')).join('\n')
  let now = 1000, timerCalls = 0, onWait = () => {}
  const savedNow = Date.now
  Date.now = () => now
  try {
    const binding = {endpoint:'local',bearer:'synthetic',controlPath:'control',failurePath:'failure',startupTracePath:'trace'}
    const scope = {id:'current',deadline_unix_ms:4000,cancelled:false}
    let current = {...scope}, trace = {}, calls = 0, fails = 0, error = new Error("Couldn't verify your organization's policy for network access")
    const files = new Map()
    const $ = {fs:{read:async path => path==='control' ? JSON.stringify(current) : path==='trace' ? JSON.stringify(trace) : files.get(path),
      write:async (path,text) => files.set(path,text)},http:{fetch:async () => {calls++;if(fails-- > 0) throw error;return {ok:true,text:'{}'}}}}
    const source = 'const {endpoint,bearer,controlPath,failurePath,startupTracePath}=binding;'+original+';return {controlFetch,post}'
    const functions = new Function('binding','setTimeout',source)(binding,(callback,ms) => {timerCalls++;now+=ms;onWait();callback()})
    const fetch = () => direct ? functions.controlFetch($,binding,scope,'local',{}) : functions.controlFetch($,scope,'local',{})
    const post = () => direct ? functions.post($,binding,scope,'begin',{}) : functions.post($,scope,'begin',{})
    await fetch();assert.equal(calls,1);assert.equal(timerCalls,0)
    fails=2;await fetch();assert.equal(calls,4);assert.equal(timerCalls,2)
    for (const change of [() => {current.cancelled=true},() => {current.id='next'},() => {now=scope.deadline_unix_ms}]) {
      current={...scope};now=1000;fails=10;onWait=change;const before=calls
      await assert.rejects(fetch);assert.equal(calls-before,1)
    }
    current={...scope};now=1000;onWait=()=>{};error=new Error('组织明确禁止');fails=10
    let before=calls;await assert.rejects(post);assert.equal(calls-before,1)
    assert.equal(JSON.parse(files.get('failure')).id,scope.id)
    const first=files.get('failure');error=new Error('ECONNRESET synthetic');fails=10
    await assert.rejects(post);assert.equal(files.get('failure'),first)
    error=new Error("Couldn't verify your organization's policy");fails=10;trace={'/policy-limits':{id:scope.id,failed:true}}
    before=calls;await assert.rejects(fetch);assert.equal(calls-before,1)
  } finally { Date.now = savedNow }
}
})().catch(error=>{console.error(error);process.exitCode=1})
"""
        base = Path(__file__).parent
        result = run([node, "-e", script, str(base / "tui-mod/hooks/session.js"),
                      str(base / "tui-direct-mod/hooks/engine.js")], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
