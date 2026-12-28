import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  accountCredentialHealthTone,
  accountOverallWorkBlockedNote,
  canRecoverOAuthRefresh,
  credentialOwnershipNote,
  credentialStatusLabel,
} from '../src/lib/credentialHealth.ts';

const baseAccount = (overrides = {}) => ({
  platform: 'claude_code',
  auth_type: 'oauth',
  status: 'active',
  auth_error: '',
  v3_scheduling_error: '',
  credential_ownership: { protocol: 1, owner: 'gateway', phase: 'ready' },
  credential_state: null,
  oauth_refresh_pending: false,
  work_control: { work_enabled: true, coordinated: true },
  usage_data: null,
  ...overrides,
});

const healthyContext = { rateLimited: false, agyQuotaNote: '' };

test('健康条色调与详情徽标准确区分非就绪凭据态、本地持有与 AGY 维护态', () => {
  assert.equal(accountCredentialHealthTone(baseAccount(), healthyContext), 'success');
  assert.equal(credentialStatusLabel(baseAccount()), null);

  for (const [phase, expectedLabel] of [
    ['reconcile', '刷新待确认'],
    ['handoff', '交接待确认'],
    ['reauth', '重新授权中'],
  ]) {
    const account = baseAccount({
      credential_ownership: { protocol: 1, owner: 'gateway', phase },
    });
    assert.equal(accountCredentialHealthTone(account, healthyContext), 'warning', phase);
    assert.equal(credentialStatusLabel(account), expectedLabel, phase);
  }

  // 本地管理凭据：中性色调 + 本地管理徽标
  const localOwned = baseAccount({
    credential_ownership: { protocol: 1, owner: 'local', phase: 'ready' },
  });
  assert.equal(accountCredentialHealthTone(localOwned, healthyContext), 'neutral');
  assert.equal(credentialStatusLabel(localOwned), '本地管理');
  assert.equal(credentialOwnershipNote(localOwned), '本地管理凭据 · 网关已暂停');

  // 损坏记录：警示色调 + 凭据待核对
  const broken = baseAccount({
    credential_ownership: { protocol: 0, owner: 'unknown', phase: 'reconcile' },
  });
  assert.equal(accountCredentialHealthTone(broken, healthyContext), 'warning');
  assert.equal(credentialStatusLabel(broken), '凭据待核对');
  assert.equal(credentialOwnershipNote(broken), '凭据归属待核对 · 请在账号环境页核对');

  // 独立刷新待确认（无归属记录）
  const standalonePending = baseAccount({
    credential_ownership: null,
    oauth_refresh_pending: true,
    work_control: { work_enabled: true, coordinated: false },
  });
  assert.equal(accountCredentialHealthTone(standalonePending, healthyContext), 'warning');
  assert.equal(credentialStatusLabel(standalonePending), '刷新待确认');

  // AGY 非 ready 不再显示绿色成功
  const agyReconcile = baseAccount({
    platform: 'antigravity',
    credential_ownership: null,
    credential_state: { phase: 'reconcile' },
  });
  assert.equal(accountCredentialHealthTone(agyReconcile, healthyContext), 'warning');
  assert.equal(credentialStatusLabel(agyReconcile), '凭据待核对');
});

test('canRecoverOAuthRefresh 与后端协同/独立资格矩阵严格 1:1 对齐', () => {
  // 允许：协同受管 gateway/reconcile
  const managedReconcile = baseAccount({
    credential_ownership: { protocol: 1, owner: 'gateway', phase: 'reconcile' },
  });
  assert.equal(canRecoverOAuthRefresh(managedReconcile), true);
  assert.equal(
    accountOverallWorkBlockedNote(managedReconcile),
    '凭据刷新待确认 · 请解锁重试刷新或重新授权',
  );
  assert.equal(
    credentialOwnershipNote(managedReconcile),
    '凭据刷新待确认 · 可尝试解锁重试刷新，或在任务账号页重新授权',
  );

  // 允许：存量崩溃残留受管 gateway/ready + oauth_refresh_pending
  assert.equal(
    canRecoverOAuthRefresh(baseAccount({ oauth_refresh_pending: true })),
    true,
  );

  // 允许：独立部署无归属 oauth_refresh_pending
  assert.equal(
    canRecoverOAuthRefresh(baseAccount({
      credential_ownership: null,
      oauth_refresh_pending: true,
      work_control: { work_enabled: true, coordinated: false },
    })),
    true,
  );

  // 拒绝：v3 协同部署无归属未绑定账号（后端 v3_transport 必然 409）
  const v3UnboundPending = baseAccount({
    credential_ownership: null,
    oauth_refresh_pending: true,
    work_control: { work_enabled: true, coordinated: true },
  });
  assert.equal(canRecoverOAuthRefresh(v3UnboundPending), false);
  assert.equal(
    credentialOwnershipNote(v3UnboundPending),
    '凭据刷新待确认 · 请先恢复运行环境绑定或重新授权',
  );

  // 拒绝：停用或整体暂停账号不仅隐藏按钮，提示文案也必须引导先启用/恢复资格
  const disabledReconcile = baseAccount({
    status: 'disabled',
    credential_ownership: { protocol: 1, owner: 'gateway', phase: 'reconcile' },
  });
  assert.equal(canRecoverOAuthRefresh(disabledReconcile), false);
  assert.equal(
    credentialOwnershipNote(disabledReconcile),
    '凭据刷新待确认 · 请先启用账号并恢复资格后再解锁刷新，或在任务账号页重新授权',
  );
  const workStoppedReconcile = baseAccount({
    credential_ownership: { protocol: 1, owner: 'gateway', phase: 'reconcile' },
    work_control: { work_enabled: false, coordinated: true },
  });
  assert.equal(canRecoverOAuthRefresh(workStoppedReconcile), false);
  assert.equal(
    credentialOwnershipNote(workStoppedReconcile),
    '凭据刷新待确认 · 请先启用账号并恢复资格后再解锁刷新，或在任务账号页重新授权',
  );

  // 拒绝：活跃 handoff、reauth、local、坏记录、停用、非 active、非 oauth、AGY
  for (const [label, overrides] of [
    ['handoff', { credential_ownership: { protocol: 1, owner: 'gateway', phase: 'handoff' } }],
    ['reauth', { credential_ownership: { protocol: 1, owner: 'gateway', phase: 'reauth' } }],
    ['local', { credential_ownership: { protocol: 1, owner: 'local', phase: 'ready' } }],
    ['local-reconcile', { credential_ownership: { protocol: 1, owner: 'local', phase: 'reconcile' } }],
    ['broken', { credential_ownership: { protocol: 0, owner: 'unknown', phase: 'reconcile' } }],
    ['work-disabled', {
      credential_ownership: { protocol: 1, owner: 'gateway', phase: 'reconcile' },
      work_control: { work_enabled: false, coordinated: true },
    }],
    ['status-disabled', {
      status: 'disabled',
      credential_ownership: { protocol: 1, owner: 'gateway', phase: 'reconcile' },
    }],
    ['setup-token', {
      auth_type: 'setup_token',
      credential_ownership: { protocol: 1, owner: 'gateway', phase: 'reconcile' },
    }],
    ['antigravity', {
      platform: 'antigravity',
      credential_ownership: null,
      credential_state: { phase: 'reconcile' },
      oauth_refresh_pending: true,
    }],
  ]) {
    assert.equal(canRecoverOAuthRefresh(baseAccount(overrides)), false, label);
  }
});
