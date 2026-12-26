#!/usr/bin/env python3
"""Select an agy profile using both quota windows, with hourly fallback."""

from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import ProxyHandler, Request, build_opener
import io
import hashlib
import json
import math
import os
import re
import runpy
import signal
import subprocess
import sys


CONFIG_PATH = Path(os.environ.get(
    'AGY_QUOTA_ROTATION_CONFIG',
    str(Path.home() / '.gemini/agy-switch/quota-rotation.json'),
))


ALERT_PATH = Path(os.environ.get(
    'AGY_ROTATION_ALERT_STATE',
    str(Path.home() / '.local/state/agy-rotation-alert.json'),
))


class ConfigurationError(RuntimeError):
    pass


def alert_sequence(condition, config, now=None, usable=None):
    """Track consecutive unhealthy runs; log ALERT once per hour at the threshold."""
    if not condition:
        try:
            ALERT_PATH.unlink()
        except FileNotFoundError:
            pass
        return
    threshold = config.get('alertAfterRuns', 3)
    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 1:
        threshold = 3
    now = now or datetime.now(timezone.utc)
    state = {}
    try:
        loaded = json.loads(ALERT_PATH.read_text())
        if isinstance(loaded, dict):
            state = loaded
    except (OSError, ValueError):
        state = {}
    runs = int(state.get('runs') or 0) + 1
    last_alert = state.get('lastAlertAt') or ''
    try:
        since = (now - datetime.fromisoformat(last_alert)).total_seconds()
    except (ValueError, TypeError):
        since = math.inf
    if runs < threshold:
        log(f'DEGRADED runs={runs}/{threshold} usable_accounts={usable if usable is not None else state.get("usable", "unknown")}')
    elif since >= 3600:
        log(f'ALERT runs={runs} 轮换已连续多轮无法按 dashboard 额度充分选择账号，请检查账号与 dashboard。')
        last_alert = now.isoformat()
    try:
        ALERT_PATH.parent.mkdir(parents=True, exist_ok=True)
        ALERT_PATH.write_text(json.dumps({'runs': runs, 'lastAlertAt': last_alert, 'usable': usable}, ensure_ascii=False))
    except OSError:
        pass



def log(message):
    print(f'{datetime.now().isoformat(timespec="seconds")} {message}', flush=True)


def target_profile(profiles, hour):
    """Preserve the original hour-of-day selection, including its wraparound."""
    aliases = list(profiles)
    if not aliases:
        raise RuntimeError('没有可轮换的 agy 账号。')
    index = (hour + 1) % len(aliases) or len(aliases)
    return aliases[index - 1], index


def redact(text):
    text = re.sub(r'(?:sk-[A-Za-z0-9_-]+|ya29\.[A-Za-z0-9_.-]+|1//[A-Za-z0-9_-]+|go-keyring-base64:[A-Za-z0-9+/=]+)', '[REDACTED]', text)
    text = re.sub(r'eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+', '[REDACTED]', text)
    return re.sub(r'[A-Za-z0-9_.+%-]+@[A-Za-z0-9.-]+', '[REDACTED_EMAIL]', text)


def query_dashboard(config, account_ids):
    base = config.get('dashboardUrl', '').rstrip('/')
    parsed = urlparse(base)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ConfigurationError('dashboardUrl 必须是无凭据的 HTTP(S) 地址。')
    timeout = config.get('timeoutSeconds', 65)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 120:
        raise ConfigurationError('timeoutSeconds 必须在 1 到 120 秒之间。')
    request = Request(
        base + '/api/agy/quotas', method='POST',
        headers={'Content-Type': 'application/json', 'Accept': 'application/json'},
        data=json.dumps({'accountIds': account_ids}).encode(),
    )
    # The configured dashboard is normally on the LAN, outside the agy proxy.
    with build_opener(ProxyHandler({})).open(request, timeout=timeout) as response:
        body = response.read(262145)
    if len(body) > 262144:
        raise RuntimeError('dashboard 响应过大。')
    return json.loads(body)


def remaining_percent(period):
    value = period.get('remainingPercent') if isinstance(period, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 100:
        return None
    return value


def reset_seconds(period, now):
    """Keep absent/invalid reset times unknown; a reported elapsed time is due."""
    value = period.get('resetAt') if isinstance(period, dict) else None
    if not isinstance(value, str) or not value:
        return None
    try:
        reset = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if reset.tzinfo is None:
            return None
        return max(0, (reset - now).total_seconds())
    except (ValueError, OverflowError):
        return None


def format_seconds(value):
    return 'unknown' if value is None else f'{value:.0f}'


LAST_SELECTION = {}


def fallback_percent(row):
    """Return a per-model remaining percentage when no explicit window exists."""
    fallback = row.get('fallback')
    if not isinstance(fallback, dict):
        return None
    value = fallback.get('remainingPercent')
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 100:
        return None
    return value


def freshness(row, now):
    """Age of the dashboard row in seconds; infinite when unusable."""
    try:
        updated = datetime.fromisoformat(str(row.get('updatedAt', '')).replace('Z', '+00:00'))
        if updated.tzinfo is None:
            return math.inf
        return (now - updated).total_seconds()
    except (ValueError, TypeError, AttributeError):
        return math.inf


def group_usable(row, now):
    """Score an account by both explicit windows; None when either is missing."""
    remaining = remaining_percent(row.get('fiveHour'))
    weekly = remaining_percent(row.get('weekly'))
    if remaining is None or weekly is None:
        return None
    if not -30 <= freshness(row, now) <= 120:
        return None
    resets = [value for value in (reset_seconds(row.get('fiveHour'), now), reset_seconds(row.get('weekly'), now))
              if value is not None]
    return min(remaining, weekly), (min(resets) if resets else math.inf)


def model_usable(row, now):
    """Score an account by its per-model quota alone."""
    usable = fallback_percent(row)
    if usable is None:
        return None
    reset = reset_seconds(row.get('fallback'), now)
    return usable, (math.inf if reset is None else reset)


def account_usable(row, now, allow_model):
    """Score one account, falling back per account rather than per run.

    An account the dashboard reports as successful must supply both explicit
    windows (missing ones stay failures). Accounts without the Gemini Models
    group report ok=false; their per-model quota describes the same underlying
    pool, so it is used for those accounts only. That keeps every account
    comparable without weakening the explicit-window contract.
    """
    if row.get('ok') is True:
        if not -30 <= freshness(row, now) <= 120:
            return None
        weekly = remaining_percent(row.get('weekly'))
        if weekly is None:
            return None
        if row.get('weeklyOnly') is True and row.get('fiveHour') is None:
            reset = reset_seconds(row.get('weekly'), now)
            return weekly, (math.inf if reset is None else reset)
        remaining = remaining_percent(row.get('fiveHour'))
        if remaining is None:
            return None
        resets = [value for value in (
            reset_seconds(row.get('fiveHour'), now),
            reset_seconds(row.get('weekly'), now),
        ) if value is not None]
        return min(remaining, weekly), (min(resets) if resets else math.inf)
    return model_usable(row, now) if allow_model else None


def select_dashboard_profile(profiles, current, config, now=None):
    mapping = config.get('accountIds')
    if not isinstance(mapping, dict) or any(
        not isinstance(mapping.get(alias), str) or not mapping[alias].strip()
        for alias in profiles
    ):
        raise RuntimeError('每个本地 agy 别名都必须配置 dashboard 账号 ID。')
    allow_model = config.get('modelFallback', True) is not False
    account_ids = list(dict.fromkeys(mapping[alias] for alias in profiles))
    response = query_dashboard(config, account_ids)
    # The dashboard sets a top-level ok only when an account has explicit
    # windows. Model-level answers are per-account, so validate the mapping
    # instead of rejecting an otherwise usable response.
    if not isinstance(response, dict) or not isinstance(response.get('accounts'), dict):
        raise RuntimeError('dashboard 未返回成功的额度查询。')
    now = now or datetime.now(timezone.utc)
    now = now.astimezone(timezone.utc)

    candidates = {}
    for alias in profiles:
        identity_hash = config.get('identityHashes', {}).get(alias)
        if identity_hash:
            subject = profiles[alias].get('info', {}).get('sub', '')
            if not subject or hashlib.sha256(subject.encode()).hexdigest() != identity_hash:
                log(f'PROFILE-NOT-READY target={alias} reason=identity-mismatch')
                continue
        row = response['accounts'].get(mapping[alias])
        if not isinstance(row, dict):
            log(f'QUOTA-UNAVAILABLE target={alias}')
            continue
        if row.get('ok') is not True and not allow_model:
            log(f'QUOTA-UNAVAILABLE target={alias}')
            continue
        scored = account_usable(row, now, allow_model)
        if scored is None:
            log(f'QUOTA-UNAVAILABLE target={alias}')
            continue
        usable, next_reset = scored
        candidates[alias] = (usable, next_reset)
        five_hour = remaining_percent(row.get('fiveHour')) if row.get('ok') is True else None
        weekly = remaining_percent(row.get('weekly')) if row.get('ok') is True else None
        model = fallback_percent(row)
        log(f'QUOTA target={alias} usable={usable:.6f}% 5h={format_seconds(five_hour)} '
            f'weekly={format_seconds(weekly)} model={format_seconds(model)} '
            f'reset_seconds={format_seconds(next_reset)}')

    if not candidates:
        raise RuntimeError('dashboard 未返回有效且新鲜的 Gemini 5 小时和周额度，也没有可用的模型级额度。')
    LAST_SELECTION['usable'] = len(candidates)
    maximum = max(score for score, _ in candidates.values())
    shortest_reset = min(reset for score, reset in candidates.values() if score == maximum)
    tied = [alias for alias, value in candidates.items() if value == (maximum, shortest_reset)]
    target = current if current in tied else tied[0]
    return target, maximum


def probe_models():
    proc = subprocess.Popen(
        ['/bin/zsh', '-ic',
         'whence proxy_on >/dev/null 2>&1 || exit 127; eval proxy_on || exit $?; agy models'],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, start_new_session=True,
        env={**os.environ, 'AGY_SWITCH_MANAGED_SESSION': '1'},
    )
    try:
        output, _ = proc.communicate(timeout=120)
        return proc.returncode, output
    except subprocess.TimeoutExpired:
        return 124, 'proxy_on + agy models 超过 120 秒未返回。'
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()


def run_locked(manager, now=None):
    recovery = manager['SWITCH_DIR'] / 'scheduled-hi-recovery.json'
    if recovery.exists():
        saved = manager['read_token_data'](recovery)
        if not saved or not saved.get('original'):
            raise RuntimeError('保活任务恢复文件无效，拒绝覆盖登录状态。')
        manager['install_live_token'](saved['original'])
        recovery.unlink()
        log('RECOVERED 上次中断的保活任务已恢复原凭据。')

    manager['auto_init']()
    manager['sync_live_token']()
    profiles = manager['list_profiles']()
    if not profiles:
        raise RuntimeError('没有可轮换的 agy 账号。')
    hour = (now or datetime.now()).hour
    config = json.loads(CONFIG_PATH.read_text())
    if not isinstance(config, dict):
        raise RuntimeError('额度轮换配置必须是对象。')
    mapping = config.get('accountIds', {})
    if not isinstance(mapping, dict) or any(not isinstance(mapping.get(a), str) or not mapping[a].strip() for a in profiles):
        raise RuntimeError('每个本地 agy 别名都必须配置 dashboard 账号 ID。')
    identity_hashes = config.get('identityHashes', {})
    if not isinstance(identity_hashes, dict) or any(
        not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{64}', value)
        for value in identity_hashes.values()
    ):
        raise ConfigurationError('identityHashes 必须包含 Google OAuth subject 的 SHA-256。')
    source = 'dashboard'
    LAST_SELECTION.clear()
    try:
        target, score = select_dashboard_profile(
            profiles, manager['get_config']().get('desired_active') or manager['get_config']().get('active'), config, now,
        )
        log(f'SELECT source=dashboard target={target} score={score:.6f}% '
            f'usable_accounts={LAST_SELECTION.get("usable", 0)} model_only={LAST_SELECTION.get("modelOnly", 0)}')
        # Fewer than two usable accounts means rotation can no longer trade off
        # quota between accounts; warn after repeated runs.
        alert_sequence(LAST_SELECTION.get('usable', 0) < 2, config, now, LAST_SELECTION.get('usable', 0))
    except ConfigurationError:
        raise
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        source = 'hourly-fallback'
        target, index = target_profile(profiles, hour)
        # Do not log raw HTTP error bodies, URLs or Google credential text.
        log(f'FALLBACK reason={type(exc).__name__} H={hour} index={index} target={target}')
        alert_sequence(True, config, now)
    identity_hash = identity_hashes.get(target)
    subject = profiles[target].get('info', {}).get('sub', '')
    if identity_hash and (not subject or hashlib.sha256(subject.encode()).hexdigest() != identity_hash):
        raise RuntimeError(f'目标账号 {target} 正在等待指定 Google 身份的登录信息更新。')
    expected = manager['read_token_data'](profiles[target]['token_path'])
    log(f'BEGIN H={hour} n={len(profiles)} source={source} target={target}')
    active = manager['get_config']()
    unchanged = active.get('active') == target and active.get('desired_active') == target
    if unchanged:
        try:
            manager['verify_live_token'](expected)
        except RuntimeError:
            unchanged = False
    if not unchanged:
        # agy-switch's interactive output includes personal email addresses.
        with redirect_stdout(io.StringIO()):
            manager['cmd_switch'](target)
    manager['verify_live_token'](expected)
    if manager['get_config']().get('active') != target:
        raise RuntimeError('活动账号配置与轮换目标不一致。')
    log(f'SWITCH-VERIFIED target={target} keychain=true token_file=true unchanged={str(unchanged).lower()}')

    code, output = probe_models()
    if code != 0 or not re.search(r'gemini-[\w.-]+', output):
        log(f'PROBE-FAIL target={target} exit={code}')
        for line in output.splitlines()[-10:]:
            log(redact(line))
        return 1
    manager['verify_live_token'](expected)
    if manager['get_config']().get('active') != target:
        raise RuntimeError('agy 探测期间活动账号被其他进程改变。')
    manager['sync_live_token']()
    log(f'PROBE-OK target={target} agy_models=true')
    log(f'OK H={hour} n={len(profiles)} source={source} target={target} verified=true')
    return 0


def run_hourly(manager, now=None):
    """Keep the existing entry point and shared lock used by local automation."""
    try:
        with manager['account_lock'](blocking=False):
            return run_locked(manager, now)
    except BlockingIOError:
        log('SKIP 其他账号任务正在持锁，下个 10 分钟周期重试。')
        return 0


def stop(signum, frame):
    raise InterruptedError(f'signal={signum}')


if __name__ == '__main__':
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)
    try:
        sys.exit(run_hourly(runpy.run_path(str(Path.home() / 'bin/agy-switch'))))
    except InterruptedError:
        log('FAIL 轮换任务被中断。')
        sys.exit(130)
    except Exception as exc:
        detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        log(f'FAIL {redact(detail)}')
        sys.exit(1)
