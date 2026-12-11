/**
 * headlines-proxy — a narrow Cloud Run function that sits between the daily
 * Cowork agent task and the Guardian / GNews APIs.
 *
 * The Cowork task has no secret storage of its own, and prompts/agent-prompt.md
 * lives in a public repo — so nothing sensitive can live in the prompt text.
 * This function holds the real Guardian/GNews keys and PROXY_TOKEN as Secret
 * Manager references, and the destination email as a plain env var (see
 * README.md for why the split), and exposes two routes instead:
 *
 *   GET /headlines?lang=en|es|sv&topic=<optional>&q=<optional>
 *     -> merged, normalized headlines from whichever upstream(s) support
 *        that language.
 *
 *   GET /config
 *     -> { "recipientEmail": "..." } — the one non-secret "variable" the
 *        prompt used to hardcode.
 *
 * Every request must carry the PROXY_TOKEN, either as `Authorization: Bearer
 * <PROXY_TOKEN>` or as a `?token=<PROXY_TOKEN>` query parameter. The query
 * form exists because the daily agent calls this with a web fetch/browsing
 * tool that can't attach a custom request header (the same reason the
 * pre-proxy prompt passed vendor keys as query params). That token is the
 * ONE credential that still has to live in the live Cowork prompt (never in
 * the committed template) — but it's a token we mint ourselves, scoped to
 * nothing but this endpoint. If it leaks, the blast radius is "someone can
 * fetch public headlines through my quota", not "someone has my
 * Guardian/GNews vendor credentials". Rotating it is a redeploy, not a trip
 * to a vendor dashboard.
 *
 * Deploy with `gcloud run deploy` — see README.md in this folder.
 */

'use strict';

const crypto = require('crypto');
const {
  UNTRUSTED_NOTICE,
  sanitizeUntrusted,
  checkExtractTarget,
  parseDomainList,
} = require('./sanitize');

const GUARDIAN_API_KEY = process.env.GUARDIAN_API_KEY;
const GNEWS_API_KEY = process.env.GNEWS_API_KEY;
const PROXY_TOKEN = process.env.PROXY_TOKEN;
const RECIPIENT_EMAIL = process.env.RECIPIENT_EMAIL;
// Firecrawl key for /extract. Unlike the four above it is NOT in the
// top-level misconfig guard — a missing Firecrawl key fails only /extract
// (checked in handleExtract), so /headlines and /config stay up regardless.
const FIRECRAWL_API_KEY = process.env.FIRECRAWL_API_KEY;

const ALLOWED_LANGS = new Set(['en', 'es', 'sv']);

// Optional comma-separated domain allowlist for /extract (suffix match, so
// "elpais.com" also covers "www.elpais.com"). Unset = any public http(s) host,
// the original behavior. Setting it stops a hijacked agent from using
// /extract as a relay to arbitrary sites. See README.md.
const EXTRACT_ALLOWED_DOMAINS = parseDomainList(process.env.EXTRACT_ALLOWED_DOMAINS);

// Cap on extracted article text returned to the agent — a summary needs a
// few thousand words at most, and a smaller payload limits injection room.
const EXTRACT_MAX_CHARS = 30000;

// Per-instance only — Cloud Run functions can scale to multiple instances, so
// this is best-effort, not a hard global cap. It's enough to stop a single
// runaway loop or a retry storm from re-hitting the upstream vendors within
// one warm instance; it is NOT a substitute for keeping PROXY_TOKEN secret.
// If you ever need a hard global limit, move this state to Firestore or
// Memorystore — see the note in README.md.
const CACHE_TTL_MS = 15 * 60 * 1000; // 15 minutes
const cache = new Map();

const RATE_LIMIT_WINDOW_MS = 60 * 1000;
const RATE_LIMIT_MAX = 20; // this only runs a handful of times/day; this is a ceiling, not a target
const rateLimitHits = [];

function timingSafeEqual(a, b) {
  const bufA = Buffer.from(String(a || ''), 'utf8');
  const bufB = Buffer.from(String(b || ''), 'utf8');
  if (bufA.length !== bufB.length) return false;
  return crypto.timingSafeEqual(bufA, bufB);
}

// The token can arrive two ways. `Authorization: Bearer <token>` is preferred
// (nothing that can send a header should use the query form). But the daily
// agent's web fetch/browsing tool can't set request headers, so it passes
// `?token=<token>` instead. That does land the token in Cloud Run's request
// logs — acceptable here: it authorizes nothing but "call this endpoint
// through my Guardian/GNews quota" and rotates with a redeploy (see the
// PROXY_TOKEN rotation note in README.md).
function extractToken(req) {
  const header = req.get('Authorization') || '';
  const [scheme, headerToken] = header.split(' ');
  if (scheme === 'Bearer' && headerToken) return headerToken;
  if (req.query.token) return String(req.query.token);
  return '';
}

function checkAuth(req) {
  const token = extractToken(req);
  return Boolean(token) && timingSafeEqual(token, PROXY_TOKEN);
}

function checkRateLimit() {
  const now = Date.now();
  while (rateLimitHits.length && now - rateLimitHits[0] > RATE_LIMIT_WINDOW_MS) {
    rateLimitHits.shift();
  }
  if (rateLimitHits.length >= RATE_LIMIT_MAX) return false;
  rateLimitHits.push(now);
  return true;
}

// Guardian's page-size defaults to 10 but goes up to 200 for a standard key.
// It isn't vendor-throttled the way GNews is below, so we ask for more by
// default -- more raw candidates for the prompt's own dedup/selection step.
const GUARDIAN_DEFAULT_COUNT = 20;
const GUARDIAN_MAX_COUNT = 50;

// GNews hard-caps `max` at 10 on the free plan -- requesting more just errors,
// so this ceiling isn't a design choice, it's the vendor's.
const GNEWS_DEFAULT_COUNT = 10;
const GNEWS_MAX_COUNT = 10;

function stripHtml(html) {
  return (html || '').replace(/<[^>]*>/g, '').trim();
}

// This feeds an LLM prompt, not a page render, so excerpts are capped
// rather than shipped in full -- Guardian's bodyText alone can run to
// several thousand words per article, and with up to ~50 articles in one
// response that would balloon the payload for no real benefit to a 2-4
// sentence summary.
const EXCERPT_MAX_CHARS = 800;

function truncate(text, maxChars) {
  const clean = (text || '').trim();
  if (clean.length <= maxChars) return clean;
  // Cut at the last word boundary before the limit rather than mid-word.
  const cut = clean.slice(0, maxChars);
  const lastSpace = cut.lastIndexOf(' ');
  return `${cut.slice(0, lastSpace > 0 ? lastSpace : maxChars)}…`;
}

// GNews's free-plan `content` field ends with a "[+123 chars]" marker where
// it truncated the article -- noise for an LLM prompt, so strip it.
function stripGNewsContentSuffix(text) {
  return (text || '').replace(/\s*\[\+\d+\s*chars?\]\s*$/i, '');
}

function clampCount(value, fallback, max) {
  const n = parseInt(value, 10);
  if (!Number.isFinite(n) || n < 1) return fallback;
  return Math.min(n, max);
}

// The daily agent waits synchronously on /extract, so cap the Firecrawl call
// rather than letting a hung scrape ride until the caller's own timeout. 20s
// leaves headroom over the 15s we ask Firecrawl for below.
const FIRECRAWL_TIMEOUT_MS = 20 * 1000;

function withTimeout(ms) {
  const controller = new AbortController();
  const id = setTimeout(() => controller.abort(), ms);
  return { signal: controller.signal, cancel: () => clearTimeout(id) };
}

// Guardian/GNews normally answer in well under a second. Cap each attempt so a
// hung vendor can't stall /headlines (Promise.allSettled still returns
// whatever the other vendor gave), and retry once after a short pause on a
// network error, timeout or 5xx. A 429 is retried once too, after ~1 s (or the
// vendor's Retry-After if that's short): GNews' free plan rate-limits back-to-back
// requests, which the daily agent makes when it fetches several languages in a
// row. A long Retry-After means the daily quota is gone, so that isn't retried,
// and neither is any other 4xx (bad key, bad request): those won't get better.
const HEADLINES_TIMEOUT_MS = 8 * 1000;
const HEADLINES_RETRY_DELAY_MS = 500;
const RATE_LIMIT_RETRY_DELAY_MS = 1100;
const RATE_LIMIT_MAX_WAIT_MS = 5 * 1000;

// ms to wait before retrying a 429, or null when it isn't worth retrying.
function rateLimitDelay(resp) {
  const header = resp.headers.get('retry-after');
  if (header === null) return RATE_LIMIT_RETRY_DELAY_MS;
  const secs = Number(header);
  if (!Number.isFinite(secs)) return null; // HTTP-date form: assume a long wait
  const ms = Math.max(secs * 1000, RATE_LIMIT_RETRY_DELAY_MS);
  return ms <= RATE_LIMIT_MAX_WAIT_MS ? ms : null;
}

async function fetchUpstreamJson(url, label) {
  let lastError;
  for (let attempt = 1; attempt <= 2; attempt++) {
    let delay = HEADLINES_RETRY_DELAY_MS;
    const { signal, cancel } = withTimeout(HEADLINES_TIMEOUT_MS);
    try {
      const resp = await fetch(url, { signal });
      if (resp.ok) return await resp.json();
      lastError = new Error(`${label} upstream error: ${resp.status}`);
      if (resp.status === 429) {
        delay = rateLimitDelay(resp);
        if (delay === null) throw lastError;
      } else if (resp.status < 500) {
        throw lastError;
      }
    } catch (err) {
      if (err === lastError) throw err; // non-retryable HTTP status
      lastError = err.name === 'AbortError'
        ? new Error(`${label} upstream timeout`)
        : new Error(`${label} upstream unreachable`); // no URL: it holds the API key
    } finally {
      cancel();
    }
    if (attempt === 1) await new Promise((r) => setTimeout(r, delay));
  }
  throw lastError;
}

async function fetchGuardian(topic, q, count) {
  const params = new URLSearchParams({
    'api-key': GUARDIAN_API_KEY,
    'order-by': 'newest',
    'page-size': String(count),
    // trailText is the short dek Guardian shows under a headline; bodyText
    // is the full plain-text article, truncated below into `excerpt` for
    // real substance without shipping the whole piece.
    'show-fields': 'trailText,bodyText',
  });
  if (topic) params.set('section', topic);
  if (q) params.set('q', q);

  const data = await fetchUpstreamJson(
    `https://content.guardianapis.com/search?${params}`, 'guardian');
  return (data.response?.results || []).map((r) => ({
    source: 'guardian',
    title: r.webTitle,
    summary: stripHtml(r.fields?.trailText),
    excerpt: truncate(stripHtml(r.fields?.bodyText), EXCERPT_MAX_CHARS),
    url: r.webUrl,
    publishedAt: r.webPublicationDate,
  }));
}

async function fetchGNews(lang, topic, q, count) {
  const params = new URLSearchParams({ token: GNEWS_API_KEY, lang, max: String(count) });
  if (topic) params.set('topic', topic);
  if (q) params.set('q', q);

  const endpoint = q ? 'search' : 'top-headlines';
  const data = await fetchUpstreamJson(
    `https://gnews.io/api/v4/${endpoint}?${params}`, 'gnews');
  return (data.articles || []).map((a) => ({
    source: 'gnews',
    title: a.title,
    // `description` is a short summary on every plan. `content` is longer
    // -- on the free plan it's still capped at ~200 chars (with a
    // "[+N chars]" marker where GNews cut it), but that's more than
    // `description` alone, and paid plans get the full article here.
    summary: a.description || '',
    excerpt: truncate(stripGNewsContentSuffix(a.content), EXCERPT_MAX_CHARS),
    url: a.url,
    publishedAt: a.publishedAt,
  }));
}

async function handleHeadlines(req, res) {
  const lang = String(req.query.lang || '').toLowerCase();
  const topic = req.query.topic ? String(req.query.topic) : undefined;
  const q = req.query.q ? String(req.query.q) : undefined;

  if (!ALLOWED_LANGS.has(lang)) {
    res.status(400).json({ error: `lang must be one of: ${[...ALLOWED_LANGS].join(', ')}` });
    return;
  }

  const cacheKey = `${lang}:${topic || ''}:${q || ''}:${req.query.max || ''}`;
  const cached = cache.get(cacheKey);
  if (cached && Date.now() - cached.at < CACHE_TTL_MS) {
    res.set('X-Cache', 'HIT');
    res.json(cached.body);
    return;
  }

  // Guardian is an English-language archive; only call it for lang=en.
  // GNews covers en/es/sv, so it's always called. `max` (if given) requests
  // the same count from both, each clamped to what that vendor allows.
  const gnewsCount = clampCount(req.query.max, GNEWS_DEFAULT_COUNT, GNEWS_MAX_COUNT);
  const guardianCount = clampCount(req.query.max, GUARDIAN_DEFAULT_COUNT, GUARDIAN_MAX_COUNT);
  const calls = [fetchGNews(lang, topic, q, gnewsCount)];
  if (lang === 'en') calls.push(fetchGuardian(topic, q, guardianCount));

  const results = await Promise.allSettled(calls);
  const stats = { removed: 0 };
  const articles = results
    .filter((r) => r.status === 'fulfilled')
    .flatMap((r) => r.value)
    .map((a) => ({
      ...a,
      title: sanitizeUntrusted(a.title, stats),
      summary: sanitizeUntrusted(a.summary, stats),
      excerpt: sanitizeUntrusted(a.excerpt, stats),
    }));
  const errors = results.filter((r) => r.status === 'rejected').map((r) => r.reason.message);

  if (articles.length === 0 && errors.length > 0) {
    res.status(502).json({ error: 'upstream_failure', detail: errors });
    return;
  }

  const body = {
    notice: UNTRUSTED_NOTICE,
    lang,
    topic: topic || null,
    count: articles.length,
    removedInstructionLines: stats.removed,
    articles,
    errors,
  };
  cache.set(cacheKey, { at: Date.now(), body });
  res.set('X-Cache', 'MISS');
  res.json(body);
}

function handleConfig(req, res) {
  res.json({ recipientEmail: RECIPIENT_EMAIL });
}

// GET /extract?url=<article_url>
//   -> { content, title, url } where `content` is clean article markdown,
//      pulled server-side via Firecrawl so the key never reaches the prompt.
//      Lets the daily agent read a page its own fetch/browsing tool can't
//      (bot walls, JS-only renders). Returns 422 when extraction comes back
//      empty (paywalled / unrenderable) — the agent's cue to drop that
//      source rather than retry. Does NOT defeat a real subscription paywall.
async function handleExtract(req, res) {
  if (!FIRECRAWL_API_KEY) {
    res.status(500).json({ error: 'server_misconfigured', detail: 'FIRECRAWL_API_KEY not set' });
    return;
  }

  const rawUrl = req.query.url ? String(req.query.url) : '';
  if (!rawUrl) {
    res.status(400).json({ error: 'url query parameter is required' });
    return;
  }

  let target;
  try {
    target = new URL(rawUrl);
  } catch {
    res.status(400).json({ error: 'url query parameter is not a valid URL' });
    return;
  }
  if (target.protocol !== 'http:' && target.protocol !== 'https:') {
    res.status(400).json({ error: 'url must be http or https' });
    return;
  }
  const targetProblem = checkExtractTarget(rawUrl, target, {
    allowedDomains: EXTRACT_ALLOWED_DOMAINS,
    secrets: [PROXY_TOKEN],
  });
  if (targetProblem) {
    res.status(400).json({ error: 'url_not_allowed', detail: targetProblem });
    return;
  }

  const { signal, cancel } = withTimeout(FIRECRAWL_TIMEOUT_MS);
  try {
    const fc = await fetch('https://api.firecrawl.dev/v2/scrape', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${FIRECRAWL_API_KEY}`,
      },
      body: JSON.stringify({
        url: target.toString(),
        formats: ['markdown'],
        onlyMainContent: true,
        timeout: 15000,
      }),
      signal,
    });

    if (!fc.ok) {
      const detail = await fc.text().catch(() => '');
      res.status(502).json({
        error: 'extract_upstream_failure',
        status: fc.status,
        detail: detail.slice(0, 500),
      });
      return;
    }

    const data = await fc.json();
    const markdown = data?.data?.markdown ?? data?.markdown ?? '';
    // v2 metadata fields may be a string or an array of strings.
    const rawTitle = data?.data?.metadata?.title ?? data?.metadata?.title ?? null;
    const title = Array.isArray(rawTitle) ? (rawTitle[0] ?? null) : rawTitle;

    if (!markdown.trim()) {
      res.status(422).json({
        error: 'no_content',
        detail: 'extraction returned nothing (likely paywalled or JS-only render)',
        url: target.toString(),
      });
      return;
    }

    const stats = { removed: 0 };
    let content = sanitizeUntrusted(markdown, stats);
    if (content.length > EXTRACT_MAX_CHARS) content = `${content.slice(0, EXTRACT_MAX_CHARS)}…`;
    if (!content) {
      res.status(422).json({
        error: 'no_content',
        detail: 'extraction returned nothing usable after sanitizing',
        url: target.toString(),
      });
      return;
    }

    res.json({
      notice: UNTRUSTED_NOTICE,
      content,
      title: title ? sanitizeUntrusted(title, stats) : null,
      url: target.toString(),
      removedInstructionLines: stats.removed,
    });
  } catch (err) {
    const timedOut = err.name === 'AbortError';
    res.status(timedOut ? 504 : 502).json({
      error: timedOut ? 'extract_timeout' : 'extract_upstream_failure',
      detail: String(err.message || err).slice(0, 500),
    });
  } finally {
    cancel();
  }
}

exports.headlinesProxy = async (req, res) => {
  if (!PROXY_TOKEN || !GUARDIAN_API_KEY || !GNEWS_API_KEY || !RECIPIENT_EMAIL) {
    res.status(500).json({ error: 'server_misconfigured' });
    return;
  }
  if (!checkAuth(req)) {
    res.status(401).json({ error: 'unauthorized' });
    return;
  }
  if (!checkRateLimit()) {
    res.status(429).json({ error: 'rate_limited' });
    return;
  }

  const path = req.path.replace(/\/+$/, '') || '/';
  try {
    if (path === '/headlines' || path === '') {
      await handleHeadlines(req, res);
    } else if (path === '/config') {
      handleConfig(req, res);
    } else if (path === '/extract') {
      await handleExtract(req, res);
    } else {
      res.status(404).json({ error: 'not_found' });
    }
  } catch (err) {
    res.status(502).json({ error: 'upstream_failure', detail: err.message });
  }
};
