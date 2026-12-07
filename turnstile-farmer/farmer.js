'use strict';
require('dotenv').config();

const fs                 = require('fs');
const path               = require('path');
const { fetchNewTokenFromEngine, storeCachedToken, getCachedCount } = require('./server');
const { postTokenDrop }  = require('./poster');
const JobQueue           = require('./queue');
const log                = require('./logger');

const TARGETS_FILE  = process.env.TARGETS_FILE       || path.join(__dirname, 'targets.json');
const TARGET_POOL_SIZE = Number(process.env.TARGET_POOL_SIZE) || 5;
const LOOP_INTERVAL = Number(process.env.LOOP_INTERVAL_MS)  || 60_000;
const POST_COOLDOWN = Number(process.env.POST_COOLDOWN_MS)  || 15_000;
const MAX_RETRIES   = Number(process.env.MAX_RETRIES)        || 3;
const RETRY_BACKOFF = Number(process.env.RETRY_BACKOFF_MS)  || 5_000;
const SOLVE_TIMEOUT = Number(process.env.SOLVE_TIMEOUT)      || 60;

const queue = new JobQueue();
let running  = true;
let sweepCount = 0;

function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }

function loadTargets() {
    try {
        const raw     = fs.readFileSync(path.resolve(TARGETS_FILE), 'utf-8');
        const targets = JSON.parse(raw);
        queue.load(targets);
        log.info(`loaded ${targets.length} targets from ${TARGETS_FILE}`);
    } catch (e) {
        log.err(`failed to load targets: ${e.message}`);
        process.exit(1);
    }
}

async function processJob(job) {
    log.info(`[${job.label}] solving fresh token... (${job.url})`);
    const result = await fetchNewTokenFromEngine(job.url, job.sitekey, SOLVE_TIMEOUT);

    if (!result.success) {
        log.warn(`[${job.label}] solve failed: ${result.err}`);
        queue.fail(job.label, RETRY_BACKOFF, MAX_RETRIES, LOOP_INTERVAL);
        return false;
    }

    log.ok(`[${job.label}] token in ${result.time}s`);
    storeCachedToken(job.sitekey, result.token);

    const poolCount = getCachedCount(job.sitekey);
    log.info(`[${job.label}] pool depth: ${poolCount}/${TARGET_POOL_SIZE}`);

    try {
        const tweet = await postTokenDrop(job.label, result.token, result.time);
        log.post(`[${job.label}] posted tweet ${tweet.id}`);
    } catch (e) {
        log.err(`[${job.label}] post failed: ${e.message}`);
    }

    if (poolCount < TARGET_POOL_SIZE) {
        queue.succeed(job.label, 1500);
    } else {
        queue.succeed(job.label, 20000);
    }
    return true;
}

async function sweep() {
    sweepCount++;
    const jobs  = queue.ready();
    const stats = queue.stats();
    if (jobs.length === 0) return;

    log.info(`─── sweep #${sweepCount} — ${jobs.length} ready / ${stats.total} total ───`);
    await Promise.all(jobs.map(j => running ? processJob(j) : Promise.resolve()));
    log.info(`─── sweep #${sweepCount} done ───`);
}

async function loop() {
    log.info('turnstile-farmer starting — ctrl+c to stop');
    loadTargets();

    process.on('SIGHUP',  () => { log.info('SIGHUP — reloading targets'); loadTargets(); });
    process.on('SIGINT',  () => { log.info('SIGINT — stopping');  running = false; });
    process.on('SIGTERM', () => { log.info('SIGTERM — stopping'); running = false; });

    while (running) {
        try { await sweep(); } catch (e) { log.err(`sweep crashed: ${e.message}`); }
        if (!running) break;
        const hasReady = queue.ready().length > 0;
        await sleep(hasReady ? 1000 : 5000);
    }

    log.info('stopped cleanly');
    process.exit(0);
}

if (require.main === module) {
    loop().catch(e => { log.err(`fatal: ${e.message}`); process.exit(1); });
}

module.exports = { runFarmer: loop, processJob, sweep };
