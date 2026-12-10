import { expect, test } from 'bun:test';
import { Redactor } from '../../src/control/redaction';
import { applySubagentPrompt, ensureMessages, runNativeJob } from '../../src/runtime/293/job';
import type { NativeBindings, NativeMessage } from '../../src/runtime/293/native';
import { applyCachePolicy, rewriteCacheTtl } from '../../src/shared/cache-policy';
import type { AccountSubagentPrompt, ApiMessage, JsonObject, PreparedInput, RuntimePayload } from '../../src/shared/contracts';
import type { CachePolicy, CacheTtlRewrite } from '../../src/shared/runtime-policy';

const reminders = ['<system-reminder>原生附件一</system-reminder>', '<system-reminder>原生附件二</system-reminder>'];
const metadata: NativeMessage[] = reminders.map((text, i) => ({ type: 'user', uuid: String(i), message: { role: 'user', content: [{ type: 'text', text }] } }));
const business: ApiMessage[] = [{ role: 'user', content: 'q' }, { role: 'assistant', content: [{ type: 'tool_use', id: 'toolu_one', name: 'lookup', input: {} }] }, { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'toolu_one', content: 'ready' }] }];
const output = () => [{ role: 'user', content: [{ type: 'text', text: 'q' }] }, business[1]!, { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'toolu_one', content: 'ready\n\n' + reminders.join('\n\n') }] }];

test('账号提示按所选位置追加，工具回执和原有提醒照原顺序', () => {
  const oldReminder = { type: 'text', text: reminders[0] };
  const user = { role: 'user', content: [{ type: 'text', text: '本轮输入' }, oldReminder] };
  const messages = [user, business[1]!, business[2]!];
  const body = { system: [{ type: 'text', text: '原系统段', cache_control: { type: 'ephemeral' } }], messages };
  const text = 'Use subagents when explicitly requested.';
  const options = { position: 'user_reminder' as const, text };
  const projected = applySubagentPrompt(body, options);
  expect(projected.system).toBe(body.system);
  expect(projected.messages).toEqual([{ ...user, content: [...user.content,
    { type: 'text', text: '<system-reminder>\n' + text + '\n</system-reminder>' }] }, ...messages.slice(1)]);
  expect(applySubagentPrompt(projected, options)).toBe(projected);
  expect(body.messages[0]).toBe(user);
  const system = applySubagentPrompt(body, { position: 'system', text });
  expect(system.system).toEqual([...body.system, { type: 'text', text }]);
  expect(system.messages).toBe(messages);
});

test('原生提醒合入工具结果时仍逐块验证业务前缀及完整附件', () => {
  expect(() => ensureMessages(business, metadata, output())).not.toThrow();
  expect(() => ensureMessages(business, metadata, business)).toThrow('完整');
  const changed = output(); (changed[2]!.content as { content: string }[])[0]!.content = 'changed\n\n' + reminders.join('\n\n');
  expect(() => ensureMessages(business, metadata, changed)).toThrow();
  const injected = output(); (injected[2]!.content as { content: string }[])[0]!.content += '\n\n<system-reminder>未知注入</system-reminder>';
  expect(() => ensureMessages(business, metadata, injected)).toThrow();
});

test('数组工具结果的额外提醒可关联，业务块被删改仍拒绝', () => {
  const extra = output();
  (extra[2]!.content as { content: unknown }[])[0]!.content = [{ type: 'text', text: 'ready' }, { type: 'text', text: reminders.join('\n\n') }];
  expect(() => ensureMessages(business, metadata, extra)).not.toThrow();
  (extra[2]!.content as { content: unknown }[])[0]!.content = [{ type: 'text', text: reminders.join('\n\n') }];
  expect(() => ensureMessages(business, metadata, extra)).toThrow();
});

test('无其他附件时 Environment 的已知提升表示可核验，未知 system 不能混入', () => {
  const environment = '# Environment\n原生环境';
  const native: NativeMessage[] = [{ type: 'user', uuid: 'env', message: { role: 'user', content: [{ type: 'text', text: '<system-reminder>\n' + environment + '\n</system-reminder>' }] } }];
  expect(() => ensureMessages(business, native, [...business, { role: 'system', content: [{ type: 'text', text: environment }] }])).not.toThrow();
  expect(() => ensureMessages(business, native, [...business, { role: 'system', content: [{ type: 'text', text: '未知环境' }] }])).toThrow();
});

test('多轮真实用户输入下 user_reminder 始终稳定锚定首条用户消息，旧前缀字节级不变', () => {
  const text = 'Use subagents when explicitly requested.';
  const options: AccountSubagentPrompt = { position: 'user_reminder', text };
  const expectedReminder = { type: 'text', text: '<system-reminder>\n' + text + '\n</system-reminder>' };
  const user1: ApiMessage = { role: 'user', content: [{ type: 'text', text: '第一轮问题' }] };
  const assistant1: ApiMessage = { role: 'assistant', content: '第一轮回答' };
  const user2: ApiMessage = { role: 'user', content: '第二轮问题' };
  const assistant2: ApiMessage = { role: 'assistant', content: '第二轮回答' };
  const user3: ApiMessage = { role: 'user', content: [{ type: 'text', text: '第三轮问题' }] };

  const turn1 = applySubagentPrompt({ messages: [user1] }, options);
  const turn2 = applySubagentPrompt({ messages: [user1, assistant1, user2] }, options);
  const turn3 = applySubagentPrompt({ messages: [user1, assistant1, user2, assistant2, user3] }, options);

  const expectedUser1 = { role: 'user', content: [{ type: 'text', text: '第一轮问题' }, expectedReminder] };
  expect((turn1.messages as unknown[])[0]).toEqual(expectedUser1);
  expect((turn2.messages as unknown[])[0]).toEqual(expectedUser1);
  expect((turn3.messages as unknown[])[0]).toEqual(expectedUser1);
  // 多轮增长后，第一条用户消息的序列化前缀必须 100% 字节一致，且后续轮次不会被迁移或重复追加提醒。
  expect(JSON.stringify((turn2.messages as unknown[])[0])).toBe(JSON.stringify((turn1.messages as unknown[])[0]));
  expect(JSON.stringify((turn3.messages as unknown[])[0])).toBe(JSON.stringify((turn1.messages as unknown[])[0]));
  expect((turn2.messages as unknown[]).slice(1)).toEqual([assistant1, user2]);
  expect((turn3.messages as unknown[]).slice(1)).toEqual([assistant1, user2, assistant2, user3]);
});

test('前置工具回执和系统通知消息仍跳过，多模态首条真实用户输入可正常锚定', () => {
  const text = 'Use subagents when explicitly requested.';
  const options: AccountSubagentPrompt = { position: 'user_reminder', text };
  const expectedReminder = { type: 'text', text: '<system-reminder>\n' + text + '\n</system-reminder>' };

  const onlyToolAndNotice: JsonObject = {
    messages: [
      { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'toolu_0', content: 'done' }] },
      { role: 'user', content: [{ type: 'text', text: '<system-reminder>系统附件</system-reminder>' }] },
      { role: 'user', content: [{ type: 'text', text: '<task-notification>后台完成</task-notification>' }] },
      { role: 'user', content: [{ type: 'text', text: '[SYSTEM NOTIFICATION - NOT USER INPUT] ping' }] },
      { role: 'user', content: [{ type: 'image', source: { type: 'base64', media_type: 'image/png', data: 'AA==' } }] },
      { role: 'assistant', content: '收到图片' },
      { role: 'user', content: '第二轮追问' },
    ],
  };
  const projected = applySubagentPrompt(onlyToolAndNotice, options);
  const rows = projected.messages as { role: string; content: unknown }[];
  const originalOnlyToolAndNotice = onlyToolAndNotice.messages as typeof rows;
  expect(rows.slice(0, 4)).toEqual(originalOnlyToolAndNotice.slice(0, 4));
  expect(rows[4]?.content).toEqual([
    { type: 'image', source: { type: 'base64', media_type: 'image/png', data: 'AA==' } },
    expectedReminder,
  ]);
  expect(rows.slice(5)).toEqual(originalOnlyToolAndNotice.slice(5));

  const docFirst: JsonObject = {
    messages: [
      { role: 'user', content: [{ type: 'document', source: { type: 'base64', media_type: 'application/pdf', data: 'AA==' } }] },
      { role: 'assistant', content: '收到文档' },
      { role: 'user', content: '继续分析' },
    ],
  };
  const docProjected = applySubagentPrompt(docFirst, options);
  expect((docProjected.messages as { content: unknown }[])[0]?.content).toEqual([
    { type: 'document', source: { type: 'base64', media_type: 'application/pdf', data: 'AA==' } },
    expectedReminder,
  ]);
  expect((docProjected.messages as unknown[]).slice(1)).toEqual((docFirst.messages as unknown[]).slice(1));

  // 全为工具回执或系统通知时保持原对象不变。
  const noRealUser: JsonObject = {
    messages: [
      { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'toolu_only', content: 'ok' }] },
      { role: 'user', content: '<system-reminder>纯提醒</system-reminder>' },
    ],
  };
  expect(applySubagentPrompt(noRealUser, options)).toBe(noRealUser);
});

test('单轮末块带 ephemeral 缓存断点时顺延至提醒块，中间块和未知断点及 system 断点保持不变', () => {
  const text = 'Use subagents when explicitly requested.';
  const options: AccountSubagentPrompt = { position: 'user_reminder', text };
  const reminderText = '<system-reminder>\n' + text + '\n</system-reminder>';

  // 1. 单轮末块带 ephemeral cache_control：断点顺延到提醒块，且原输入对象保持不可变。
  const singleTurn: JsonObject = {
    system: [{ type: 'text', text: '系统段', cache_control: { type: 'ephemeral', ttl: '5m' } }],
    messages: [{ role: 'user', content: [{ type: 'text', text: '单轮输入', cache_control: { type: 'ephemeral', ttl: '5m' } }] }],
  };
  const beforeSingle = structuredClone(singleTurn);
  const projected = applySubagentPrompt(singleTurn, options);
  expect(projected.messages).toEqual([
    {
      role: 'user',
      content: [
        { type: 'text', text: '单轮输入' },
        { type: 'text', text: reminderText, cache_control: { type: 'ephemeral', ttl: '5m' } },
      ],
    },
  ]);
  expect(applySubagentPrompt(projected, options)).toBe(projected);
  expect(singleTurn).toEqual(beforeSingle);

  // 2. 与 preserve + rewriteCacheTtl 协作：顺延后的提醒块断点同样受 TTL 覆盖。
  const preserved = applyCachePolicy(singleTurn, projected, 'preserve');
  const rewritten = rewriteCacheTtl(preserved.body, '1h');
  expect((rewritten.messages as { content: JsonObject[] }[])[0]?.content).toEqual([
    { type: 'text', text: '单轮输入' },
    { type: 'text', text: reminderText, cache_control: { type: 'ephemeral', ttl: '1h' } },
  ]);

  // 3. cache_control 不在末块（位于前序块）或为未知格式时，不挪动原标记。
  const middleMarker: JsonObject = {
    messages: [{
      role: 'user',
      content: [
        { type: 'text', text: '前置段落', cache_control: { type: 'ephemeral' } },
        { type: 'text', text: '末尾提问' },
      ],
    }],
  };
  expect((applySubagentPrompt(middleMarker, options).messages as { content: unknown }[])[0]?.content).toEqual([
    { type: 'text', text: '前置段落', cache_control: { type: 'ephemeral' } },
    { type: 'text', text: '末尾提问' },
    { type: 'text', text: reminderText },
  ]);

  const unknownMarker: JsonObject = {
    messages: [{ role: 'user', content: [{ type: 'text', text: '未知标记', cache_control: { type: 'future' } }] }],
  };
  expect((applySubagentPrompt(unknownMarker, options).messages as { content: unknown }[])[0]?.content).toEqual([
    { type: 'text', text: '未知标记', cache_control: { type: 'future' } },
    { type: 'text', text: reminderText },
  ]);

  // 4. position === 'system' 保持既有 system 块断点不动（避免破坏系统段全局缓存）。
  const systemProjected = applySubagentPrompt(singleTurn, { position: 'system', text });
  expect(systemProjected.system).toEqual([
    { type: 'text', text: '系统段', cache_control: { type: 'ephemeral', ttl: '5m' } },
    { type: 'text', text },
  ]);
  expect(systemProjected.messages).toBe(singleTurn.messages);
});

/** 构造仅覆盖原生传输上下文装配的最小桩绑定，用于在单测中直接验证 runNativeJob 阶段顺序。
 * @param onSend 捕获最终发往 api.Ree 的请求正文回调。
 * @return 可供 runNativeJob 在 claude_code 路径运行的最小原生绑定。
 */
function createNativeJobBindings(onSend: (body: JsonObject) => void): NativeBindings {
  const store = {
    state: {} as JsonObject,
    getState() { return this.state; },
    getSnapshot() { return this.state; },
    setState(update: (value: JsonObject) => JsonObject) { this.state = update(this.state); },
    subscribe: () => () => {},
  };
  const session = { host: null, id: '22222222-2222-4222-8222-222222222222', project: null, engineStore: { adopt: () => {} } };
  const seedBody = {
    model: 'claude-sonnet-4-6',
    system: [
      { type: 'text', text: 'x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli; cch=12345;' },
      { type: 'text', text: 'CLI 默认系统段', cache_control: { type: 'ephemeral', ttl: '5m' } },
    ],
    metadata: {
      user_id: JSON.stringify({
        device_id: 'b'.repeat(64),
        account_uuid: '55555555-5555-4555-8555-555555555555',
        session_id: '22222222-2222-4222-8222-222222222222',
      }),
    },
    messages: [{ role: 'user', content: 'seed' }],
  };
  return {
    sourceVersion: '2.1.293',
    core: {
      Re: (value: JsonObject) => ({ type: 'user', uuid: 'u-' + Math.random().toString(16).slice(2), message: { role: 'user', content: value.content } }),
      Kc: (value: JsonObject) => ({ type: 'assistant', uuid: 'a-' + Math.random().toString(16).slice(2), message: { role: 'assistant', content: value.content } }),
      K_t: async function* (value) {
        const fetchOverride = value.options.fetchOverride as (target: RequestInfo | URL, init: RequestInit) => Promise<unknown>;
        await fetchOverride('https://api.anthropic.com/v1/messages', {
          method: 'POST',
          headers: { 'anthropic-version': '2023-06-01', 'content-type': 'application/json' },
          body: JSON.stringify(seedBody),
        });
      },
      VA: async () => [],
      Kz: () => [],
      _R: async () => ({ activeAgents: [], allAgents: [] }),
      _p: async () => [],
      LT: async () => ({}),
      Uz: async () => ({}),
      Fyn: () => undefined,
      pie: async function* () {},
      Ck: () => [],
      Cer: undefined,
    },
    api: {
      yN: async () => { throw new Error('测试桩不应直接创建客户端'); },
      Ree: async (_target, init) => {
        onSend(JSON.parse(String(init?.body)) as JsonObject);
        return new Response('{"id":"msg_ok"}', { status: 200, headers: { 'content-type': 'application/json' } });
      },
    },
    state: { F: () => session, nEr: () => session, yLs: () => {}, t_: () => {}, vwo: () => {}, REr: () => {}, bf: () => {} },
    context: {
      Nst: async () => {}, kps: () => ({ type: 'disabled' }), n4: () => false, Ae: async () => {},
      Iyr: () => 'approved', Lle: value => value, VH: () => ({ approved: [], rejected: [] }),
      SLe: () => {}, a4: () => false, MDs: async () => {}, bLe: async () => {},
      Jk: async () => {}, gyr: () => null, Yus: value => value, Nco: () => true,
      w9t: async () => undefined, gDn: model => model, tt: () => 'claude-sonnet-4-6',
    },
    analytics: { G_o: () => {} },
    network: { Jb: () => {} },
    permissions: { su: () => ({}) },
    cliTools: { Bq: { getAllBaseTools: () => [] }, OD: () => [] },
    cliToolPool: { $0t: () => [], F0t: () => [] },
    cliPermissions: {
      XUr: () => ({ mode: 'default' }),
      JUr: async () => ({ toolPermissionContext: { mode: 'default' } }),
      B1e: async () => ({ updateContext: permission => permission }),
      dmn: permission => permission,
    },
    cliState: { yF: () => ({}) },
    cliStore: { rs: () => store },
    cliLenses: { f9e: () => ({}) },
    cliTasks: { rg: () => ({}) },
    cliToolState: { jM: class {} },
    cliFiles: { dC: 1, Uk: () => ({}) },
    cliQuery: {
      OM: async function* (args) {
        const deps = args.deps as { callModel: (value: unknown) => AsyncGenerator<unknown> };
        for await (const event of deps.callModel({
          messages: [], systemPrompt: [], thinkingConfig: {}, tools: [], signal: new AbortController().signal, options: {},
        })) {
          yield event;
        }
      },
    },
    cliReplacements: { p7o: () => ({}) },
    cliSkills: { Hoe: () => {}, $8e: () => {} },
    cliSource: { u1e: () => 'sdk' },
  };
}

/** 构造 claude_code 原生入站的 PreparedInput 夹具。
 * @param messages 本轮对话消息历史。
 * @return 已校验的原生输入信封。
 */
function createNativePrepared(messages: ApiMessage[]): PreparedInput {
  return {
    input: {
      schema_version: 1,
      request_id: 'req-subagent-order',
      inputFormat: 'claude_code',
      nativeIngressPolicy: 'strict',
      headers: [],
      context: { requestClass: 'main', agentKind: 'main' },
      body: {
        model: 'claude-sonnet-4-6',
        system: [
          { type: 'text', text: 'x-anthropic-billing-header: cc_version=2.1.293.abc; cc_entrypoint=cli; cch=12345;' },
          { type: 'text', text: '原生业务系统段', cache_control: { type: 'ephemeral', ttl: '5m' } },
        ],
        metadata: {
          user_id: JSON.stringify({
            device_id: 'a'.repeat(64),
            account_uuid: '44444444-4444-4444-8444-444444444444',
            session_id: '22222222-2222-4222-8222-222222222222',
          }),
        },
        messages,
        stream: false,
      },
    },
    context: {
      inputFormat: 'claude_code',
      requestClass: 'main',
      sessionId: '22222222-2222-4222-8222-222222222222',
      promptId: '11111111-1111-4111-8111-111111111111',
      agentKind: 'main',
      querySource: 'sdk',
      source: 'client',
    },
    headers: [],
    decisions: [],
  };
}

test('runNativeJob 先注入账号提醒再执行缓存选点与 TTL 覆盖，避免提醒落到断点之后', async () => {
  const hint = 'Use subagents when explicitly requested.';
  const reminderText = '<system-reminder>\n' + hint + '\n</system-reminder>';
  const prompt: AccountSubagentPrompt = { position: 'user_reminder', text: hint };

  const execute = async (messages: ApiMessage[], cachePolicy: CachePolicy, ttlRewrite: CacheTtlRewrite) => {
    let sent: JsonObject | undefined;
    const events: RuntimePayload[] = [];
    await runNativeJob(
      createNativePrepared(messages),
      createNativeJobBindings(body => { sent = body; }),
      new AbortController().signal,
      new Redactor(),
      async payload => { events.push(payload); },
      cachePolicy,
      ttlRewrite,
      () => {},
      false,
      prompt,
    );
    const preparedEvent = events.find(event => event.type === 'cc_prepared');
    if (preparedEvent?.type !== 'cc_prepared') throw new Error('缺少 cc_prepared 事件');
    return { sent: sent!, cachePolicy: preparedEvent.cache_policy };
  };

  // 1. sub2api 单轮：applySubagentPrompt 必须在 applyCachePolicy 之前，断点选在 block: 1（提醒块）且 TTL 覆写为 1h。
  const singleSub2api = await execute([{ role: 'user', content: '第一轮提问' }], 'sub2api', '1h');
  expect(singleSub2api.cachePolicy?.action).toBe('applied');
  expect(singleSub2api.cachePolicy?.selected).toEqual([{ message: 0, block: 1 }]);
  expect(singleSub2api.cachePolicy?.ttl).toBe('1h');
  expect((singleSub2api.sent.messages as { content: JsonObject[] }[])[0]?.content).toEqual([
    { type: 'text', text: '第一轮提问' },
    { type: 'text', text: reminderText, cache_control: { type: 'ephemeral', ttl: '1h' } },
  ]);

  // 2. preserve 单轮：客户端已在首条用户消息末块打 5m 断点，顺延至提醒块并被 rewriteCacheTtl 统一改为 1h。
  const singlePreserve = await execute(
    [{ role: 'user', content: [{ type: 'text', text: '第一轮提问', cache_control: { type: 'ephemeral', ttl: '5m' } }] }],
    'preserve',
    '1h',
  );
  expect(singlePreserve.cachePolicy?.action).toBe('preserved');
  expect((singlePreserve.sent.messages as { content: JsonObject[] }[])[0]?.content).toEqual([
    { type: 'text', text: '第一轮提问' },
    { type: 'text', text: reminderText, cache_control: { type: 'ephemeral', ttl: '1h' } },
  ]);

  // 3. sub2api 多轮：user1 -> assistant1 -> user2 -> assistant2 -> user3，提醒始终钉在 user1，断点落在 u2 和 u3，u1 前缀字节级稳定。
  const multiMessages: ApiMessage[] = [
    { role: 'user', content: '第一轮提问' },
    { role: 'assistant', content: '第一轮回答' },
    { role: 'user', content: '第二轮提问' },
    { role: 'assistant', content: '第二轮回答' },
    { role: 'user', content: '第三轮提问' },
  ];
  const multiSub2api = await execute(multiMessages, 'sub2api', '1h');
  const rows = multiSub2api.sent.messages as { role: string; content: unknown }[];
  expect(rows[0]?.content).toEqual([
    { type: 'text', text: '第一轮提问' },
    { type: 'text', text: reminderText },
  ]);
  expect(multiSub2api.cachePolicy?.selected).toEqual([{ message: 2, block: 0 }, { message: 4, block: 0 }]);
  expect(rows[2]?.content).toEqual([{ type: 'text', text: '第二轮提问', cache_control: { type: 'ephemeral', ttl: '1h' } }]);
  expect(rows[4]?.content).toEqual([{ type: 'text', text: '第三轮提问', cache_control: { type: 'ephemeral', ttl: '1h' } }]);

  // 4. preserve 多轮：新一轮 user3 末块带客户端断点时，提醒依然钉在 user1，不挪到 user3 断点之后。
  const multiPreserve = await execute(
    [
      { role: 'user', content: [{ type: 'text', text: '第一轮提问' }] },
      { role: 'assistant', content: '第一轮回答' },
      { role: 'user', content: [{ type: 'text', text: '第二轮提问', cache_control: { type: 'ephemeral', ttl: '5m' } }] },
      { role: 'assistant', content: '第二轮回答' },
      { role: 'user', content: [{ type: 'text', text: '第三轮提问', cache_control: { type: 'ephemeral', ttl: '5m' } }] },
    ],
    'preserve',
    'off',
  );
  const preserveRows = multiPreserve.sent.messages as { role: string; content: unknown }[];
  expect(preserveRows[0]?.content).toEqual([
    { type: 'text', text: '第一轮提问' },
    { type: 'text', text: reminderText },
  ]);
  expect(preserveRows[4]?.content).toEqual([
    { type: 'text', text: '第三轮提问', cache_control: { type: 'ephemeral', ttl: '5m' } },
  ]);
});
