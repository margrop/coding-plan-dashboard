const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {
  normalizeCodex,
  normalizeCodexCredits,
  normalizeCodexNewApi,
  normalizeCodexUsage,
  normalizeMiniMax,
  normalizeKimi,
  normalizeGoogleAi,
  normalizeClaude,
  normalizeLongCat,
  normalizeQianwen,
  normalizeVolcengine,
  normalizeZhipu
} = require('../parser.js');

test('normalizes Claude percentages directly and preserves actual reset times', () => {
  const result = normalizeClaude({
    five_hour: { utilization: 2, resets_at: '2026-10-17T12:00:00+00:00' },
    seven_day: { utilization: 0, resets_at: '2026-10-22T00:00:00Z' },
    seven_day_opus: null,
    extra_usage: { is_enabled: false, utilization: null }
  });
  assert.deepEqual(result.periods, [
    { name: '5h', usedPercent: 2, remainingPercent: 98, resetAt: '2026-10-17T12:00:00+00:00' },
    { name: 'weekly', usedPercent: 0, remainingPercent: 100, resetAt: '2026-10-22T00:00:00Z' }
  ]);
  assert.equal(result.used, 2);
  assert.equal(result.remaining, 98);
});

test('Claude exhausted quota remains a valid window and optional model windows are independent', () => {
  const result = normalizeClaude({
    five_hour: { utilization: 100 },
    seven_day_opus: { utilization: 12.5 },
    seven_day_sonnet: { utilization: '30.25', resets_at: 'invalid' }
  });
  assert.equal(result.limit, 100);
  assert.equal(result.remaining, 0);
  assert.deepEqual(result.periods.map(p => [p.name, p.usedPercent, p.resetAt]), [
    ['5h', 100, null], ['Opus周额度', 12.5, null], ['Sonnet周额度', 30.25, null]
  ]);
});

test('Claude missing or malformed quota does not fabricate unused quota or resets', () => {
  for (const payload of [null, {}, { five_hour: null }, { five_hour: false },
    { five_hour: { utilization: null } }, { five_hour: { utilization: '' } },
    { five_hour: { utilization: false } }, { five_hour: { utilization: -1 } },
    { seven_day: { utilization: 'invalid' } }]) {
    const result = normalizeClaude(payload);
    assert.deepEqual(result.periods, []);
    assert.equal(result.limit, null);
    assert.equal(result.used, null);
    assert.equal(result.remaining, null);
  }
});

test('browser Claude normalization matches parser and model weekly windows have weekly rank', () => {
  const html = fs.readFileSync(require.resolve('../index.html'), 'utf8');
  const firstNumberCode = html.match(/^function firstNumber\(value,keys\).*$/m)[0];
  const claudeCode = html.match(/^function normalizeClaude\(payload\).*$/m)[0];
  const rankCode = html.match(/^function periodRank\(name\).*$/m)[0];
  const context = vm.createContext({ now: () => 'fixture' });
  vm.runInContext(firstNumberCode + '\n' + claudeCode + '\n' + rankCode, context);
  for (const payload of [{}, { five_hour: { utilization: 2 }, seven_day: { utilization: 10 } },
    { five_hour: null, seven_day_sonnet: { utilization: '5', resets_at: '2026-10-22T00:00:00Z' } },
    { five_hour: { utilization: true }, seven_day: { utilization: 100 } }]) {
    const expected = normalizeClaude(payload);
    const actual = JSON.parse(JSON.stringify(context.normalizeClaude(payload)));
    delete expected.updatedAt;
    delete actual.updatedAt;
    assert.deepEqual(actual, expected);
  }
  assert.equal(context.periodRank('Opus周额度'), 2);
  assert.equal(context.periodRank('OAuth应用周额度'), 2);
});

test('normalizes Codex reset credit count', () => {
  const result = normalizeCodexCredits({
    available_count: 4,
    credits: [
      { status: 'available', expires_at: '2026-07-31T20:32:32.581848Z' },
      { status: 'available', expires_at: '2026-07-27T00:09:42.875222Z' },
      { status: 'redeemed', expires_at: '2026-07-20T00:00:00Z' }
    ]
  });
  assert.equal(result.availableCount, 4);
  assert.equal(result.credits.length, 3);
  assert.equal(result.nextExpiresAt, '2026-07-27T00:09:42.875222Z');
});

test('normalizes Codex usage windows and seconds timestamps', () => {
  const result = normalizeCodexUsage({
    rate_limit: {
      primary_window: {
        used_percent: 55,
        limit_window_seconds: 604800,
        reset_after_seconds: 472615,
        reset_at: 1784498403
      },
      secondary_window: null
    },
    rate_limit_reset_credits: { available_count: 4 }
  });
  assert.equal(result.windows[0].name, 'weekly');
  assert.equal(result.windows[0].usedPercent, 55);
  assert.equal(result.windows[0].resetAt, 1784498403000);
  assert.equal(result.windows[1].available, false);
  assert.equal(result.resetCards, 4);
});

test('normalizes NewAPI Codex usage and reset cards together', () => {
  const result = normalizeCodexNewApi({
    rate_limit: {
      primary_window: { used_percent: 12, limit_window_seconds: 604800, reset_at: 1784498403 }
    },
    rate_limit_reset_credits: { available_count: 2 },
    credits: [{ status: 'available', expires_at: '2026-07-20T00:00:00Z' }]
  });
  assert.equal(result.usage.windows[0].usedPercent, 12);
  assert.equal(result.usage.resetCards, 2);
  assert.equal(result.credits.nextExpiresAt, '2026-07-20T00:00:00Z');
});

test('normalizes Codex reset credits and reset time', () => {
  assert.deepEqual(normalizeCodex({ remaining: 3, reset_at: '2026-07-15T00:00:00Z' }), {
    remaining: 3,
    resetAt: '2026-07-15T00:00:00Z',
    windows: []
  });
});

test('normalizes Codex five-hour and weekly quota windows', () => {
  const result = normalizeCodex({ model_remains: [{
    model_name: 'codex',
    start_time: 1784012400000,
    end_time: 1784030400000,
    current_interval_used_percent: '44%',
    current_interval_total_percent: '100%',
    weekly_start_time: 1783872000000,
    weekly_end_time: 1784476800000,
    current_weekly_used_percent: '12%',
    current_weekly_total_percent: '100%'
  }] });
  assert.equal(result.windows[0].interval.usedPercent, 44);
  assert.equal(result.windows[0].weekly.usedPercent, 12);
  assert.equal(result.windows[0].weekly.resetAt, 1784476800000);
});

test('normalizes MiniMax remaining percentage', () => {
  assert.deepEqual(normalizeMiniMax({ data: { remains_percent: 72 } }), {
    limit: 100,
    used: 28,
    remaining: 72,
    unit: '%',
    windows: []
  });
});

test('normalizes MiniMax interval and weekly quota windows', () => {
  const result = normalizeMiniMax({ model_remains: [{
    model_name: 'MiniMax-M2',
    current_interval_used_percent: '44%',
    current_interval_total_percent: '100%',
    end_time: 1784030400000,
    weekly_start_time: 1783872000000,
    weekly_end_time: 1784476800000,
    current_weekly_used_percent: '0%',
    current_weekly_total_percent: '100%'
  }] });
  assert.equal(result.windows[0].interval.usedPercent, 44);
  assert.equal(result.windows[0].interval.remainingPercent, 56);
  assert.equal(result.windows[0].weekly.resetAt, 1784476800000);
  assert.equal(result.windows[0].weekly.available, true);
});

test('marks MiniMax weekly window unavailable when the provider reports no active weekly cap', () => {
  const result = normalizeMiniMax({ model_remains: [{
    model_name: 'general',
    current_interval_used_percent: '0%',
    current_interval_total_percent: '100%',
    current_interval_status: 1,
    start_time: 1789851600000,
    end_time: 1789869600000,
    weekly_start_time: 1789315200000,
    weekly_end_time: 1789920000000,
    current_weekly_used_percent: '0%',
    current_weekly_total_percent: '100%',
    current_weekly_status: 3
  }] });
  assert.equal(result.windows[0].weekly.available, false);
  assert.equal(result.windows[0].interval.usedPercent, 0);
});

test('marks MiniMax weekly window unavailable when the weekly total is missing or zero', () => {
  const missing = normalizeMiniMax({ model_remains: [{
    model_name: 'general',
    current_interval_used_percent: '12%',
    current_interval_total_percent: '100%'
  }] });
  assert.equal(missing.windows[0].weekly.available, false);
  const zero = normalizeMiniMax({ model_remains: [{
    model_name: 'general',
    current_interval_used_percent: '12%',
    current_weekly_used_percent: '5%',
    current_weekly_total_percent: '0%'
  }] });
  assert.equal(zero.windows[0].weekly.available, false);
});

test('uses MiniMax five-hour window for the headline usage when available', () => {
  const result = normalizeMiniMax({
    remains_percent: 0,
    model_remains: [{
      model_name: 'MiniMax-M2',
      current_interval_used_percent: '0%',
      current_interval_total_percent: '100%',
      end_time: 1784030400000
    }]
  });
  assert.equal(result.used, 0);
  assert.equal(result.remaining, 100);
});

test('normalizes Volcengine plan usage from used and total fields', () => {
  assert.deepEqual(normalizeVolcengine({ data: { total: 1000, used: 245 } }), {
    limit: 1000,
    used: 245,
    remaining: 755,
    unit: '次',
    periods: [],
    details: []
  });
});

test('normalizes Volcengine session weekly and monthly quota usage', () => {
  const result = normalizeVolcengine({ Result: { QuotaUsage: [
    { Level: 'session', Percent: 0, ResetTimestamp: -1 },
    { Level: 'weekly', Percent: 21.055637, ResetTimestamp: 1784476800 },
    { Level: 'monthly', Percent: 92.895395, ResetTimestamp: 1784217599 }
  ] } });
  assert.deepEqual(result.periods.map(period => period.name), ['session', 'weekly', 'monthly']);
  assert.equal(result.periods[1].usedPercent, 21.055637);
  assert.equal(result.periods[2].resetAt, 1784217599000);
});

test('normalizes Volcengine AgentPlan AFP quota usage', () => {
  const result = normalizeVolcengine({ Result: {
    AFPFiveHour: { Quota: 2000, Used: 561.7224, ResetTime: 1784038641000 },
    AFPWeekly: { Quota: 7000, Used: 1674.8421, ResetTime: 1784476800000 },
    AFPMonthly: { Quota: 20000, Used: 11620.4873, ResetTime: 1784217599000 }
  } });
  assert.deepEqual(result.periods.map(period => period.name), ['5h', 'weekly', 'monthly']);
  assert.ok(Math.abs(result.periods[0].usedPercent - 28.08612) < 0.000001);
  assert.ok(Math.abs(result.periods[1].usedPercent - 23.926315714285714) < 0.000001);
  assert.ok(Math.abs(result.periods[2].usedPercent - 58.1024365) < 0.000001);
  assert.equal(result.periods[2].quota, 20000);
  assert.equal(result.periods[2].used, 11620.4873);
  assert.equal(result.periods[1].resetAt, 1784476800000);
});

test('normalizes Kimi Code subscription usage periods', () => {
  const result = normalizeKimi({
    ratelimitCode5h: { ratio: 0.0002, enabled: true, resetTime: '2026-07-17T09:44:50.542928506Z' },
    ratelimitCode7d: { ratio: 0.0001, enabled: true, resetTime: '2026-07-24T04:44:49.542928506Z' },
    subscriptionBalance: { amountUsedRatio: 0.0933, kimiCodeUsedRatio: 0.0795, expireTime: '2026-08-17T04:44:51Z' }
  });
  assert.deepEqual(result.periods.map(period => period.name), ['5h', '7d', '订阅']);
  assert.ok(Math.abs(result.periods[0].usedPercent - 0.02) < 0.000001);
  assert.equal(result.periods[0].resetAt, '2026-07-17T09:44:50.542928506Z');
  assert.ok(Math.abs(result.periods[1].usedPercent - 0.01) < 0.000001);
  assert.ok(Math.abs(result.periods[2].usedPercent - 9.33) < 0.000001);
  assert.equal(result.periods[2].resetAt, '2026-08-17T04:44:51Z');
});

test('normalizes LongCat token pack usage periods', () => {
  const result = normalizeLongCat({
    code: 0,
    msg: 'success',
    data: {
      currentLot: {
        source: 'FREE_PACK',
        remainingToken: 3585186,
        consumedToken: 6414814,
        totalToken: 10000000,
        consumedRatio: 0.6414814,
        remainSeconds: 1620531,
        expireTime: '2026-08-05 07:54:57',
        status: 'ACTIVE'
      },
      otherLots: [
        {
          source: 'PACK_99',
          remainingToken: 50000000,
          consumedToken: 0,
          totalToken: 50000000,
          consumedRatio: 0.0,
          remainSeconds: 1620555,
          expireTime: '2026-08-05 07:55:21',
          status: 'ACTIVE'
        }
      ]
    }
  });
  assert.deepEqual(result.periods.map(period => period.name), ['免费额度', '付费额度']);
  assert.ok(Math.abs(result.periods[0].usedPercent - 64.14814) < 0.000001);
  assert.equal(result.periods[0].remainingPercent, 35.85186);
  assert.equal(result.periods[0].expireTime, '2026-08-05 07:54:57');
  assert.equal(result.periods[1].usedPercent, 0);
  assert.equal(result.periods[1].expireTime, '2026-08-05 07:55:21');
  assert.equal(result.used, 64.14814);
  assert.equal(result.limit, 100);
  assert.equal(result.unit, '%');
});

test('normalizes Qianwen AI TokenPlan usage periods', () => {
  const result = normalizeQianwen({
    code: '200',
    data: {
      DataV2: {
        ret: ['SUCCESS::接口调用成功'],
        data: {
          msg: 'Success.',
          code: 'SUCCESS',
          data: {
            per5HourPercentage: 0.000046514285714285715,
            per1WeekResetTime: 1785069600000,
            per5HourResetTime: 1784482800000,
            per1WeekPercentage: 0.000013024
          },
          requestId: '9a173805',
          success: true
        }
      },
      success: true,
      httpStatus: 200
    },
    httpStatusCode: '200',
    successResponse: true
  });
  assert.deepEqual(result.periods.map(period => period.name), ['5h', '1w']);
  assert.ok(Math.abs(result.periods[0].usedPercent - 0.0046514285714285715) < 0.000001);
  assert.equal(result.periods[0].resetAt, 1784482800000);
  assert.ok(Math.abs(result.periods[1].usedPercent - 0.0013024) < 0.000001);
  assert.equal(result.periods[1].resetAt, 1785069600000);
  assert.equal(result.used, 0.0046514285714285715);
  assert.equal(result.limit, 100);
  assert.equal(result.unit, '%');
});

test('normalizes Qianwen AI monthly-only usage without a weekly limit', () => {
  const result = normalizeQianwen({
    code: '200',
    data: {
      DataV2: {
        ret: ['SUCCESS::接口调用成功'],
        data: {
          msg: 'Success.',
          code: 'SUCCESS',
          data: {
            per1MonthPercentage: 0.012131574086956523,
            per1MonthResetTime: 1792080000000
          },
          requestId: '5b3d52fb',
          success: true
        }
      },
      success: true,
      httpStatus: 200
    },
    httpStatusCode: '200',
    successResponse: true
  });
  assert.deepEqual(result.periods.map(period => period.name), ['monthly']);
  assert.ok(Math.abs(result.periods[0].usedPercent - 1.2131574086956523) < 0.000001);
  assert.ok(Math.abs(result.periods[0].remainingPercent - 98.78684259130435) < 0.000001);
  assert.equal(result.periods[0].resetAt, 1792080000000);
  assert.ok(Math.abs(result.used - 1.2131574086956523) < 0.000001);
});

test('normalizes an empty Qianwen AI response without inventing periods', () => {
  const empty = normalizeQianwen({ code: '200', data: { DataV2: { data: { data: {} } } } });
  assert.deepEqual(empty.periods, []);
  assert.equal(empty.used, 0);
  const nullish = normalizeQianwen({
    data: { DataV2: { data: { data: { per5HourPercentage: null, per1WeekPercentage: null, per1MonthPercentage: 0.5, per1MonthResetTime: null } } } }
  });
  assert.deepEqual(nullish.periods.map(period => period.name), ['monthly']);
  assert.equal(nullish.periods[0].resetAt, null);
});

test('normalizes Zhipu CodingPlan token and time limits', () => {
  const result = normalizeZhipu({
    data: {
      limits: [
        { type: 'TIME_LIMIT', percentage: '8.2%' },
        { type: 'TOKENS_LIMIT', unit: 6, number: 1, percentage: 45, nextResetTime: 1787607163997 },
        { type: 'TOKENS_LIMIT', unit: 3, number: 5, percentage: 12.5, nextResetTime: 1787176502893 },
        { type: 'UNKNOWN_LIMIT', percentage: 99 }
      ]
    }
  });
  assert.deepEqual(result.periods.map(period => period.name), ['5h', 'weekly', 'time']);
  assert.equal(result.periods[0].usedPercent, 12.5);
  assert.equal(result.periods[0].remainingPercent, 87.5);
  assert.equal(result.periods[0].resetAt, 1787176502893);
  assert.equal(result.periods[1].usedPercent, 45);
  assert.equal(result.periods[1].resetAt, 1787607163997);
  assert.equal(result.periods[2].usedPercent, 8.2);
  assert.equal(result.used, 45);
  assert.equal(result.remaining, 55);
  assert.equal(result.limit, 100);
  assert.equal(result.unit, '%');
});

test('orders Zhipu token windows by reset time when window metadata is absent', () => {
  const result = normalizeZhipu({
    data: {
      limits: [
        { type: 'TOKENS_LIMIT', percentage: 41, nextResetTime: 1787607163997 },
        { type: 'TOKENS_LIMIT', percentage: 9, nextResetTime: 1787176502893 }
      ]
    }
  });
  assert.deepEqual(result.periods.map(period => period.name), ['5h', 'weekly']);
  assert.equal(result.periods[0].usedPercent, 9);
  assert.equal(result.periods[1].usedPercent, 41);
});

test('normalizes an empty Zhipu CodingPlan response', () => {
  const result = normalizeZhipu({ data: { limits: [] } });
  assert.deepEqual(result.periods, []);
  assert.equal(result.used, 0);
  assert.equal(result.remaining, 100);
});

test('normalizes Google AI Gemini Models five-hour and weekly quota usage', () => {
  const { normalizeGoogleAi } = require('../parser.js');
  const result = normalizeGoogleAi({
    groups: [{
      displayName: 'Gemini Models',
      buckets: [
        { bucketId: 'gemini-weekly', window: 'weekly', remainingFraction: 0.99498266 },
        { bucketId: 'gemini-5h', window: '5h', remainingFraction: 1 }
      ]
    }]
  });
  assert.equal(result.periods.length, 2);
  assert.deepEqual(result.periods.map(period => period.name), ['5h', 'weekly']);
  assert.equal(result.periods[0].usedPercent, 0);
  assert.ok(Math.abs(result.periods[1].usedPercent - 0.501734) < 0.000001);
  assert.ok(Math.abs(result.used - 0.501734) < 0.000001);
  assert.equal(result.limit, 100);
  assert.equal(result.unit, '%');
});

test('normalizes Google AI without Gemini Models group as empty periods', () => {
  const { normalizeGoogleAi } = require('../parser.js');
  const result = normalizeGoogleAi({ groups: [{ displayName: 'Claude and GPT models', buckets: [] }] });
  assert.equal(result.periods.length, 0);
  assert.equal(result.used, null);
  assert.equal(result.limit, null);
  assert.equal(result.remaining, null);
});

test('Google AI summary takes precedence over per-model quota', () => {
  const result = normalizeGoogleAi({
    groups: [{ displayName: 'Gemini Models', buckets: [
      { window: 'weekly', remainingFraction: 0.4 },
      { window: '5h', remainingFraction: 0.8 },
      { window: '5h', remainingFraction: 0.9 }
    ] }],
    models: { 'gemini-3.8-flash': { quotaInfo: { remainingFraction: 0.99 } } }
  });
  assert.deepEqual(result.periods.map(p => [p.name, p.remainingPercent]), [['5h', 80], ['weekly', 40]]);
  assert.equal(result.remaining, 40);
  assert.equal(result.modelId, undefined);
});

test('Google AI model fallback prefers exact 3.8 Flash rather than the largest quota', () => {
  const result = normalizeGoogleAi({ groups: [{ displayName: 'Claude and GPT models', buckets: [] }], buckets: [
    { modelId: 'gemini-2.5-pro', remainingFraction: 1 },
    { modelId: 'gemini-3.8-flash-tiered', remainingFraction: 0.99 },
    { modelId: 'claude-sonnet-4-6', remainingFraction: 1 },
    { modelId: 'gemini-3.8-flash', remainingFraction: 0.2, resetTime: '2026-10-23T01:00:00Z' }
  ] });
  assert.equal(result.modelId, 'gemini-3.8-flash');
  assert.equal(result.quotaSource, 'model');
  assert.equal(result.remaining, 20);
  assert.equal(result.used, 80);
  assert.deepEqual(result.periods, [{ name: 'gemini-3.8-flash', usedPercent: 80,
    remainingPercent: 20, resetAt: '2026-10-23T01:00:00Z' }]);
});

test('Google AI accepts the tiered alias from quotaInfo without inventing a period', () => {
  const result = normalizeGoogleAi({ data: { models: {
    'gemini-3.8-flash-high': { quotaInfo: { remainingFraction: 1 } },
    'gemini-3.8-flash-tiered': { quotaInfo: { remainingFraction: 0.9899333 } },
    'gemini-2.5-pro': { quotaInfo: { remainingFraction: 1 } }
  } } });
  assert.equal(result.modelId, 'gemini-3.8-flash-tiered');
  assert.ok(Math.abs(result.remaining - 98.99333) < 1e-8);
  assert.equal(result.periods[0].resetAt, null);
  assert.equal(result.periods.some(p => ['5h', 'weekly'].includes(p.name)), false);
});

test('Google AI model fallback prefers a newer Gemini version even when its quota is exhausted', () => {
  const result = normalizeGoogleAi({ buckets: [
    { model_id: 'gemini-3-flash', remaining_fraction: 0 },
    { model_id: 'gemini-2.5-pro', remaining_fraction: 1 },
    { model_id: 'gemini-3.8-flash', remaining_fraction: null }
  ] });
  assert.equal(result.modelId, 'gemini-3-flash');
  assert.equal(result.remaining, 0);
  assert.equal(result.used, 100);
});

function currentGoogleModels() {
  return { models: {
    'gemini-3.8-flash-tiered': { quotaInfo: { remainingFraction: 0.25 } },
    'gemini-3.10-pro': { displayName: 'Gemini 3.10 Pro', quotaInfo: { remainingFraction: 0.4 } },
    'claude-sonnet-5-5-medium': { displayName: 'Claude Sonnet 5.5 (Medium)',
      quotaInfo: { remainingFraction: 0.75, resetTime: '2026-12-01T05:00:00Z' } },
    'claude-opus-5-5-high': { displayName: 'Claude Opus 5.5 (High)', quotaInfo: { remainingFraction: 0 } },
    'claude-sonnet-4-6': { displayName: 'Claude Sonnet 4.6', quotaInfo: { remainingFraction: 0.5 } },
    'gpt-oss-120b-medium': { displayName: 'GPT-OSS 120B (Medium)', quotaInfo: { remainingFraction: 1 } },
    'preview-fixture': { displayName: 'New Model Preview', quotaInfo: { remainingFraction: 0.6 } },
    'gemini-9-pro': { disabled: true, quotaInfo: { remainingFraction: 1 } },
    'gemini-8-pro': { available: false, quotaInfo: { remainingFraction: 1 } },
    'claude-internal': { isInternal: true, quotaInfo: { remainingFraction: 1 } },
    chat_fixture: { isInternal: true, quotaInfo: { remainingFraction: 1 } },
    tab_flash_lite_preview: { quotaInfo: { remainingFraction: 1 } },
    'gemini-no-quota': { quotaInfo: { resetTime: '2026-12-01T05:00:00Z' } }
  }, groups: [{ displayName: 'Gemini Models', buckets: [
    { window: '5h', remainingFraction: 0.9 }, { window: 'weekly', remainingFraction: 0.8 }
  ] }] };
}

test('Google AI lists current public models with their real names, independent usage and resets', () => {
  const result = normalizeGoogleAi(currentGoogleModels());
  assert.equal(result.modelQuotas.length, 7);
  const byId = new Map(result.modelQuotas.map(model => [model.modelId, model]));
  assert.deepEqual(byId.get('claude-sonnet-5-5-medium'), {
    modelId: 'claude-sonnet-5-5-medium', modelName: 'Claude Sonnet 5.5 (Medium)',
    usedPercent: 25, remainingPercent: 75, resetAt: '2026-12-01T05:00:00Z'
  });
  assert.equal(byId.get('claude-opus-5-5-high').usedPercent, 100);
  assert.equal(byId.get('gpt-oss-120b-medium').usedPercent, 0);
  assert.equal(byId.get('preview-fixture').modelName, 'New Model Preview');
  assert.equal(byId.get('gemini-3.8-flash-tiered').modelName, 'gemini-3.8-flash-tiered');
  assert.equal(byId.get('claude-opus-5-5-high').resetAt, null);
  assert.ok(result.modelQuotas.findIndex(m => m.modelId === 'claude-sonnet-5-5-medium')
    < result.modelQuotas.findIndex(m => m.modelId === 'claude-sonnet-4-6'));
  // Independent per-model exhaustion must not replace the Gemini summary.
  assert.ok(Math.abs(result.used - 20) < 1e-8);
  assert.deepEqual(result.periods.map(p => p.name), ['5h', 'weekly']);
});

test('Google AI selects newer numeric Gemini versions and drops models removed by the next refresh', () => {
  const payload = currentGoogleModels();
  delete payload.groups;
  const result = normalizeGoogleAi(payload);
  assert.equal(result.modelId, 'gemini-3.10-pro');
  assert.equal(result.remaining, 40);
  delete payload.models['claude-sonnet-5-5-medium'];
  assert.ok(!normalizeGoogleAi(payload).modelQuotas.some(m => m.modelId === 'claude-sonnet-5-5-medium'));
  assert.ok(result.modelQuotas.some(m => m.modelId === 'claude-sonnet-5-5-medium'));
});

test('Google AI deduplicates model readings conservatively and omits malformed quota or reset data', () => {
  const payload = currentGoogleModels();
  payload.buckets = [
    { modelId: 'gemini-3.10-pro', remainingFraction: 0.1 },
    { modelId: 'gemini-3.10-pro', remainingFraction: 0.9 },
    { modelId: 'gemini-9-pro', remainingFraction: 1 }
  ];
  payload.models['claude-invalid'] = { displayName: 'Claude Fixture', quotaInfo: { remainingFraction: true } };
  payload.models['claude-sonnet-5-5-medium'].quotaInfo.resetTime = 'invalid';
  const result = normalizeGoogleAi(payload);
  assert.equal(result.modelQuotas.length, 7);
  assert.equal(result.modelQuotas.find(m => m.modelId === 'gemini-3.10-pro').remainingPercent, 10);
  assert.equal(result.modelQuotas.find(m => m.modelId === 'claude-sonnet-5-5-medium').resetAt, null);
});

test('Google AI invalid quota and business errors never imply full remaining', () => {
  for (const remainingFraction of [null, true, false, '', ' ', 'invalid', NaN, Infinity, -0.1, 1.1]) {
    const result = normalizeGoogleAi({ buckets: [{ modelId: 'gemini-3.8-flash', remainingFraction }] });
    assert.equal(result.remaining, null);
    assert.deepEqual(result.periods, []);
  }
  for (const payload of [null, {}, { error: { message: 'fixture failure' }, buckets: [
    { modelId: 'gemini-3.8-flash', remainingFraction: 1 }
  ] }, { data: { success: false, models: { 'gemini-3.8-flash': { quotaInfo: { remainingFraction: 1 } } } } }])
    assert.equal(normalizeGoogleAi(payload).remaining, null);
});

function agronQuota(weekly = 0.6, fiveHour = 0.2, modelRemaining = 0.9) {
  return {
    models: {
      'gemini-4-agron': { displayName: 'GEMINI 4 AGRON', quotaInfo: { remainingFraction: modelRemaining } },
      'gemini-3.8-flash-tiered': { quotaInfo: { remainingFraction: 1 } }
    },
    groups: [
      { displayName: 'Gemini Models', buckets: [{ window: 'weekly', remainingFraction: 0.05 }] },
      { displayName: 'GEMINI 4 AGRON', buckets: [
        { window: '5h', remainingFraction: fiveHour },
        { window: 'weekly', remainingFraction: weekly, resetTime: '2026-11-01T00:00:00Z' }
      ] }
    ]
  };
}

function argonQuota() {
  return { models: Object.fromEntries(['high', 'medium', 'low'].map(effort => [
    `gemini-4-argon-${effort}`, { displayName: `Gemini 4 Argon (${effort})`,
      quotaInfo: { remainingFraction: 0.9, resetTime: '2026-11-01T00:00:00Z' } }
  ])), groups: [{ displayName: 'Gemini 4 Argon', buckets: [{
    bucketId: 'gemini-argon-wtu-weekly', displayName: 'Gemini 4 Argon Weekly Limit',
    window: 'weekly', remainingFraction: 0.65, resetTime: '2026-11-01T00:00:00Z'
  }] }] };
}

test('canonical Argon response selects its independent weekly quota and official display name', () => {
  const result = normalizeGoogleAi(argonQuota());
  assert.equal(result.modelId, 'gemini-4-argon-high');
  assert.equal(result.modelName, 'GEMINI 4 ARGON');
  assert.equal(result.planLabel, 'Agron');
  assert.equal(result.primaryPeriodName, 'weekly');
  assert.equal(result.remaining, 65);
  assert.equal(result.periods.length, 1);
  assert.equal(result.periods[0].label, 'GEMINI 4 ARGON · 周限额');
  assert.equal(result.periods[0].resetAt, '2026-11-01T00:00:00Z');
});

test('canonical Argon models and group are preferred to the Agron compatibility spelling', () => {
  const payload = agronQuota();
  Object.assign(payload.models, argonQuota().models);
  payload.groups.push(...argonQuota().groups);
  const result = normalizeGoogleAi(payload);
  assert.equal(result.modelId, 'gemini-4-argon-high');
  assert.equal(result.modelName, 'GEMINI 4 ARGON');
  assert.equal(result.remaining, 65);
});

test('Argon compact Code label uses the upstream spelling', () => {
  const html = fs.readFileSync(require.resolve('../index.html'), 'utf8');
  const code = html.split('\n').find(line => line.startsWith('function compactSourceSubtitle('));
  const context = vm.createContext({ SOURCES: {} });
  vm.runInContext(code, context);
  assert.equal(context.compactSourceSubtitle('googleAi', normalizeGoogleAi(argonQuota())), 'Argon');
  assert.equal(context.compactSourceSubtitle('googleAi', normalizeGoogleAi(agronQuota())), 'Agron');
});

test('Agron availability makes its weekly quota primary and puts it first in details', () => {
  const result = normalizeGoogleAi(agronQuota());
  assert.equal(result.planLabel, 'Agron');
  assert.equal(result.modelId, 'gemini-4-agron');
  assert.equal(result.modelName, 'GEMINI 4 AGRON');
  assert.equal(result.primaryPeriodName, 'weekly');
  assert.equal(result.quotaSource, 'agron');
  assert.equal(result.used, 40);
  assert.equal(result.remaining, 60);
  assert.deepEqual(result.periods.map(p => [p.name, p.remainingPercent]), [['weekly', 60], ['5h', 20], ['gemini-weekly', 5], ['gemini-model', 100]]);
  assert.equal(result.periods[0].label, 'GEMINI 4 AGRON · 周限额');
  assert.equal(result.periods[0].resetAt, '2026-11-01T00:00:00Z');
});

test('Agron can be identified by model display name or enum and zero remaining is valid', () => {
  for (const metadata of [{ displayName: 'GEMINI 4 AGRON' }, { model: 'MODEL_GEMINI_4_AGRON' }]) {
    const result = normalizeGoogleAi({ data: { models: {
      'MODEL_FIXTURE': { ...metadata, quotaInfo: { remainingFraction: 0 } },
      'gemini-3.8-flash': { quotaInfo: { remainingFraction: 1 } }
    } } });
    assert.equal(result.modelId, 'MODEL_FIXTURE');
    assert.equal(result.planLabel, 'Agron');
    assert.equal(result.remaining, 0);
    assert.equal(result.used, 100);
    assert.equal(result.periods[0].name, 'MODEL_FIXTURE');
    assert.equal(result.periods[0].resetAt, null);
    assert.equal(result.quotaSource, 'model');
  }
});

test('disabled Agron or an Agron quota without a model catalog keeps legacy Gemini selection', () => {
  for (const unavailable of [{ disabled: true }, { available: false }]) {
    const payload = agronQuota();
    Object.assign(payload.models['gemini-4-agron'], unavailable);
    const result = normalizeGoogleAi(payload);
    assert.equal(result.planLabel, undefined);
    assert.equal(result.remaining, 5);
    assert.equal(result.periods[0].name, 'weekly');
  }
  const payload = agronQuota();
  delete payload.models['gemini-4-agron'];
  assert.equal(normalizeGoogleAi(payload).planLabel, undefined);
  delete payload.groups[0];
  const legacy = normalizeGoogleAi(payload);
  assert.equal(legacy.modelId, 'gemini-3.8-flash-tiered');
  assert.equal(legacy.remaining, 100);
});

test('Agron model data never invents weekly quota or borrows Flash quota', () => {
  const result = normalizeGoogleAi(agronQuota(null, null, 0.25));
  assert.equal(result.planLabel, 'Agron');
  assert.equal(result.remaining, 25);
  assert.equal(result.quotaSource, 'model');
  assert.equal(result.periods.length, 3);
  assert.equal(result.periods[0].name, 'gemini-4-agron');
  assert.equal(result.periods[0].label, 'GEMINI 4 AGRON · 模型额度');
  assert.equal(result.periods[2].label, 'gemini-3.8-flash-tiered · 模型额度');
  assert.equal(normalizeGoogleAi(agronQuota(null, null, null)).remaining, null);
  assert.equal(normalizeGoogleAi(agronQuota(null, 0.2, null)).primaryPeriodName, '5h');
});

test('Agron summary can supply missing model quota and duplicate weekly buckets stay conservative', () => {
  const payload = agronQuota(0.6, 0.1, null);
  payload.groups[1].buckets.push({ window: 'WEEKLY', remainingFraction: 0.4 });
  const result = normalizeGoogleAi(payload);
  assert.equal(result.used, 60);
  assert.equal(result.remaining, 40);
  assert.equal(result.periods.length, 4);
  assert.equal(result.periods[0].name, 'weekly');
  assert.equal(result.periods[3].name, 'gemini-model');
  assert.equal(result.periods[0].resetAt, null);
});

test('Agron cards keep their primary quota while hidden summaries show the ordinary Gemini weekly quota', () => {
  const html = fs.readFileSync(require.resolve('../index.html'), 'utf8');
  const context = vm.createContext({ SOURCES: { googleAi: { sub: 'Gemini' } },
    progressPeriod: label => label, waitText: () => 'fixture countdown', state: {},
    requestDefinitions: { acc_fixture: { source: 'googleAi' } } });
  const names = ['pct', 'periodRank', 'quotaCandidates', 'periodDisplayName', 'longestPeriodInfo',
    'compactSourceSubtitle', 'googleAiRows', 'escapeHtml', 'longestPeriodText'];
  const code = names.map(name => html.split('\n').find(line => line.startsWith('function ' + name + '('))).join('\n');
  const labels = html.split('\n').find(line => line.startsWith('const PERIOD_LABELS='));
  vm.runInContext(labels + '\n' + code, context);
  const result = normalizeGoogleAi(agronQuota(0.6, 0.1));
  context.state.acc_fixture = result;
  assert.equal(context.pct(result), 40);
  assert.equal(context.longestPeriodInfo(result).used, 40);
  assert.equal(context.compactSourceSubtitle('googleAi', result), 'Agron');
  assert.equal(context.compactSourceSubtitle('googleAi', {}), 'Gemini');
  assert.ok(context.googleAiRows(result).startsWith('GEMINI 4 AGRON · 周限额'));
  assert.ok(context.longestPeriodText('acc_fixture').includes('周额度已用'));
  assert.ok(context.longestPeriodText('acc_fixture').includes('95.00%'));
  assert.ok(context.longestPeriodText('acc_fixture').includes('Gemini 通用模型'));
});

test('browser Google AI normalization matches parser for both response shapes', () => {
  const html = fs.readFileSync(require.resolve('../index.html'), 'utf8');
  const googleCode = html.slice(html.indexOf('function normalizeGoogleAi('), html.indexOf('\nfunction normalizeClaude('));
  const unwrapCode = html.match(/^function unwrap\(value\).*$/m)[0];
  const context = vm.createContext({ now: () => 'fixture' });
  vm.runInContext(unwrapCode + '\n' + googleCode, context);
  for (const payload of [{}, { groups: [{ displayName: 'Gemini Models', buckets: [
    { window: '5h', remainingFraction: 0.3 }, { window: 'weekly', remainingFraction: 0.8 }
  ] }] }, { buckets: [
    { modelId: 'gemini-3.8-flash-tiered', remainingFraction: 0.9899333 },
    { modelId: 'gemini-3.8-flash', remainingFraction: 0.1 }
  ] }, { data: { models: { 'gemini-3.8-flash-tiered': { quotaInfo: { remainingFraction: 0, resetTime: '2026-10-23T01:00:00Z' } } } } },
    { buckets: [{ modelId: 'gemini-3.8-flash', remainingFraction: true }] },
    agronQuota(), agronQuota(null, null, 0), agronQuota(null, null, null),
    { data: agronQuota(0.4, null, null) }, argonQuota(), { data: argonQuota() },
    { ...argonQuota(), models: { ...argonQuota().models,
      'gemini-3.8-flash-tiered': { quotaInfo: { remainingFraction: 0.5 } } } },
    currentGoogleModels(), { data: currentGoogleModels() },
    { models: { 'gemini-4-hydrogen-high': { quotaInfo: { remainingFraction: 1 } } },
      groups: [{ displayName: 'Gemini Models', buckets: [{ window: 'weekly', remainingFraction: 0.9897 }] }] },
    { models: { 'gemini-4-hydrogen-high': { quotaInfo: { remainingFraction: 1 } } },
      groups: [{ displayName: 'Gemini Models', buckets: [
        { window: '5h', remainingFraction: 0.9 }, { window: 'weekly', remainingFraction: 0.97 }
      ] }] },
    { ...argonQuota(), groups: [...argonQuota().groups, { displayName: 'Gemini Models', buckets: [
      { window: '5h', remainingFraction: 0.2 }, { window: 'weekly', remainingFraction: 0.8 }
    ] }] }]) {
    const expected = normalizeGoogleAi(payload);
    const actual = JSON.parse(JSON.stringify(context.normalizeGoogleAi(payload)));
    delete expected.updatedAt;
    delete actual.updatedAt;
    assert.deepEqual(actual, expected);
  }
});

function browserFunctions(names) {
  const html = fs.readFileSync(require.resolve('../index.html'), 'utf8');
  const declarations = [...html.matchAll(/^(?:async )?function (\w+)\(/gm)];
  return names.map(name => {
    const index = declarations.findIndex(match => match[1] === name);
    assert.notEqual(index, -1, `missing browser function ${name}`);
    return html.slice(declarations[index].index, declarations[index + 1]?.index);
  }).join('\n');
}

function hiddenPanelContext(requestDefinitions, state) {
  const nodes = new Map();
  const node = selector => {
    if (!nodes.has(selector)) nodes.set(selector, { innerHTML: '', value: '',
      classList: { add() {}, remove() {} } });
    return nodes.get(selector);
  };
  const writes = [];
  const hiddenIds = new Set(Object.keys(requestDefinitions));
  const context = vm.createContext({ requestDefinitions, state, hiddenIds, locked: false,
    SOURCES: { googleAi: { name: 'Google AI', sub: 'Gemini' }, kimi: { name: 'Kimi', sub: 'Code' } },
    $: node, waitText: reset => reset || '暂无重置时间',
    saveHidden: () => writes.push([...hiddenIds]) });
  const names = ['accountLabel', 'accountDisplayName', 'compactSourceSubtitle', 'longestPeriodText',
    'longestPeriodInfo', 'quotaCandidates', 'periodRank', 'periodDisplayName', 'escapeHtml',
    'groupHiddenByChannel', 'showAccount'];
  const html = fs.readFileSync(require.resolve('../index.html'), 'utf8');
  const panel = html.match(/^function renderHiddenPanel\([\s\S]*?^\}/m)[0];
  vm.runInContext(browserFunctions(names) + '\n' + panel, context);
  context.render = () => {
    const all = Object.entries(requestDefinitions);
    context.renderHiddenPanel(all, all.filter(([id]) => hiddenIds.has(id)));
  };
  context.render();
  return { context, node, writes };
}

test('hidden Google rows show Gemini weekly quota with progress bars for both Argon and regular accounts', () => {
  const payload = argonQuota();
  payload.groups[0].buckets[0].remainingFraction = 0;
  payload.groups.push({ displayName: 'Gemini Models', buckets: [
    { window: 'weekly', remainingFraction: 0.75, resetTime: '2026-12-03T00:00:00Z' }
  ] });
  const accounts = {
    acc_plain: { source: 'googleAi', label: '普通示例' },
    acc_argon: { source: 'googleAi', label: 'Argon 示例' },
    acc_other: { source: 'kimi', label: '其他平台示例' }
  };
  const state = { acc_plain: normalizeGoogleAi(currentGoogleModels()),
    acc_argon: normalizeGoogleAi(payload),
    acc_other: { periods: [{ name: 'weekly', usedPercent: 42 }] } };
  const before = JSON.stringify({ accounts, state });
  const { context, node, writes } = hiddenPanelContext(accounts, state);
  const rows = node('#hiddenList').innerHTML;
  assert.equal((rows.match(/class="hidden-row"/g) || []).length, 3);
  assert.ok(rows.indexOf('Google AI · Argon 示例') < rows.indexOf('Google AI · 普通示例'));
  assert.ok(rows.indexOf('Google AI · 普通示例') < rows.indexOf('Kimi · 其他平台示例'));
  assert.ok(rows.includes('Google AI · 普通示例'));
  assert.ok(rows.includes('>Gemini（Pro）<'));
  assert.ok(rows.includes('20.00%'));
  const plainWidth = rows.match(/Google AI · 普通示例[\s\S]*?<span class="lp-bar"><span class="fill good" style="width:([^"]+)%"><\/span><\/span>/);
  assert.ok(plainWidth && Math.abs(Number(plainWidth[1]) - 20) < 1e-6);
  assert.ok(rows.includes('周额度已用'));
  assert.ok(rows.includes('25.00%'));
  assert.ok(rows.includes('style="width:25%"'));
  assert.ok(rows.includes('data-reset-wait="2026-12-03T00:00:00Z"'));
  assert.ok(rows.includes('Gemini 通用模型 · 周额度已使用'));
  assert.ok(!rows.includes('100.00%'));
  assert.ok(rows.includes('42.00%'));
  assert.ok(node('#hiddenSelect').innerHTML.includes('value="acc_plain">Google AI · 普通示例（已隐藏）'));
  assert.equal(JSON.stringify({ accounts, state }), before);
  assert.equal(state.acc_argon.used, 100);
  assert.deepEqual(writes, []);

  node('#hiddenSelect').value = 'acc_plain';
  context.showAccount(node('#hiddenSelect').value);
  assert.deepEqual(writes, [['acc_argon', 'acc_other']]);
  assert.equal((node('#hiddenList').innerHTML.match(/class="hidden-row"/g) || []).length, 2);
  assert.ok(!node('#hiddenList').innerHTML.includes('普通示例'));
  assert.ok(node('#hiddenSelect').innerHTML.includes('value="acc_plain">Google AI · 普通示例</option>'));
  assert.equal(JSON.stringify({ accounts, state }), before);
});

test('hidden Google accounts without Argon show weekly progress bar or unavailable state and remain restorable', () => {
  const accounts = { acc_plain: { source: 'googleAi', label: '普通示例' } };
  const highUsage = normalizeGoogleAi({ groups: [{ displayName: 'Gemini Models', buckets: [
    { window: '5h', remainingFraction: 0.9 },
    { window: 'weekly', remainingFraction: 0.1, resetTime: '2026-12-04T00:00:00Z' }
  ] }] });
  {
    const { node, context, writes } = hiddenPanelContext(accounts, { acc_plain: highUsage });
    const rows = node('#hiddenList').innerHTML;
    assert.equal((rows.match(/class="hidden-row"/g) || []).length, 1);
    assert.ok(rows.includes('周额度已用'));
    assert.ok(rows.includes('90.00%'));
    assert.ok(rows.includes('class="fill "'));
    assert.ok(rows.includes('style="width:90%"'));
    assert.ok(rows.includes('data-reset-wait="2026-12-04T00:00:00Z"'));
    assert.ok(rows.includes('showAccount(\'acc_plain\')'));
    context.showAccount('acc_plain');
    assert.deepEqual(writes, [[]]);
    assert.ok(node('#hiddenList').innerHTML.includes('当前没有被隐藏的账号'));
  }
  const unavailableCases = [
    {},
    { acc_plain: normalizeGoogleAi({ groups: [{ displayName: 'Gemini Models', buckets: [{ window: '5h', remainingFraction: 0.25 }] }] }) },
    { acc_plain: normalizeGoogleAi({ buckets: [{ modelId: 'gemini-3.8-flash', remainingFraction: 0.25 }] }) },
    { acc_plain: { periods: [null, { name: 'weekly', usedPercent: null }] } },
    { acc_plain: { periods: [{ name: 'weekly', usedPercent: NaN }] } },
    { acc_plain: { periods: [{ name: 'weekly', usedPercent: 10, available: false }] } }
  ];
  for (const state of unavailableCases) {
    const { node, context, writes } = hiddenPanelContext(accounts, state);
    const rows = node('#hiddenList').innerHTML;
    assert.equal((rows.match(/class="hidden-row"/g) || []).length, 1);
    assert.ok(rows.includes('Google AI · 普通示例'));
    assert.ok(rows.includes('暂无周额度数据'));
    assert.ok(rows.includes('<span class="lp-bar"></span>'));
    assert.ok(rows.includes('data-reset-wait=""'));
    assert.ok(!rows.includes('%'));
    assert.ok(node('#hiddenSelect').innerHTML.includes('acc_plain'));
    context.showAccount('acc_plain');
    assert.deepEqual(writes, [[]]);
    assert.ok(node('#hiddenList').innerHTML.includes('当前没有被隐藏的账号'));
  }
});

test('hidden Argon quota never borrows Argon or model usage when the Gemini weekly bucket is absent', () => {
  const accounts = { acc_argon: { source: 'googleAi', label: 'Argon 示例' } };
  for (const invalid of [null, { name: 'gemini-weekly', usedPercent: null },
    { name: 'gemini-weekly', usedPercent: NaN },
    { name: 'gemini-weekly', usedPercent: 10, available: false }]) {
    const data = normalizeGoogleAi(argonQuota());
    if (invalid) data.periods.push(invalid);
    const { node } = hiddenPanelContext(accounts, { acc_argon: data });
    const rows = node('#hiddenList').innerHTML;
    assert.ok(rows.includes('暂无周额度数据'));
    assert.ok(rows.includes('data-reset-wait=""'));
    assert.ok(!rows.includes('%'));
  }
  const payload = argonQuota();
  payload.groups.push({ displayName: 'Gemini Models', buckets: [
    { window: 'weekly', remainingFraction: 0 }
  ] });
  const { node } = hiddenPanelContext(accounts, { acc_argon: normalizeGoogleAi(payload) });
  assert.ok(node('#hiddenList').innerHTML.includes('100.00%'));
  assert.ok(node('#hiddenList').innerHTML.includes('暂无重置时间'));
});

test('hidden Google accounts sort Argon entries before non-Argon entries while preserving channel and intra-group card order', () => {
  const accounts = {
    acc_plain_1: { source: 'googleAi', label: '普通一号' },
    acc_kimi_1: { source: 'kimi', label: 'Kimi一号' },
    acc_argon_1: { source: 'googleAi', label: 'Argon一号' },
    acc_plain_2: { source: 'googleAi', label: '普通二号' },
    acc_agron_2: { source: 'googleAi', label: 'Agron二号' },
    acc_unloaded: { source: 'googleAi', label: '未加载号' },
    acc_kimi_2: { source: 'kimi', label: 'Kimi二号' }
  };
  const state = {
    acc_plain_1: normalizeGoogleAi(currentGoogleModels()),
    acc_kimi_1: { periods: [{ name: 'weekly', usedPercent: 10 }] },
    acc_argon_1: normalizeGoogleAi(argonQuota()),
    acc_plain_2: normalizeGoogleAi(currentGoogleModels()),
    acc_agron_2: normalizeGoogleAi(agronQuota()),
    acc_kimi_2: { periods: [{ name: 'weekly', usedPercent: 20 }] }
  };
  const { node } = hiddenPanelContext(accounts, state);
  const rows = node('#hiddenList').innerHTML;
  const labels = [...rows.matchAll(/<span class="name">([^<]+)<\/span>/g)].map(match => match[1]);
  assert.deepEqual(labels, [
    'Google AI · Argon一号',
    'Google AI · Agron二号',
    'Google AI · 普通一号',
    'Google AI · 普通二号',
    'Google AI · 未加载号',
    'Kimi · Kimi一号',
    'Kimi · Kimi二号'
  ]);
  const selectLabels = [...node('#hiddenSelect').innerHTML.matchAll(/<option value="[^"]+">([^<]+)<\/option>/g)].map(match => match[1]);
  assert.deepEqual(selectLabels, [
    'Google AI · 普通一号（已隐藏）',
    'Kimi · Kimi一号（已隐藏）',
    'Google AI · Argon一号（已隐藏）',
    'Google AI · 普通二号（已隐藏）',
    'Google AI · Agron二号（已隐藏）',
    'Google AI · 未加载号（已隐藏）',
    'Kimi · Kimi二号（已隐藏）'
  ]);
});

test('Argon details retain independent Gemini five-hour and weekly windows', () => {
  const payload = argonQuota();
  payload.groups.push({ displayName: 'Gemini Models', buckets: [
    { window: '5h', remainingFraction: 0.1, resetTime: '2026-11-01T05:00:00Z' },
    { window: 'weekly', remainingFraction: 0, resetTime: '2026-11-06T00:00:00Z' }
  ] });
  const result = normalizeGoogleAi(payload);
  assert.deepEqual(result.periods.map(p => [p.name, p.remainingPercent]), [
    ['weekly', 65], ['gemini-5h', 10], ['gemini-weekly', 0]
  ]);
  assert.equal(result.used, 35);
  assert.equal(result.primaryPeriodName, 'weekly');
  assert.equal(result.periods[1].resetAt, '2026-11-01T05:00:00Z');
  assert.equal(result.periods[2].resetAt, '2026-11-06T00:00:00Z');
  const context = vm.createContext({ progressPeriod: label => `${label}\n` });
  vm.runInContext(browserFunctions(['googleAiRows', 'escapeHtml']), context);
  const rows = context.googleAiRows(result);
  assert.ok(rows.startsWith('GEMINI 4 ARGON · 周限额'));
  assert.ok(rows.includes('Gemini · 5小时'));
  assert.ok(rows.includes('Gemini · 周额度'));
  assert.ok(!rows.includes('接口未返回'));
});

test('Google AI rows show only returned quota without placeholder windows', () => {
  const context = vm.createContext({ progressPeriod: label => `${label}\n` });
  vm.runInContext(browserFunctions(['googleAiRows', 'escapeHtml']), context);
  const model = normalizeGoogleAi({ models: {
    'gemini-3.8-flash': { quotaInfo: { remainingFraction: 0.75 } }
  } });
  const rows = context.googleAiRows(model);
  assert.ok(!rows.includes('接口未返回'));
  assert.ok(!rows.includes('Gemini · 5小时'));
  assert.ok(!rows.includes('Gemini · 周额度'));
  assert.ok(rows.includes('gemini-3.8-flash'));
  assert.ok(rows.includes('模型额度 · 周期未提供'));
  const argonRows = context.googleAiRows(normalizeGoogleAi(argonQuota()));
  assert.ok(argonRows.startsWith('GEMINI 4 ARGON · 周限额\n'));
  assert.ok(argonRows.includes('当前模型用量（3）'));
  const regularRows = context.googleAiRows(normalizeGoogleAi({ groups: [{
    displayName: 'Gemini Models', buckets: [
      { window: '5h', remainingFraction: 0.25 }, { window: 'weekly', remainingFraction: 0.5 }
    ]
  }] }));
  assert.equal(regularRows, 'Gemini · 5小时\nGemini · 周额度\n');
});

test('Argon accounts also show returned Gemini 3.8 Flash model quota and Argon windows', () => {
  const payload = argonQuota();
  payload.models['gemini-3.8-flash-tiered'] = { quotaInfo: { remainingFraction: 0.97958344,
    resetTime: '2026-10-24T04:38:06Z' } };
  payload.groups[0].buckets.push({ window: '5h', remainingFraction: 0.5, resetTime: '2026-10-24T05:00:00Z' });
  payload.groups.push({ displayName: 'Claude and GPT models', buckets: [{ window: '5h', remainingFraction: 1 }] });
  const result = normalizeGoogleAi(payload);
  assert.equal(result.used, 35);
  assert.equal(result.primaryPeriodName, 'weekly');
  assert.deepEqual(result.periods.map(p => [p.name, p.label, Number(p.remainingPercent.toFixed(4))]), [
    ['weekly', 'GEMINI 4 ARGON · 周限额', 65],
    ['5h', 'GEMINI 4 ARGON · 5小时限额', 50],
    ['gemini-model', 'gemini-3.8-flash-tiered · 模型额度', 97.9583]
  ]);
  assert.equal(result.periods[2].resetAt, '2026-10-24T04:38:06Z');
  const context = vm.createContext({ progressPeriod: label => `${label}\n` });
  vm.runInContext(browserFunctions(['googleAiRows', 'escapeHtml']), context);
  const rows = context.googleAiRows(result);
  assert.ok(rows.startsWith('GEMINI 4 ARGON · 周限额\nGEMINI 4 ARGON · 5小时限额\n'));
  assert.ok(rows.includes('当前模型用量（4）'));
  assert.equal((rows.match(/title="gemini-3.8-flash-tiered"/g) || []).length, 1);
  assert.ok(rows.includes('模型额度 · 周期未提供'));
});

test('Google AI renders the current model names, usages and resets while escaping provider labels', () => {
  const payload = currentGoogleModels();
  payload.models['preview-fixture'].displayName = '<img src=x onerror=fixture>';
  const rendered = [];
  const context = vm.createContext({ progressPeriod: (label, used, reset, remaining) => {
    rendered.push({ label, used, reset, remaining });
    return label;
  } });
  vm.runInContext(browserFunctions(['googleAiRows', 'escapeHtml']), context);
  const rows = context.googleAiRows(normalizeGoogleAi(payload));
  assert.ok(rows.includes('当前模型用量（7）'));
  assert.ok(rows.includes('Claude Sonnet 5.5 (Medium)'));
  assert.ok(rows.includes('GPT-OSS 120B (Medium)'));
  assert.ok(!rows.includes('<img'));
  assert.ok(rows.includes('&lt;img'));
  assert.deepEqual(rendered.find(r => r.label === 'Claude Sonnet 5.5 (Medium)'), {
    label: 'Claude Sonnet 5.5 (Medium)', used: 25, reset: '2026-12-01T05:00:00Z', remaining: 75
  });
});

function orderingContext(fetch) {
  const writes = [], alerts = [];
  const context = vm.createContext({
    locked: false, orderSaving: false,
    accountOrder: ['visible_a', 'hidden_a', 'credits_a', 'visible_b', 'hidden_b', 'visible_c'],
    hiddenIds: new Set(['hidden_a', 'hidden_b']),
    requestDefinitions: {
      visible_a: { source: 'googleAi' }, hidden_a: { source: 'kimi' },
      credits_a: { source: 'codexNewApiCredits' }, visible_b: { source: 'claude' },
      hidden_b: { source: 'googleAi' }, visible_c: { source: 'codexNewApi' }
    }, render() {}, alert: message => alerts.push(message),
    fetch: async (url, options) => {
      assert.equal(url, '/api/order');
      const body = JSON.parse(options.body);
      writes.push(body.order);
      return fetch ? fetch() : { ok: true, json: async () => ({ ok: true, order: body.order }) };
    }
  });
  vm.runInContext(browserFunctions(['getOrderedAccounts', 'getVisibleAccounts', 'moveAccount', 'saveOrder']), context);
  return { context, writes, alerts, ids: () => Array.from(context.getVisibleAccounts(), ([id]) => id) };
}

test('one move skips hidden and merged-credit accounts and persists their positions', async () => {
  const { context, writes, ids } = orderingContext();
  await context.moveAccount('visible_a', 1);
  assert.deepEqual(ids(), ['visible_b', 'visible_a', 'visible_c']);
  assert.deepEqual(writes, [['visible_b', 'hidden_a', 'credits_a', 'visible_a', 'hidden_b', 'visible_c']]);
  context.accountOrder = writes[0]; // A page reload reads the persisted complete order.
  assert.deepEqual(ids(), ['visible_b', 'visible_a', 'visible_c']);
  await context.moveAccount('visible_a', -1);
  assert.deepEqual(ids(), ['visible_a', 'visible_b', 'visible_c']);
  assert.equal(context.orderSaving, false);
});

test('ordering boundaries, locked editing and invisible subjects do not save', async () => {
  const { context, writes } = orderingContext();
  for (const [id, direction] of [['visible_a', -1], ['visible_c', 1], ['hidden_a', 1],
    ['credits_a', 1], ['missing', 1], ['visible_b', 0], ['visible_b', 2]])
    await context.moveAccount(id, direction);
  context.locked = true;
  await context.moveAccount('visible_a', 1);
  assert.deepEqual(writes, []);
});

test('ordering blocks overlapping saves so fast clicks cannot overwrite a newer order', async () => {
  let finish;
  const { context, writes, ids } = orderingContext(() => new Promise(resolve => { finish = resolve; }));
  const pending = context.moveAccount('visible_a', 1);
  assert.equal(context.orderSaving, true);
  await context.moveAccount('visible_a', 1);
  assert.equal(writes.length, 1);
  finish({ ok: true, json: async () => ({ ok: true }) });
  await pending;
  assert.equal(context.orderSaving, false);
  assert.deepEqual(ids(), ['visible_b', 'visible_a', 'visible_c']);
});

test('failed ordering saves restore the previous order and report the failure', async () => {
  for (const fetch of [
    async () => { throw new Error('offline'); },
    async () => ({ ok: false, status: 500 }),
    async () => ({ ok: true, json: async () => ({ ok: false }) })
  ]) {
    const { context, alerts, ids } = orderingContext(fetch);
    const original = Array.from(context.accountOrder);
    await context.moveAccount('visible_a', 1);
    assert.deepEqual(Array.from(context.accountOrder), original);
    assert.deepEqual(ids(), ['visible_a', 'visible_b', 'visible_c']);
    assert.equal(context.orderSaving, false);
    assert.equal(alerts.length, 1);
    assert.match(alerts[0], /保存显示顺序失败/);
  }
});

test('classifies Google AI Starter, Trial and Pro tiers and renders tier labels', () => {
  const starter = normalizeGoogleAi({
    models: { 'gemini-4-hydrogen-high': { quotaInfo: { remainingFraction: 1 } } },
    groups: [{ displayName: 'Gemini Models', buckets: [
      { bucketId: 'gemini-weekly', window: 'weekly', remainingFraction: 0.9897 }
    ] }]
  });
  const trial = normalizeGoogleAi({
    models: { 'gemini-4-hydrogen-high': { quotaInfo: { remainingFraction: 1 } } },
    groups: [{ displayName: 'Gemini Models', buckets: [
      { bucketId: 'gemini-5h', window: '5h', remainingFraction: 0.9 },
      { bucketId: 'gemini-weekly', window: 'weekly', remainingFraction: 0.97 }
    ] }]
  });
  const pro = normalizeGoogleAi({
    models: {
      'gemini-4-hydrogen-high': { quotaInfo: { remainingFraction: 1 } },
      'gemini-4-neon-high': { quotaInfo: { remainingFraction: 1 } },
      'claude-opus-5-5-high': { quotaInfo: { remainingFraction: 1 } }
    },
    groups: [
      { displayName: 'Gemini Models', buckets: [
        { bucketId: 'gemini-5h', window: '5h', remainingFraction: 0.95 },
        { bucketId: 'gemini-weekly', window: 'weekly', remainingFraction: 0.99 }
      ] },
      { displayName: 'Claude and GPT models', buckets: [
        { bucketId: '3p-5h', window: '5h', remainingFraction: 1 },
        { bucketId: '3p-weekly', window: 'weekly', remainingFraction: 0.5 }
      ] }
    ]
  });
  assert.equal(starter.tierLabel, 'Starter');
  assert.equal(trial.tierLabel, 'Trial');
  assert.equal(pro.tierLabel, 'Pro');
  assert.equal(starter.planLabel, undefined);
  assert.equal(trial.planLabel, undefined);
  assert.equal(pro.planLabel, undefined);
  const accounts = {
    acc_starter: { source: 'googleAi', label: 'm_xu' },
    acc_trial: { source: 'googleAi', label: 'mk26' },
    acc_pro: { source: 'googleAi', label: '8911' }
  };
  const { node } = hiddenPanelContext(accounts, {
    acc_starter: starter,
    acc_trial: trial,
    acc_pro: pro
  });
  const rows = node('#hiddenList').innerHTML;
  assert.ok(rows.includes('>Gemini（Starter）<'));
  assert.ok(rows.includes('>Gemini（Trial）<'));
  assert.ok(rows.includes('>Gemini（Pro）<'));
});
