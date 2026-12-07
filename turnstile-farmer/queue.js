class JobQueue {
    constructor() { this.jobs = new Map(); }
    load(targets) {
        for (const t of targets) {
            if (!this.jobs.has(t.label)) {
                this.jobs.set(t.label, { ...t, attempts: 0, nextAt: 0 });
            }
        }
    }
    ready() {
        const now = Date.now();
        return [...this.jobs.values()].filter(j => j.nextAt <= now);
    }
    succeed(label, intervalMs) {
        const j = this.jobs.get(label);
        if (!j) return;
        j.attempts = 0;
        j.nextAt   = Date.now() + intervalMs;
    }
    fail(label, baseBackoffMs, maxRetries, intervalMs) {
        const j = this.jobs.get(label);
        if (!j) return;
        j.attempts++;
        if (j.attempts >= maxRetries) {
            j.attempts = 0;
            j.nextAt   = Date.now() + intervalMs;
        } else {
            j.nextAt = Date.now() + baseBackoffMs * Math.pow(2, j.attempts - 1);
        }
    }
    stats() {
        const all     = [...this.jobs.values()];
        const waiting = all.filter(j => j.nextAt > Date.now()).length;
        return { total: all.length, ready: all.length - waiting, waiting };
    }
}
module.exports = JobQueue;
