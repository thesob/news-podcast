'use strict';
// Run with: node --test   (from the proxy/ folder)
// Exercises /headlines against a stubbed global fetch: retries, timeouts and
// partial vendor failure. The timeout test takes ~17 s (two real 8 s attempts).
const test = require('node:test');
const assert = require('node:assert');

Object.assign(process.env, {
  PROXY_TOKEN: 'test-token', GUARDIAN_API_KEY: 'g-key', GNEWS_API_KEY: 'n-key',
  RECIPIENT_EMAIL: 'owner@example.com',
});
const { headlinesProxy } = require('./index');

const guardianOk = { response: { results: [{ webTitle: 'Guardian story', webUrl: 'https://g/1', fields: {} }] } };
const gnewsOk = { articles: [{ title: 'GNews story', url: 'https://n/1', source: {} }] };
const json = (status, body) => new Response(JSON.stringify(body), { status });

// Each test uses its own q, so the proxy's 15-min cache never short-circuits.
async function callHeadlines(q, routes) {
  const calls = { guardian: 0, gnews: 0 };
  globalThis.fetch = async (url, opts = {}) => {
    const vendor = String(url).includes('guardianapis') ? 'guardian' : 'gnews';
    const n = ++calls[vendor];
    return routes[vendor](n, opts.signal);
  };
  let status = 200; let body;
  const res = {
    status(s) { status = s; return this; },
    json(b) { body = b; return this; },
    set() { return this; },
  };
  await headlinesProxy(
    { path: '/headlines', query: { lang: 'en', q, token: 'test-token' }, headers: {}, get: () => undefined }, res);
  return { status, body, calls };
}

test('retries a 5xx once and returns both vendors', async () => {
  const r = await callHeadlines('retry-5xx', {
    gnews: (n) => (n === 1 ? json(503, {}) : json(200, gnewsOk)),
    guardian: () => json(200, guardianOk),
  });
  assert.strictEqual(r.status, 200);
  assert.strictEqual(r.calls.gnews, 2);
  assert.strictEqual(r.body.count, 2);
  assert.deepStrictEqual(r.body.errors, []);
});

test('does not retry a 4xx such as 429 quota', async () => {
  const r = await callHeadlines('no-retry-429', {
    gnews: () => json(429, {}),
    guardian: () => json(200, guardianOk),
  });
  assert.strictEqual(r.status, 200);
  assert.strictEqual(r.calls.gnews, 1);
  assert.deepStrictEqual(r.body.errors, ['gnews upstream error: 429']);
  assert.strictEqual(r.body.count, 1);
});

test('a hung vendor times out (twice) and the other vendor is still returned', async () => {
  const hang = (n, signal) => new Promise((_, reject) => {
    signal.addEventListener('abort', () => {
      const e = new Error('aborted'); e.name = 'AbortError'; reject(e);
    });
  });
  const started = Date.now();
  const r = await callHeadlines('hung-guardian', { gnews: () => json(200, gnewsOk), guardian: hang });
  const secs = (Date.now() - started) / 1000;
  assert.strictEqual(r.status, 200);
  assert.strictEqual(r.calls.guardian, 2);
  assert.deepStrictEqual(r.body.errors, ['guardian upstream timeout']);
  assert.strictEqual(r.body.count, 1);
  assert.ok(secs > 16 && secs < 20, `took ${secs}s`);
});

test('network errors on both vendors give a 502 without leaking API keys', async () => {
  const fail = () => { throw new TypeError('fetch failed https://x/?token=n-key&api-key=g-key'); };
  const r = await callHeadlines('both-down', { gnews: fail, guardian: fail });
  assert.strictEqual(r.status, 502);
  assert.strictEqual(r.calls.gnews, 2);
  assert.strictEqual(r.calls.guardian, 2);
  assert.ok(!/n-key|g-key/.test(JSON.stringify(r.body)), JSON.stringify(r.body));
});
