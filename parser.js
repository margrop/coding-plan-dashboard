function firstNumber(value, keys) {
  for (const key of keys) {
    const candidate = value?.[key];
    if (typeof candidate === 'number' && Number.isFinite(candidate)) return candidate;
    if (typeof candidate === 'string' && candidate.trim() !== '' && Number.isFinite(Number(candidate))) {
      return Number(candidate);
    }
  }
  return null;
}

function firstValue(value, keys) {
  for (const key of keys) {
    if (value && value[key] !== undefined && value[key] !== null) return value[key];
  }
  return null;
}

function percent(value) {
  if (typeof value === 'string') value = value.replace('%', '');
  return Number.isFinite(Number(value)) ? Number(value) : 0;
}

function normalizeWindows(value) {
  return Array.isArray(value.model_remains) ? value.model_remains.map(item => {
    const weeklyTotalRaw = item.current_weekly_total_percent ?? item.current_weekly_total ?? item.weekly_total_percent;
    const weeklyTotal = percent(weeklyTotalRaw);
    const weeklyStatus = Number(item.current_weekly_status ?? item.weekly_status);
    const weeklyAvailable = !!weeklyTotalRaw && weeklyTotal > 0 && !(Number.isFinite(weeklyStatus) && weeklyStatus !== 1);
    return {
      modelName: item.model_name || 'Plan',
      interval: {
        usedPercent: percent(item.current_interval_used_percent),
        totalPercent: percent(item.current_interval_total_percent) || 100,
        remainingPercent: Math.max(0, 100 - percent(item.current_interval_used_percent)),
        startAt: item.start_time || null,
        resetAt: item.end_time || null
      },
      weekly: {
        available: weeklyAvailable,
        usedPercent: percent(item.current_weekly_used_percent),
        totalPercent: weeklyTotal || 100,
        remainingPercent: Math.max(0, 100 - percent(item.current_weekly_used_percent)),
        startAt: item.weekly_start_time || null,
        resetAt: item.weekly_end_time || null
      }
    };
  }) : [];
}

function unwrap(value) {
  if (!value || typeof value !== 'object') return {};
  return value.data && typeof value.data === 'object' ? value.data : value;
}

function normalizeCodex(payload) {
  const value = unwrap(payload);
  return {
    remaining: firstNumber(value, ['remaining', 'remaining_credits', 'reset_credits', 'credits_remaining']) ?? 0,
    resetAt: firstValue(value, ['reset_at', 'resetAt', 'reset_time', 'resetTime']),
    windows: normalizeWindows(value)
  };
}

function normalizeCodexCredits(payload) {
  const value = unwrap(payload);
  const credits = Array.isArray(value.credits) ? value.credits : [];
  const availableCount = firstNumber(value, ['available_count', 'availableCount']) ?? credits.filter(item => item?.status === 'available').length;
  const availableExpirations = credits
    .filter(item => item?.status === 'available' && item.expires_at)
    .map(item => item.expires_at)
    .sort((left, right) => Date.parse(left) - Date.parse(right));
  return { availableCount, credits, nextExpiresAt: availableExpirations[0] || null, updatedAt: Date.now() };
}

function normalizeCodexUsage(payload) {
  const unwrapped = unwrap(payload);
  const value = unwrapped.usage && typeof unwrapped.usage === 'object' ? { ...unwrapped, ...unwrapped.usage } : unwrapped;
  const rateLimit = value.rate_limit && typeof value.rate_limit === 'object' ? value.rate_limit : {};
  const toWindow = (window, fallbackName) => {
    if (!window || typeof window !== 'object') return { name: fallbackName, available: false, usedPercent: 0, remainingPercent: 100, resetAt: null, resetAfterSeconds: null };
    const seconds = firstNumber(window, ['limit_window_seconds']) ?? 0;
    const name = seconds === 18000 ? '5h' : seconds >= 604800 ? 'weekly' : fallbackName;
    const usedPercent = Math.max(0, Math.min(100, percent(window.used_percent)));
    const resetAt = firstNumber(window, ['reset_at']);
    return { name, available: true, usedPercent, remainingPercent: Math.max(0, 100 - usedPercent), resetAt: resetAt ? resetAt * 1000 : null, resetAfterSeconds: firstNumber(window, ['reset_after_seconds']) };
  };
  const resetCards = firstNumber(value.rate_limit_reset_credits, ['available_count']) ?? null;
  return {
    windows: [toWindow(rateLimit.primary_window, 'weekly'), toWindow(rateLimit.secondary_window, '5h')],
    resetCards,
    planType: value.plan_type || null,
    updatedAt: Date.now()
  };
}

function normalizeCodexNewApi(payload) {
  const value = unwrap(payload);
  const usage = normalizeCodexUsage(value.usage && typeof value.usage === 'object' ? value.usage : value);
  const result = { usage, updatedAt: Date.now() };
  if (Array.isArray(value.credits) && value.credits.length) {
    result.credits = normalizeCodexCredits(value);
  }
  return result;
}

function normalizeMiniMax(payload) {
  const value = unwrap(payload);
  const remaining = firstNumber(value, ['remains_percent', 'remaining_percent', 'remain_percent', 'remainingPercent']);
  const windows = normalizeWindows(value);
  const windowRemaining = windows[0]?.interval?.remainingPercent;
  const normalizedRemaining = windowRemaining === undefined
    ? (remaining === null ? 0 : Math.max(0, Math.min(100, remaining)))
    : windowRemaining;
  return { limit: 100, used: 100 - normalizedRemaining, remaining: normalizedRemaining, unit: '%', windows };
}

function normalizeKimi(payload) {
  const value = unwrap(payload);
  const ratioToPercent = ratio => Number.isFinite(Number(ratio)) ? Math.max(0, Math.min(100, Number(ratio) * 100)) : 0;
  const periods = [];
  if (value.ratelimitCode5h && typeof value.ratelimitCode5h === 'object') {
    periods.push({ name: '5h', usedPercent: ratioToPercent(value.ratelimitCode5h.ratio), remainingPercent: Math.max(0, 100 - ratioToPercent(value.ratelimitCode5h.ratio)), resetAt: value.ratelimitCode5h.resetTime || null });
  }
  if (value.ratelimitCode7d && typeof value.ratelimitCode7d === 'object') {
    periods.push({ name: '7d', usedPercent: ratioToPercent(value.ratelimitCode7d.ratio), remainingPercent: Math.max(0, 100 - ratioToPercent(value.ratelimitCode7d.ratio)), resetAt: value.ratelimitCode7d.resetTime || null });
  }
  if (value.subscriptionBalance && typeof value.subscriptionBalance === 'object') {
    const used = ratioToPercent(value.subscriptionBalance.amountUsedRatio ?? value.subscriptionBalance.kimiCodeUsedRatio);
    periods.push({ name: '订阅', usedPercent: used, remainingPercent: Math.max(0, 100 - used), resetAt: value.subscriptionBalance.expireTime || null });
  }
  const used = periods.length ? Math.max(...periods.map(period => period.usedPercent)) : 0;
  return { limit: 100, used, remaining: Math.max(0, 100 - used), unit: '%', periods, updatedAt: Date.now() };
}

function normalizeQianwen(payload) {
  const ratioToPercent = ratio => Number.isFinite(Number(ratio)) ? Math.max(0, Math.min(100, Number(ratio) * 100)) : 0;
  const root = unwrap(payload);
  let value = root;
  for (const key of ['DataV2', 'data', 'data', 'data']) {
    if (value && typeof value[key] === 'object') value = value[key];
  }
  const periods = [];
  const quotaWindows = [
    ['5h', 'per5HourPercentage', 'per5HourResetTime'],
    ['1w', 'per1WeekPercentage', 'per1WeekResetTime'],
    ['monthly', 'per1MonthPercentage', 'per1MonthResetTime']
  ];
  for (const [name, percentKey, resetKey] of quotaWindows) {
    if (value[percentKey] === undefined || value[percentKey] === null) continue;
    const usedPercent = ratioToPercent(value[percentKey]);
    periods.push({ name, usedPercent, remainingPercent: Math.max(0, 100 - usedPercent), resetAt: firstNumber(value, [resetKey]) });
  }
  const used = periods.length ? Math.max(...periods.map(period => period.usedPercent)) : 0;
  return { limit: 100, used, remaining: Math.max(0, 100 - used), unit: '%', periods, updatedAt: Date.now() };
}

function normalizeZhipu(payload) {
  const value = unwrap(payload);
  const limits = Array.isArray(value.limits) ? value.limits : [];
  const parsePercentage = item => {
      const rawPercentage = typeof item.percentage === 'string' ? item.percentage.replace('%', '') : item.percentage;
      const percentage = Number(rawPercentage);
      return Number.isFinite(percentage) ? Math.max(0, Math.min(100, percentage)) : null;
  };
  const resetAt = item => firstValue(item, ['nextResetTime', 'next_reset_time', 'resetTime', 'reset_time']);
  const tokenLimits = limits
    .map((item, index) => item && typeof item === 'object' && ['TOKENS_LIMIT', 'CREDIT_LIMIT'].includes(item.type)
      ? { item, index, usedPercent: parsePercentage(item), resetAt: resetAt(item) }
      : null)
    .filter(entry => entry && entry.usedPercent !== null)
    .sort((left, right) => {
      const windowRank = item => {
        const unit = Number(item.item.unit);
        const number = Number(item.item.number);
        if (unit === 3 && number === 5) return 0;
        if (unit === 6 && (number === 1 || number === 7)) return 1;
        return 2;
      };
      const rankDifference = windowRank(left) - windowRank(right);
      if (rankDifference) return rankDifference;
      const leftReset = Number(left.resetAt);
      const rightReset = Number(right.resetAt);
      if (Number.isFinite(leftReset) && Number.isFinite(rightReset) && leftReset !== rightReset) return leftReset - rightReset;
      return left.index - right.index;
    });
  const periods = tokenLimits.map((entry, index) => {
    const unit = Number(entry.item.unit);
    const number = Number(entry.item.number);
    const name = unit === 3 && number === 5 ? '5h' : unit === 6 && (number === 1 || number === 7) ? 'weekly' : index === 0 ? '5h' : 'weekly';
    return { name, usedPercent: entry.usedPercent, remainingPercent: Math.max(0, 100 - entry.usedPercent), resetAt: entry.resetAt ?? null };
  });
  const timeLimit = limits.find(item => item && typeof item === 'object' && item.type === 'TIME_LIMIT');
  const timeUsedPercent = timeLimit ? parsePercentage(timeLimit) : null;
  if (timeUsedPercent !== null) {
    periods.push({ name: 'time', usedPercent: timeUsedPercent, remainingPercent: Math.max(0, 100 - timeUsedPercent), resetAt: resetAt(timeLimit) ?? null });
  }
  const order = { '5h': 0, weekly: 1, time: 2 };
  periods.sort((left, right) => order[left.name] - order[right.name]);
  const used = periods.length ? Math.max(...periods.map(period => period.usedPercent)) : 0;
  return { limit: 100, used, remaining: Math.max(0, 100 - used), unit: '%', periods, updatedAt: Date.now() };
}

function normalizeLongCat(payload) {
  const value = unwrap(payload);
  const periods = [];
  const addLot = (lot, fallbackName) => {
    if (!lot || typeof lot !== 'object') return;
    const ratio = firstNumber(lot, ['consumedRatio']) ?? 0;
    const usedPercent = Math.max(0, Math.min(100, ratio * 100));
    let name = fallbackName;
    if (lot.source === 'FREE_PACK') name = '免费额度';
    else if (typeof lot.source === 'string' && lot.source.startsWith('PACK_')) name = '付费额度';
    periods.push({
      name,
      usedPercent,
      remainingPercent: Math.max(0, 100 - usedPercent),
      expireTime: lot.expireTime || null
    });
  };
  addLot(value.currentLot, '当前额度');
  if (Array.isArray(value.otherLots)) value.otherLots.forEach(lot => addLot(lot, '其他额度'));
  const used = periods.length ? Math.max(...periods.map(period => period.usedPercent)) : 0;
  return { limit: 100, used, remaining: Math.max(0, 100 - used), unit: '%', periods, updatedAt: Date.now() };
}

function normalizeVolcengine(payload) {
  const value = payload?.Result && typeof payload.Result === 'object' ? payload.Result : unwrap(payload);
  const afpPeriods = [
    ['5h', value.AFPFiveHour],
    ['weekly', value.AFPWeekly],
    ['monthly', value.AFPMonthly]
  ].filter(([, item]) => item && typeof item === 'object').map(([name, item]) => {
    const quota = firstNumber(item, ['Quota']) ?? 0;
    const used = firstNumber(item, ['Used']) ?? 0;
    const usedPercent = quota ? used / quota * 100 : 0;
    const resetTime = firstNumber(item, ['ResetTime']);
    return { name, quota, used, usedPercent, remainingPercent: quota ? Math.max(0, 100 - usedPercent) : 100, resetAt: resetTime && resetTime > 0 ? resetTime : null };
  });
  const periods = afpPeriods.length ? afpPeriods : Array.isArray(value.QuotaUsage) ? value.QuotaUsage.map(item => ({
    name: String(item.Level || '').toLowerCase(),
    usedPercent: percent(item.Percent),
    remainingPercent: Math.max(0, 100 - percent(item.Percent)),
    resetAt: firstNumber(item, ['ResetTimestamp']) > 0 ? firstNumber(item, ['ResetTimestamp']) * 1000 : null
  })) : [];
  const details = Array.isArray(value.Details) ? value.Details.map(item => ({
    time: item.Time || null,
    objectName: item.ObjectName || '',
    usage: firstNumber(item, ['Usage']) ?? 0,
    unit: item.Unit || '',
    billingType: item.BillingType || ''
  })) : [];
  if (periods.length) {
    const usedPercent = Math.max(...periods.map(period => period.usedPercent));
    return { limit: 100, used: usedPercent, remaining: Math.max(0, 100 - usedPercent), unit: '%', periods, details };
  }
  const limit = firstNumber(value, ['total', 'total_count', 'quota', 'limit', 'plan_quota', 'totalQuota']);
  const used = firstNumber(value, ['used', 'used_count', 'usage', 'consumed', 'usedQuota']);
  const remaining = firstNumber(value, ['remaining', 'remain', 'remaining_count', 'left', 'leftQuota']);
  const resolvedLimit = limit ?? ((used ?? 0) + (remaining ?? 0));
  const resolvedUsed = used ?? Math.max(0, resolvedLimit - (remaining ?? 0));
  return {
    limit: resolvedLimit,
    used: resolvedUsed,
    remaining: Math.max(0, resolvedLimit - resolvedUsed),
    unit: '次',
    periods,
    details
  };
}

function normalizeClaude(payload) {
  const value = payload && typeof payload === 'object' ? payload : {};
  const labels = [['five_hour', '5h'], ['seven_day', 'weekly'],
    ['seven_day_opus', 'Opus周额度'], ['seven_day_sonnet', 'Sonnet周额度'],
    ['seven_day_oauth_apps', 'OAuth应用周额度'], ['seven_day_cowork', 'Cowork周额度']];
  const periods = [];
  for (const [key, name] of labels) {
    const bucket = value[key];
    const utilization = bucket && typeof bucket === 'object' ? firstNumber(bucket, ['utilization']) : null;
    if (utilization === null || utilization === undefined || utilization < 0) continue;
    const usedPercent = Math.max(0, Math.min(100, utilization));
    periods.push({ name, usedPercent, remainingPercent: 100 - usedPercent,
      resetAt: typeof bucket.resets_at === 'string' && Number.isFinite(Date.parse(bucket.resets_at)) ? bucket.resets_at : null });
  }
  const used = periods.length ? Math.max(...periods.map(period => period.usedPercent)) : 0;
  return { limit: periods.length ? 100 : null, used: periods.length ? used : null,
    remaining: periods.length ? 100 - used : null, unit: '%', periods, updatedAt: Date.now() };
}

function normalizeGoogleAi(payload) {
  const value = unwrap(payload);
  const empty = { limit: null, used: null, remaining: null, unit: '%', periods: [], updatedAt: Date.now() };
  if (payload?.error || payload?.success === false || value.error || value.success === false) return empty;
  const fraction = bucket => {
    const raw = bucket.remainingFraction ?? bucket.remaining_fraction;
    if (!['number', 'string'].includes(typeof raw) || (typeof raw === 'string' && !raw.trim())) return null;
    const number = Number(raw);
    return Number.isFinite(number) && number >= 0 && number <= 1 ? number : null;
  };
  const period = (name, bucket, remaining) => ({ name, usedPercent: (1 - remaining) * 100,
    remainingPercent: remaining * 100,
    resetAt: typeof (bucket.resetTime || bucket.reset_at) === 'string'
      && Number.isFinite(Date.parse(bucket.resetTime || bucket.reset_at)) ? (bucket.resetTime || bucket.reset_at) : null });
  const catalog = value.models && typeof value.models === 'object' && !Array.isArray(value.models) ? value.models : {};
  const available = model => model && typeof model === 'object' && !Array.isArray(model)
    && model.disabled !== true && model.available !== false && model.isInternal !== true;
  const version = text => (String(text).match(/\d+(?:[.-]\d+)*/)?.[0] || '0').split(/[.-]/).map(Number);
  const compareVersion = (left, right) => {
    for (let index = 0; index < Math.max(left.length, right.length); index++) {
      const difference = (right[index] || 0) - (left[index] || 0);
      if (difference) return difference;
    }
    return 0;
  };
  const compareId = (left, right) => left < right ? -1 : left > right ? 1 : 0;
  const geminiVersion = id => {
    const match = id.match(/^gemini-(\d+)(?:\.(\d+))?(?:\.(\d+))?/);
    return [1, 2, 3].map(index => Number(match?.[index] || 0));
  };
  const isArgon = text => /argon|agron/i.test(text);
  const agronPriority = id => id.toLowerCase() === 'gemini-4-argon' ? -4
    : id.toLowerCase().startsWith('gemini-4-argon-') ? -3 : id.toLowerCase() === 'gemini-4-agron' ? -2 : -1;
  const agronModels = Object.entries(catalog).filter(([id, model]) => /^[A-Za-z0-9._-]+$/.test(id)
      && available(model)
      && isArgon(`${id} ${model.displayName || ''} ${model.model || ''}`))
    .sort(([left], [right]) => agronPriority(left) - agronPriority(right)
      || (left < right ? -1 : left > right ? 1 : 0));
  const supportsAgron = agronModels.length > 0;
  const agronIds = new Set(agronModels.map(([id]) => id));
  const groups = (Array.isArray(value.groups) ? value.groups : []).filter(item => item && typeof item === 'object');
  const selectGroup = agron => {
    const available = groups.filter(item => isArgon(String(item.displayName || '')) === agron);
    const preferred = agron ? ['gemini4argon', 'gemini4agron'] : ['geminimodels'];
    return preferred.map(name => available.find(item => String(item.displayName || '').toLowerCase().replace(/[^a-z0-9]/g, '') === name)).find(Boolean)
      || available.find(item => agron || String(item.displayName || '').toLowerCase().includes('gemini'));
  };
  const group = selectGroup(supportsAgron);
  const modelName = /argon/i.test(`${group?.displayName || ''} ${agronModels.map(([id, model]) => `${id} ${model.displayName || ''} ${model.model || ''}`).join(' ')}`)
    ? 'GEMINI 4 ARGON' : 'GEMINI 4 AGRON';
  const readWindows = selectedGroup => {
    const windows = new Map();
    for (const bucket of Array.isArray(selectedGroup?.buckets) ? selectedGroup.buckets : []) {
      if (!bucket) continue;
      const name = String(bucket.window || '').toLowerCase();
      if (!['5h', 'weekly'].includes(name)) continue;
      const remaining = fraction(bucket);
      if (remaining === null) continue;
      if (!windows.has(name) || remaining * 100 < windows.get(name).remainingPercent)
        windows.set(name, period(name, bucket, remaining));
    }
    return windows;
  };
  const candidates = (Array.isArray(value.buckets) ? value.buckets : [])
    .filter(bucket => bucket && typeof bucket === 'object')
    .map(bucket => [bucket.modelId ?? bucket.model_id, bucket]);
  for (const [id, model] of Object.entries(catalog))
    if (available(model)) candidates.push([id, model.quotaInfo ?? model.quota_info]);
  const compareModel = (left, right, agron) => agron
    ? agronPriority(left) - agronPriority(right) || compareId(left, right)
    : compareVersion(geminiVersion(left), geminiVersion(right))
      || (/-tiered$/.test(left) ? 1 : /-(high|medium|low)$/.test(left) ? 2 : 0)
        - (/-tiered$/.test(right) ? 1 : /-(high|medium|low)$/.test(right) ? 2 : 0)
      || compareId(left, right);
  const allModels = new Map();
  for (const [id, bucket] of candidates) {
    if (typeof id !== 'string' || !/^[A-Za-z0-9._-]+$/.test(id) || !bucket || typeof bucket !== 'object') continue;
    const metadata = catalog[id];
    if (metadata && !available(metadata)) continue;
    if (!/^(gemini|claude|gpt)-/i.test(id) && !metadata?.displayName && !agronIds.has(id)) continue;
    const remaining = fraction(bucket);
    if (remaining === null) continue;
    if (!allModels.has(id) || remaining * 100 < allModels.get(id).remainingPercent) {
      const { name, ...quota } = period(id, bucket, remaining);
      allModels.set(id, { modelId: id, modelName: typeof metadata?.displayName === 'string'
        && metadata.displayName.trim() ? metadata.displayName.trim() : id, ...quota });
    }
  }
  const family = id => /^gemini-/i.test(id) ? 0 : /^claude-/i.test(id) ? 1 : /^gpt-/i.test(id) ? 2 : 3;
  const displayModels = [...allModels.values()].sort((left, right) => family(left.modelId) - family(right.modelId)
    || compareVersion(version(left.modelName), version(right.modelName)) || compareId(left.modelId, right.modelId));
  const modelDetails = displayModels.length ? { modelQuotas: displayModels } : {};
  const modelQuotas = agron => candidates.filter(([id, bucket]) => typeof id === 'string'
    && (agron ? agronIds.has(id) : /^gemini-[a-z0-9._-]+$/.test(id) && !isArgon(id))
    && (!catalog[id] || available(catalog[id]))
    && bucket && typeof bucket === 'object' && fraction(bucket) !== null)
    .map(([id, bucket]) => ({ ...period(id, bucket, fraction(bucket)), modelId: id }))
    .sort((left, right) => compareModel(left.modelId, right.modelId, agron)
      || left.remainingPercent - right.remainingPercent);
  const windows = readWindows(group);
  const geminiWindows = supportsAgron ? readWindows(selectGroup(false)) : new Map();
  const geminiPeriods = ['5h', 'weekly'].filter(name => geminiWindows.has(name))
    .map(name => ({ ...geminiWindows.get(name), name: `gemini-${name}`,
      label: `Gemini · ${name === '5h' ? '5小时' : '周额度'}` }));
  // Argon accounts can also return an ordinary Gemini model quota without a window.
  const geminiModel = supportsAgron ? modelQuotas(false)[0] : null;
  if (geminiModel) {
    const { modelId, ...quota } = geminiModel;
    geminiPeriods.push({ ...quota, name: 'gemini-model', label: `${modelId} · 模型额度` });
  }
  const hasProModels = [...allModels.keys()].some(id => /^(claude|gpt)-/i.test(id)
    || /^gemini-\d+(?:\.\d+)*-(?:neon|carbon)\b/i.test(id));
  const hasProGroups = groups.some(item => {
    const name = String(item.displayName || '').toLowerCase();
    if (name && !isArgon(name) && !name.includes('gemini')) return true;
    return Array.isArray(item.buckets) && item.buckets.some(bucket => /^3p-/i.test(String(bucket?.bucketId || '')));
  });
  const tierLabel = supportsAgron ? null
    : (hasProGroups || hasProModels) ? 'Pro'
    : windows.has('5h') ? 'Trial'
    : windows.has('weekly') ? 'Starter'
    : null;
  const tierInfo = tierLabel ? { tierLabel } : {};
  const periods = (supportsAgron ? ['weekly', '5h'] : ['5h', 'weekly'])
    .filter(name => windows.has(name)).map(name => windows.get(name));
  if (periods.length) {
    const used = supportsAgron ? periods[0].usedPercent : Math.max(...periods.map(item => item.usedPercent));
    if (supportsAgron) for (const item of periods)
      item.label = `${modelName} · ${item.name === 'weekly' ? '周限额' : '5小时限额'}`;
    return { limit: 100, used, remaining: 100 - used, unit: '%', periods: [...periods, ...geminiPeriods], ...modelDetails, ...tierInfo,
      ...(supportsAgron ? { modelId: agronModels[0][0], modelName, planLabel: 'Agron',
        quotaSource: 'agron', primaryPeriodName: periods[0].name } : {}), updatedAt: Date.now() };
  }
  const models = modelQuotas(supportsAgron);
  if (!models.length) return empty;
  const { modelId, ...selected } = models[0];
  if (supportsAgron) selected.label = `${modelName} · 模型额度`;
  return { limit: 100, used: selected.usedPercent, remaining: selected.remainingPercent,
    unit: '%', periods: [selected, ...geminiPeriods], ...modelDetails, ...tierInfo, modelId, quotaSource: 'model',
    ...(supportsAgron ? { modelName, planLabel: 'Agron', primaryPeriodName: selected.name } : {}),
    updatedAt: Date.now() };
}

module.exports = { normalizeCodex, normalizeCodexCredits, normalizeCodexNewApi, normalizeCodexUsage, normalizeMiniMax, normalizeKimi, normalizeQianwen, normalizeZhipu, normalizeLongCat, normalizeVolcengine, normalizeGoogleAi, normalizeClaude };
