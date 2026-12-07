const LEVELS = { info: '»', ok: '✓', warn: '!', err: '✗', post: '↑' };
function log(level, ...parts) {
    const ts  = new Date().toISOString().replace('T', ' ').slice(0, 19);
    const sym = LEVELS[level] || '·';
    console.log(`[${ts}] ${sym} ${parts.join(' ')}`);
}
module.exports = {
    info:  (...a) => log('info', ...a),
    ok:    (...a) => log('ok',   ...a),
    warn:  (...a) => log('warn', ...a),
    err:   (...a) => log('err',  ...a),
    post:  (...a) => log('post', ...a),
};
