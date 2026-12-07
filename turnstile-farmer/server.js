'use strict';
require('dotenv').config();
const express = require('express');

const PORT = Number(process.env.PORT) || 6768;
const PLAYWRIGHT_SOLVER_URL = process.env.PLAYWRIGHT_SOLVER_URL || 'http://127.0.0.1:6767';

// In-memory token cache/pool for instant zero-latency token delivery
const tokenCache = new Map(); // sitekey -> [ { token, expiresAt } ]

function getCachedToken(sitekey) {
    const list = tokenCache.get(sitekey);
    if (!list || list.length === 0) return null;
    const now = Date.now();
    while (list.length > 0) {
        const item = list.shift();
        if (item.expiresAt > now) {
            return item.token;
        }
    }
    return null;
}

function getCachedCount(sitekey) {
    const list = tokenCache.get(sitekey);
    if (!list) return 0;
    const now = Date.now();
    return list.filter(item => item.expiresAt > now).length;
}

function storeCachedToken(sitekey, token, ttlSec = 110) {
    if (!tokenCache.has(sitekey)) {
        tokenCache.set(sitekey, []);
    }
    const list = tokenCache.get(sitekey);
    list.push({
        token,
        expiresAt: Date.now() + (ttlSec * 1000),
    });
    // Keep max 20 tokens per sitekey
    if (list.length > 20) list.shift();
}

async function fetchNewTokenFromEngine(url, sitekey, timeout = 60) {
    const t0 = Date.now();
    const queryUrl = `${PLAYWRIGHT_SOLVER_URL}/solve?url=${encodeURIComponent(url)}&sitekey=${encodeURIComponent(sitekey)}&timeout=${timeout}`;
    
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), (timeout + 10) * 1000);
    try {
        const res = await fetch(queryUrl, { signal: ctrl.signal });
        clearTimeout(timer);
        const data = await res.json();
        if (data.success && data.token) {
            return {
                by: '@xpT_T',
                success: true,
                token: data.token,
                time: Math.round((Date.now() - t0) / 10) / 100,
            };
        }
        return { success: false, err: data.err || 'Solver returned failure' };
    } catch (e) {
        clearTimeout(timer);
        return { success: false, err: e.message };
    }
}

async function solveViaEngine(url, sitekey, timeout = 60) {
    // 1. Check if we have an instant pre-farmed token in memory
    const preFarmed = getCachedToken(sitekey);
    if (preFarmed) {
        return { by: '@xpT_T', success: true, token: preFarmed, cached: true, time: 0.01 };
    }

    // 2. Query the active high-accuracy solver on 127.0.0.1:6767
    return await fetchNewTokenFromEngine(url, sitekey, timeout);
}

const app = express();
app.use(express.json());

// Main /solve endpoint matching Gologin Farm solver specification
app.get(['/solve', '/solver'], async (req, res) => {
    const { url, sitekey, timeout } = req.query;
    if (!url)     return res.status(400).json({ success: false, err: 'missing url' });
    if (!sitekey) return res.status(400).json({ success: false, err: 'missing sitekey' });

    try {
        const result = await solveViaEngine(url, sitekey, timeout ? parseFloat(timeout) : 60);
        res.json(result);
    } catch (e) {
        res.status(500).json({ success: false, err: e.message });
    }
});

// Health check endpoint
app.get('/health', (_req, res) => {
    let totalCached = 0;
    for (const list of tokenCache.values()) {
        totalCached += list.length;
    }
    res.json({ ok: true, mode: 'turnstile-farmer', cached_tokens: totalCached });
});

// Endpoint to ingest/push farmed tokens into pool
app.post('/tokens/push', (req, res) => {
    const { sitekey, token, ttl } = req.body;
    if (!sitekey || !token) {
        return res.status(400).json({ ok: false, err: 'sitekey and token required' });
    }
    storeCachedToken(sitekey, token, ttl || 110);
    res.json({ ok: true, stored: true });
});

if (require.main === module) {
    app.listen(PORT, '0.0.0.0', () => {
        console.log(`[turnstile-farmer] Server running on http://0.0.0.0:${PORT}`);
    });
}

module.exports = { app, PORT, solveViaEngine, solve: solveViaEngine, fetchNewTokenFromEngine, storeCachedToken, getCachedToken, getCachedCount };
