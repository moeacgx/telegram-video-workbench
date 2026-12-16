import qrcode from 'qrcode-generator';

const TWO_FACTOR = 'password_required';
const POLL_INTERVAL = 1500;
const STATUS_TIMEOUT = 10_000;
const EXPIRY_GRACE = 12_000;

type Step = 'start' | 'status' | 'cancel' | 'password';
type Result = {status: string; challenge?: string; qrUrl?: string; expiresAt?: string; telegramId?: string};
type Phase = 'idle' | 'starting' | 'waiting_scan' | typeof TWO_FACTOR | 'checking' | 'cancelling'
  | 'cancel_retry' | 'expired' | 'cancelled' | 'failed' | 'signed_in';
type Snapshot = {
  phase: Phase;
  image?: string;
  expiresAt?: number;
  retryAt?: number;
  verifying?: boolean;
  error?: string;
  telegramId?: string;
};
type Attempt = {
  challenge?: string;
  deadline: number;
  request?: AbortController;
  timer?: ReturnType<typeof setTimeout>;
  start?: Promise<void>;
  cancel?: Promise<boolean>;
  pollAfter?: number;
};

class QrRequestError extends Error {
  readonly status: number;
  readonly retryAt?: number;

  constructor(status: number, retryAt?: number) {
    super();
    this.status = status;
    this.retryAt = retryAt;
  }
}

async function request(step: Step, body: object, timeout: number, signal?: AbortSignal): Promise<Result> {
  const deadline = AbortSignal.timeout(timeout);
  const response = await fetch(`/api/telegram/login/qr/${step}`, {
    method: 'POST', cache: 'no-store', redirect: 'error',
    credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
    signal: signal ? AbortSignal.any([signal, deadline]) : deadline,
  });
  if (!response.ok) {
    const header = response.headers.get('Retry-After');
    const seconds = header && /^\d+$/.test(header) ? Number(header) : 0;
    const retryAt = Date.now() + seconds * 1000;
    throw new QrRequestError(response.status, seconds > 0 && Number.isSafeInteger(retryAt) ? retryAt : undefined);
  }
  return response.json();
}

function message(error: unknown) {
  switch (error instanceof QrRequestError ? error.status : 0) {
    case 401: return '后台会话已过期，请重新登录。';
    case 403: return '权限不足，无法登录 Telegram 账号。';
    case 409: return '登录请求已过期，请生成新的二维码。';
    case 422: return 'Telegram 拒绝了两步验证密码，请检查后重试。';
    case 429: return 'Telegram 限制了请求频率。';
    case 502: return 'Telegram 登录或会话保存失败，请稍后重试。';
    case 503: return '请先完成服务端的 Telegram 与会话密钥配置。';
    default: return '登录请求中断，请重试。';
  }
}

export function telegramQrImage(url: string) {
  if (!/^tg:\/\/login\?token=[A-Za-z0-9_-]{1,1024}={0,2}$/.test(url)) throw new Error('二维码连接格式无效');
  const code = qrcode(0, 'M');
  code.addData(url);
  code.make();
  return code.createDataURL(6, 24);
}

export class TelegramQrLogin {
  private state: Snapshot = {phase: 'idle'};
  private listeners = new Set<() => void>();
  private attempt?: Attempt;
  private startAfter = 0;
  private readonly onSignedIn: (telegramId: string) => void;

  constructor(onSignedIn: (telegramId: string) => void) {
    this.onSignedIn = onSignedIn;
  }

  snapshot = () => this.state;

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };

  async start() {
    if (this.attempt) return;
    if (Date.now() < this.startAfter) {
      this.update({phase: 'idle', retryAt: this.startAfter});
      return;
    }
    const attempt: Attempt = {deadline: 0};
    this.attempt = attempt;
    this.update({phase: 'starting'});
    attempt.start = this.open(attempt);
    await attempt.start;
  }

  private async open(attempt: Attempt) {
    try {
      // 关闭弹窗时等待开始请求返回，以便拿到挑战编号后取消。
      const result = await request('start', {}, 45_000);
      if (typeof result.challenge !== 'string' || !result.challenge) throw new Error('缺少挑战编号');
      attempt.challenge = result.challenge;
      if (this.state.phase === 'cancelling') return;
      this.apply(attempt, result);
      this.schedule(attempt);
    } catch (error) {
      if (error instanceof QrRequestError && error.retryAt) this.startAfter = error.retryAt;
      if (this.state.phase !== 'cancelling') {
        if (attempt.challenge) {
          this.update({phase: 'cancel_retry', error: '扫码数据无效，请结束本次扫码后重试。'});
        } else {
          this.stop(attempt);
          this.update({phase: 'failed', retryAt: this.startAfter, error: message(error)});
        }
      }
    }
  }

  async verify(answer: string) {
    const attempt = this.attempt;
    if (!attempt?.challenge || this.state.phase !== TWO_FACTOR || this.state.verifying
      || Date.now() >= attempt.deadline || (this.state.retryAt ?? 0) > Date.now()) return;
    this.interrupt(attempt);
    this.update({...this.state, error: undefined, verifying: true});
    const requestOwner = attempt.request = new AbortController();
    try {
      const result = await request('password',
        {challenge: attempt.challenge, password: answer},
        Math.max(1, attempt.deadline + EXPIRY_GRACE - Date.now()), requestOwner.signal);
      if (requestOwner.signal.aborted) return;
      this.apply(attempt, result);
      this.schedule(attempt);
    } catch (error) {
      if (requestOwner.signal.aborted) return;
      const retryAt = error instanceof QrRequestError ? error.retryAt : undefined;
      if (error instanceof QrRequestError && error.status === 429 && !retryAt) {
        this.finish(attempt, {phase: 'failed', error: '两步验证尝试次数过多，请生成新的二维码。'});
        return;
      }
      if (retryAt || (error instanceof QrRequestError && error.status === 422)) {
        this.update({...this.state, verifying: false, retryAt, error: message(error)});
        this.schedule(attempt);
      } else {
        // 验证响应可能在保存之后才中断。先核对挑战状态。
        this.update({phase: 'checking', expiresAt: attempt.deadline, error: message(error)});
        this.schedule(attempt, 0);
      }
    }
  }

  async cancel() {
    const attempt = this.attempt;
    if (!attempt) return true;
    if (attempt.cancel) return attempt.cancel;
    if (this.state.phase === 'cancel_retry' && (this.state.retryAt ?? 0) > Date.now()) return false;
    this.interrupt(attempt);
    this.update({phase: 'cancelling'});
    attempt.cancel = this.close(attempt);
    return attempt.cancel;
  }

  reset() {
    if (!this.attempt) this.update({phase: 'idle', retryAt: this.startAfter});
  }

  private async close(attempt: Attempt) {
    // 等待期间只保留挑战编号和令牌，界面已经移除了二维码。
    await attempt.start;
    try {
      if (attempt.challenge) {
        const result = await request('cancel', {challenge: attempt.challenge}, STATUS_TIMEOUT);
        if (result.status === 'signed_in') {
          this.apply(attempt, result);
          return true;
        }
        if (!['cancelled', 'expired', 'failed'].includes(result.status)) throw new Error('取消未确认');
      }
    } catch (error) {
      if (error instanceof QrRequestError && error.status === 401) {
        this.finish(attempt, {phase: 'failed', error: message(error)});
        return false;
      }
      if (!(error instanceof QrRequestError && error.status === 409)) {
        const retryAt = error instanceof QrRequestError ? error.retryAt : undefined;
        this.update({phase: 'cancel_retry', retryAt, error: '暂时无法确认扫码已取消，请重试。'});
        attempt.cancel = undefined;
        return false;
      }
    }
    this.finish(attempt, {phase: 'cancelled', retryAt: this.startAfter});
    return true;
  }

  private schedule(attempt: Attempt, delay = POLL_INTERVAL) {
    if (this.attempt !== attempt) return;
    const now = Date.now();
    const limit = attempt.deadline + EXPIRY_GRACE;
    const next = Math.max(now + delay, attempt.pollAfter ?? 0);
    // 到期时先隐藏二维码，再留出有限时间核对刚完成的授权。
    const wake = Math.min(next, now < attempt.deadline ? attempt.deadline : limit);
    attempt.timer = setTimeout(() => {
      const now = Date.now();
      if (now >= limit) {
        this.update({phase: 'cancel_retry', error: '未能确认扫码结果，请结束本次扫码后重试。'});
        return;
      }
      if (now >= attempt.deadline && this.state.phase !== 'checking') {
        this.update({phase: 'checking', expiresAt: attempt.deadline});
      }
      if (now < (attempt.pollAfter ?? 0)) {
        this.schedule(attempt);
      } else {
        void this.poll(attempt);
      }
    }, Math.max(0, wake - now));
  }

  private async poll(attempt: Attempt) {
    const owner = attempt.request = new AbortController();
    const timeout = Math.min(STATUS_TIMEOUT, Math.max(1, attempt.deadline + EXPIRY_GRACE - Date.now()));
    try {
      const result = await request('status', {challenge: attempt.challenge}, timeout, owner.signal);
      if (owner.signal.aborted) return;
      this.apply(attempt, result);
      this.schedule(attempt);
    } catch (error) {
      if (owner.signal.aborted) return;
      if (error instanceof QrRequestError && error.status === 409) {
        this.finish(attempt, {phase: 'expired'});
      } else if (error instanceof QrRequestError && [401, 503].includes(error.status)) {
        this.finish(attempt, {phase: 'failed', error: message(error)});
      } else {
        attempt.pollAfter = error instanceof QrRequestError ? error.retryAt : undefined;
        this.schedule(attempt, 3000);
      }
    }
  }

  private apply(attempt: Attempt, result: Result) {
    switch (result.status) {
      case 'waiting_scan':
        if (result.qrUrl) {
          attempt.deadline = this.deadline(result.expiresAt);
          const expiresAt = attempt.deadline;
          this.update(Date.now() >= expiresAt ? {phase: 'checking', expiresAt}
            : {phase: 'waiting_scan', expiresAt, image: telegramQrImage(result.qrUrl)});
        } else if (!attempt.deadline) {
          throw new Error('缺少扫码数据');
        }
        break;
      case TWO_FACTOR: {
        attempt.deadline = this.deadline(result.expiresAt);
        if (Date.now() >= attempt.deadline) {
          this.update({phase: 'checking', expiresAt: attempt.deadline});
        } else if (this.state.phase !== TWO_FACTOR || this.state.expiresAt !== attempt.deadline) {
          this.update({phase: TWO_FACTOR, expiresAt: attempt.deadline});
        }
        break;
      }
      case 'expired':
      case 'cancelled':
        this.finish(attempt, {phase: result.status});
        break;
      case 'failed':
        this.finish(attempt, {phase: 'failed', error: 'Telegram 登录失败，请生成新的二维码。'});
        break;
      case 'signed_in':
        if (typeof result.telegramId !== 'string' || !/^\d+$/.test(result.telegramId)) throw new Error('账号编号无效');
        this.finish(attempt, {phase: 'signed_in', telegramId: result.telegramId});
        this.onSignedIn(result.telegramId);
        break;
      default: throw new Error('登录状态无效');
    }
  }

  private deadline(value?: string) {
    const deadline = Date.parse(value ?? '');
    if (!Number.isFinite(deadline)) throw new Error('登录期限无效');
    return deadline;
  }

  private interrupt(attempt: Attempt) {
    clearTimeout(attempt.timer);
    attempt.request?.abort();
  }

  private stop(attempt: Attempt) {
    this.interrupt(attempt);
    this.attempt = undefined;
  }

  private finish(attempt: Attempt, state: Snapshot) {
    this.stop(attempt);
    this.update(state);
  }

  private update(state: Snapshot) {
    this.state = state;
    this.listeners.forEach(listener => listener());
  }
}
