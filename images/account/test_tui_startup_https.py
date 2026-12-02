"""用本地真实 TLS 核对官方启动连接的授权、复用和原响应交付。"""

import json
from pathlib import Path
from shutil import which
from subprocess import run
from tempfile import TemporaryDirectory
from unittest import TestCase


class StartupHTTPSTests(TestCase):
    """用 Node 原生 HTTP 接口核对本机授权与实际 TLS 连接。"""

    def test_native_tls_reuses_connection_and_checks_each_request(self):
        """顺序读取复用 TLS，每次重验凭据，模型借用、拒绝和取消保持提交边界。@return 无。"""
        script = r"""
const fs = require('node:fs')
const http = require('node:http')
const https = require('node:https')
const net = require('node:net')
const assert = require('node:assert/strict')
const [modulePath, certPath, keyPath, bindingPath] = process.argv.slice(2)
const ca = fs.readFileSync(certPath)
const startupTracePath = bindingPath + '.trace'
const controlPath = bindingPath + '.scope'
fs.writeFileSync(controlPath,JSON.stringify({id:'fixture-scope',reservation_id:'fixture-reservation'}))
const sockets = new Set()
let currentToken = 'fixture-at-one', allow = true, connects = 0, handshakes = 0, lookups = 0
let tunnelBearer = 'fixture-connect', actorSecret = 'fixture-private', secondProxy
let hold = false, heldResponse, heldReached, holdConnect = false, tunnelReached, tunnelClosed
const permits = [], received = []
const track = socket => {sockets.add(socket);socket.once('close', () => sockets.delete(socket))}
const upstream = https.createServer({cert:ca,key:fs.readFileSync(keyPath)}, (req,res) => {
  received.push({path:req.url,authorization:req.headers.authorization,headers:req.headers})
  assert.equal(req.headers.authorization,'Bearer '+currentToken)
  assert.equal(req.headers['proxy-authorization'],undefined)
  assert.equal(req.headers['x-flower-policy-bearer'],undefined)
  if (req.headers['if-none-match'] === 'fixture-etag') {
    res.writeHead(304, {ETag:'fixture-etag'});res.end();return
  }
  res.writeHead(req.url.includes('/settings') ? 404 : 200, {'Content-Type':'application/json',ETag:'fixture-etag'})
  res.end(JSON.stringify({source:'原生HTTPS😀'}))
})
upstream.on('connection',track)
upstream.on('secureConnection',()=>handshakes++)
const proxy = http.createServer((req,res) => {
  permits.push(req.url)
  assert.equal(req.headers['x-flower-policy-bearer'],actorSecret)
  assert.equal(req.headers['x-flower-startup-permit'],'1')
  assert.equal(req.headers.authorization,'Bearer '+currentToken)
  if(hold){heldResponse=res;heldReached();return}
  res.writeHead(allow ? 200 : 403, {'Content-Type':'application/json'})
  res.end(JSON.stringify({tunnel_bearer:tunnelBearer}))
})
proxy.on('connection',track)
proxy.on('connect',(req,client,head)=>{
  assert.equal(req.url,'api.anthropic.com:443')
  assert.equal(req.headers['proxy-authorization'],'Bearer '+tunnelBearer)
  connects++
  if(holdConnect){
    client.once('close',()=>tunnelClosed())
    client.once('end',()=>client.destroy())
    client.resume()
    tunnelReached()
    return
  }
  const remote=net.connect(upstream.address().port,'127.0.0.1',()=>{
    client.write('HTTP/1.1 200 Connection established\r\n\r\n')
    if(head.length)remote.write(head)
    client.pipe(remote);remote.pipe(client)
  })
  track(remote)
  remote.on('error',()=>client.destroy())
  client.on('error',()=>remote.destroy())
  client.once('close',()=>remote.destroy())
})
const listen = server => new Promise(resolve=>server.listen(0,'127.0.0.1',resolve))
let obtainedAgent
const get = (path,extra={},created) => new Promise((resolve,reject)=>{
  const req=https.request('https://api.anthropic.com'+path,{
    ca,method:'GET',lookup(...args){lookups++;args.at(-1)(new Error('实验禁止直接解析上游'))},
    headers:{Authorization:'Bearer '+currentToken,...extra},
  },res=>{
    obtainedAgent=req.agent
    const parts=[]
    res.on('data',part=>parts.push(part));res.on('error',reject)
    res.on('end',()=>resolve({status:res.statusCode,headers:res.headers,body:Buffer.concat(parts).toString()}))
  })
  req.on('error',reject);if(created)created(req);req.end()
})
module.exports=(async()=>{
  try {
    await listen(upstream);await listen(proxy)
    fs.writeFileSync(bindingPath,JSON.stringify({endpoint:'http://127.0.0.1:'+proxy.address().port,bearer:'fixture-private',startupTracePath,controlPath}))
    require(modulePath).installStartupHTTPS(bindingPath)
    const first=await get('/api/claude_code/policy_limits')
    assert.equal(first.status,200);assert.equal(JSON.parse(first.body).source,'原生HTTPS😀')
    await new Promise(setImmediate)
    assert.equal((await get('/api/oauth/profile?source=fixture')).status,200)
    await new Promise(setImmediate)
    assert.equal((await get('/api/claude_code/settings')).status,404)
    await new Promise(setImmediate)
    const cached=await get('/api/claude_code/policy_limits',{'If-None-Match':'fixture-etag'})
    assert.equal(cached.status,304);assert.equal(cached.body,'')
    await new Promise(setImmediate)
    currentToken='fixture-at-two'
    assert.equal((await get('/api/oauth/profile')).status,200)
    const before=received.length
    allow=false
    await assert.rejects(get('/api/oauth/profile'),/未取得账号许可/)
    assert.equal(received.length,before)
    await assert.rejects(new Promise((resolve,reject)=>{
      const req=https.request({protocol:'https:',hostname:'api.anthropic.com',path:'/v1/messages',
        method:'POST',agent:obtainedAgent},resolve)
      req.on('error',reject);req.end('{}')
    }),/不属于官方启动读取/)
    assert.equal(received.length,before)
    allow=true;hold=true
    const waiting=new Promise(resolve=>heldReached=resolve)
    let cancelledRequest
    const pending=get('/api/oauth/profile',{},req=>cancelledRequest=req)
    await waiting
    cancelledRequest.destroy(new Error('合成取消'))
    await assert.rejects(pending,/合成取消/)
    heldResponse.destroy();hold=false
    assert.equal(received.length,before)
    assert.equal((await get('/api/oauth/profile')).status,200)
    assert.equal(lookups,0)
    assert.equal(connects,1);assert.equal(handshakes,1)
    assert.equal(permits.length,8)
    tunnelBearer='fixture-connect-proxy-revision-two'
    assert.equal((await get('/api/oauth/profile')).status,200)
    assert.equal(connects,2);assert.equal(handshakes,2)
    assert.equal(permits.length,9)
    secondProxy=http.createServer(proxy.listeners('request')[0])
    secondProxy.on('connection',track)
    secondProxy.on('connect',proxy.listeners('connect')[0])
    await listen(secondProxy)
    actorSecret='fixture-node-two-actor'
    tunnelBearer='fixture-node-two-connect'
    fs.writeFileSync(bindingPath,JSON.stringify({endpoint:'http://127.0.0.1:'+secondProxy.address().port,bearer:actorSecret,startupTracePath,controlPath}))
    assert.equal((await get('/api/oauth/profile')).status,200)
    assert.equal(connects,3);assert.equal(handshakes,3)
    assert.equal(permits.length,10)
    holdConnect=true;tunnelBearer='fixture-slow-connect'
    const connecting=new Promise(resolve=>tunnelReached=resolve)
    const closed=new Promise(resolve=>tunnelClosed=resolve)
    let connectingRequest
    const cancelled=get('/api/oauth/profile',{},req=>connectingRequest=req)
    await connecting
    connectingRequest.destroy(new Error('合成握手取消'))
    await Promise.race([
      Promise.all([assert.rejects(cancelled,/合成握手取消/),closed]),
      new Promise((_,reject)=>{const timer=setTimeout(()=>reject(new Error('握手取消未释放本机连接')),1000);timer.unref()}),
    ])
    assert.equal(connects,4);assert.equal(handshakes,3)
    assert.equal(permits.length,11);assert.equal(received.length,8)
    const trace=JSON.parse(fs.readFileSync(startupTracePath,'utf8'))
    assert.equal(trace['/policy-limits'].status,304)
    assert.equal(trace['/managed-settings'].status,404)
    assert.equal(trace['/oauth-profile'].id,'fixture-scope')
    assert.equal(trace['/oauth-profile'].failed,true)
    for(const secret of [currentToken,actorSecret,tunnelBearer,'fixture-private','原生HTTPS']) {
      assert.equal(JSON.stringify(trace).includes(secret),false)
    }
    process.stdout.write(JSON.stringify({connects,handshakes,permits:permits.length,requests:received.length,
      query:received[1].path,lookups}))
  } finally {
    for(const socket of sockets)socket.destroy()
    proxy.close();if(secondProxy)secondProxy.close();upstream.close()
  }
})().catch(error=>{process.stderr.write(error.stack);process.exitCode=1})
"""
        with TemporaryDirectory() as folder:
            root = Path(folder)
            cert, key = root / "cert.pem", root / "key.pem"
            created = run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                           "-subj", "/CN=api.anthropic.com", "-addext", "subjectAltName=DNS:api.anthropic.com",
                           "-out", str(cert), "-keyout", str(key)], capture_output=True, text=True, timeout=10)
            self.assertEqual(created.returncode, 0, created.stderr)
            fixture = root / "verify.cjs"
            fixture.write_text(script)
            module = Path(__file__).with_name("tui-mod") / "hooks/startup-https.cjs"
            runtimes = [path for name in ("node",) if (path := which(name))]
            self.assertTrue(runtimes, "本测试需要可用的 JavaScript 运行时")
            for runtime in runtimes:
                with self.subTest(runtime=runtime):
                    result = run([runtime, str(fixture), str(module.resolve()), str(cert), str(key),
                                  str(root / "binding.json")], capture_output=True, text=True, timeout=15)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    evidence = json.loads(result.stdout)
                    self.assertEqual((evidence["connects"], evidence["requests"], evidence["permits"]), (4, 8, 11))
                    self.assertEqual(evidence["query"], "/api/oauth/profile?source=fixture")
