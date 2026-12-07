'use strict';
const express = require('express');
const { app, PORT } = require('./server');
const { runFarmer } = require('./farmer');

app.listen(PORT, '0.0.0.0', () => {
    console.log(`[turnstile-farmer] Gateway listening on http://0.0.0.0:${PORT}`);
    runFarmer();
});
