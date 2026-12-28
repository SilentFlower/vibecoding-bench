/**
 * 凭据归属健康裁决、状态文案与受控「解锁并重试刷新」资格判定。
 * 与网关 `recover_oauth_refresh` 及编排器 `recover_gateway_refresh` 资格矩阵严格 1:1 对齐。
 */

export interface CredentialOwnershipView {
  protocol: number;
  owner: string;
  phase: string;
}

export interface CredentialHealthAccountLike {
  platform?: string;
  auth_type?: string;
  status: string;
  auth_error?: string;
  v3_scheduling_error?: string;
  credential_ownership?: CredentialOwnershipView | null;
  credential_state?: { phase: string } | null;
  oauth_refresh_pending?: boolean;
  work_control?: {
    work_enabled?: boolean;
    coordinated?: boolean;
  } | null;
  usage_data?: {
    platform_quota?: {
      eligibility_error?: string | null;
    } | null;
  } | null;
}

/** 二次确认弹窗标题：人工解锁并重试一次性 OAuth Refresh Token 刷新。 */
export const OAUTH_REFRESH_RECOVER_CONFIRM_TITLE = '确认解锁并重试 OAuth 刷新';

/** 二次确认弹窗风险说明，明确提示一次性 RT 重放边界与各种收口结果。 */
export const OAUTH_REFRESH_RECOVER_CONFIRM_MESSAGE =
  '此操作仅适用于确认上次刷新因代理或网络异常未生效、旧 Refresh Token 大概率仍有效的情况。点击确认后将立即使用当前 Refresh Token 向 Anthropic 重试刷新一次：若旧凭据有效则自动恢复就绪；若旧凭据已被消费（invalid_grant），账号会按认证失效停用，届时请在任务账号页重新授权；若再次出现发送前建连失败或发送后断流/超时，账号将继续保持待确认锁定。';

/**
 * 判断账号是否具备在当前页面发起受控「解锁并重试刷新」的资格。
 *
 * @param account 账号视图摘要。
 * @return 符合后端恢复资格矩阵时返回 true；活跃交接/重授权/本地持有/坏记录/v3 未绑定账号均返回 false。
 */
export function canRecoverOAuthRefresh(account: CredentialHealthAccountLike): boolean {
  if (
    account.platform === 'antigravity'
    || account.auth_type !== 'oauth'
    || account.status !== 'active'
    || account.work_control?.work_enabled === false
  ) {
    return false;
  }
  const ownership = account.credential_ownership;
  const coordinated = account.work_control?.coordinated === true;
  if (ownership) {
    // 坏记录（protocol !== 1 或 owner === 'unknown'）、本地管理与活跃 handoff/reauth 绝不展示解锁按钮。
    if (ownership.protocol !== 1 || ownership.owner !== 'gateway') {
      return false;
    }
    return ownership.phase === 'reconcile'
      || (ownership.phase === 'ready' && account.oauth_refresh_pending === true);
  }
  // v3 协同部署下无归属未绑定账号无法走唯一环境通道；仅独立网关部署支持无归属待确认恢复。
  return !coordinated && account.oauth_refresh_pending === true;
}

/**
 * 生成 Claude Code 账号卡片与详情页的凭据归属/刷新待确认提示文案。
 *
 * @param account 账号视图摘要。
 * @return 中文脱敏提示；无受管归属且无待确认刷新时返回空字符串。
 */
export function credentialOwnershipNote(account: CredentialHealthAccountLike): string {
  if (account.platform === 'antigravity') return '';
  const ownership = account.credential_ownership;
  const recoverable = canRecoverOAuthRefresh(account);
  if (!ownership) {
    if (!account.oauth_refresh_pending) return '';
    if (account.work_control?.coordinated === true) {
      return '凭据刷新待确认 · 请先恢复运行环境绑定或重新授权';
    }
    return recoverable
      ? '凭据刷新待确认 · 可尝试解锁重试刷新或重新授权'
      : '凭据刷新待确认 · 请先启用账号并恢复资格后再解锁刷新，或重新授权';
  }
  if (ownership.protocol !== 1 || ownership.owner === 'unknown') {
    return '凭据归属待核对 · 请在账号环境页核对';
  }
  if (ownership.phase === 'ready') {
    if (ownership.owner === 'local') return '本地管理凭据 · 网关已暂停';
    if (ownership.owner === 'gateway') {
      if (!account.oauth_refresh_pending) return '网关管理凭据';
      return recoverable
        ? '凭据刷新待确认 · 可尝试解锁重试刷新，或在任务账号页重新授权'
        : '凭据刷新待确认 · 请先启用账号并恢复资格后再解锁刷新，或在任务账号页重新授权';
    }
    return '凭据归属待核对 · 请在账号环境页核对';
  }
  if (ownership.phase === 'reauth') return '重新授权中 · 上游活动暂停';
  if (ownership.phase === 'handoff') return '凭据交接待确认 · 请在账号环境页对账';
  if (ownership.phase === 'reconcile' && ownership.owner === 'gateway') {
    return recoverable
      ? '凭据刷新待确认 · 可尝试解锁重试刷新，或在任务账号页重新授权'
      : '凭据刷新待确认 · 请先启用账号并恢复资格后再解锁刷新，或在任务账号页重新授权';
  }
  return '凭据归属待核对 · 请在账号环境页核对';
}

/**
 * 在账号 `status === 'active'` 且未限流时，为非就绪凭据态提供准确的状态徽标文案，替代误导性的「活跃」。
 *
 * @param account 账号视图摘要。
 * @return 非就绪凭据态的短标签；凭据就绪时返回 null。
 */
export function credentialStatusLabel(account: CredentialHealthAccountLike): string | null {
  if (account.platform === 'antigravity') {
    if (account.credential_state && account.credential_state.phase !== 'ready') {
      return account.credential_state.phase === 'reauth' ? '重新授权中' : '凭据待核对';
    }
    return null;
  }
  const ownership = account.credential_ownership;
  if (ownership) {
    if (ownership.protocol !== 1 || ownership.owner === 'unknown') return '凭据待核对';
    if (ownership.phase === 'ready' && ownership.owner === 'local') return '本地管理';
    if (ownership.phase === 'reauth') return '重新授权中';
    if (ownership.phase === 'handoff') return '交接待确认';
    if (ownership.phase === 'reconcile' && ownership.owner === 'gateway') return '刷新待确认';
    if (ownership.phase !== 'ready') return '凭据待核对';
  }
  if (account.oauth_refresh_pending) return '刷新待确认';
  return null;
}

/**
 * 综合计算账号健康条与详情徽标语义色调：
 * 停用或本地管理为中性；异常与认证错误为危险；非就绪凭据、刷新待确认、限流与调度观测错误为警示；其余为成功。
 *
 * @param account 账号视图摘要。
 * @param context 运行态辅助信号（是否限流、AGY 额度耗尽文案）。
 * @return NoticeStrip 色调。
 */
export function accountCredentialHealthTone(
  account: CredentialHealthAccountLike,
  context: { rateLimited: boolean; agyQuotaNote: string },
): 'success' | 'warning' | 'danger' | 'neutral' {
  if (account.status === 'disabled') return 'neutral';
  if (account.status === 'error' || account.auth_error) return 'danger';
  if (account.platform === 'antigravity') {
    if (account.credential_state && account.credential_state.phase !== 'ready') return 'warning';
  } else {
    const ownership = account.credential_ownership;
    if (ownership && ownership.phase !== 'ready') return 'warning';
    if (ownership && ownership.phase === 'ready' && ownership.owner === 'local') return 'neutral';
    if (account.oauth_refresh_pending) return 'warning';
  }
  if (
    context.rateLimited
    || account.v3_scheduling_error
    || context.agyQuotaNote
    || account.usage_data?.platform_quota?.eligibility_error
  ) {
    return 'warning';
  }
  return 'success';
}

/**
 * 当整体开关处于 `enabled` 但账号因状态或凭据非就绪被阻断时，生成准确的阻塞提示。
 *
 * @param account 账号视图摘要。
 * @return 阻塞提示文案，无阻塞时返回空字符串。
 */
export function accountOverallWorkBlockedNote(account: CredentialHealthAccountLike): string {
  if (
    account.status !== 'active'
    || (account.credential_state && account.credential_state.phase !== 'ready')
  ) {
    return '请先恢复账号资格或重新授权';
  }
  if (canRecoverOAuthRefresh(account)) {
    return '凭据刷新待确认 · 请解锁重试刷新或重新授权';
  }
  if (
    (account.credential_ownership && account.credential_ownership.phase !== 'ready')
    || account.oauth_refresh_pending
  ) {
    return '请先恢复账号资格或重新授权';
  }
  return '';
}
