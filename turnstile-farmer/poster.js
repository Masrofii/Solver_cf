'use strict';
require('dotenv').config();

let rwClient = null;
if (process.env.X_API_KEY && process.env.X_API_SECRET) {
    try {
        const { TwitterApi } = require('twitter-api-v2');
        const client = new TwitterApi({
            appKey:       process.env.X_API_KEY,
            appSecret:    process.env.X_API_SECRET,
            accessToken:  process.env.X_ACCESS_TOKEN,
            accessSecret: process.env.X_ACCESS_SECRET,
        });
        rwClient = client.readWrite;
    } catch (e) {
        // twitter disabled
    }
}

const TARGET   = process.env.X_TARGET_HANDLE || 'xpT_t';

async function postTokenDrop(label, token, elapsed) {
    if (!rwClient) {
        return { id: 'mock', text: 'twitter disabled' };
    }
    const shortToken = token.slice(0, 80) + (token.length > 80 ? '…' : '');
    const tweetText  = [`@${TARGET}`, `✓ [${label}] — ${elapsed}s`, `token: ${shortToken}`, `#turnstile #bypass`].join('\n');
    const { data: tweet } = await rwClient.v2.tweet(tweetText);
    if (token.length > 80) {
        await rwClient.v2.reply(`@${TARGET} full token:\n${token}`, tweet.id);
    }
    return { id: tweet.id, text: tweetText };
}

module.exports = { postTokenDrop };
