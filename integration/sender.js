'use strict';

const assert = require('node:assert/strict');
const { once } = require('node:events');
const { createRequire } = require('node:module');
const path = require('node:path');

function checkInstall() {
    assert.equal(process.versions.node.split('.')[0], '24', 'Expected Node 24');
    const versions = [`Node ${process.version}`];
    function check(load, base, name, version) {
        const dir = path.join(base, 'node_modules', name);
        assert.equal(path.dirname(load.resolve(name)), dir, `${name} is shadowed`);
        assert.equal(load.resolve(`${name}/package.json`), path.join(dir, 'package.json'));
        assert.equal(load(`${name}/package.json`).version, version, `Expected ${name}@${version}`);
        load(name);
        versions.push(`${name}@${version}`);
    }

    // The adapter resolves ws relative to js_client.js, independently of this script.
    const fromClient = createRequire(require.resolve('../src/websocket_client/js_client.js'));
    const ws = require('../package-lock.json').packages['node_modules/ws'];
    check(fromClient, path.dirname(__dirname), 'ws', ws.version);
    for (const [name, version] of Object.entries(require('./package.json').dependencies)) {
        check(require, __dirname, name, version);
    }
    console.log(versions.join(', '));
}

async function request(origin) {
    const response = await fetch(`${origin}/pick`, {
        method: 'POST', headers: { 'content-type': 'application/json', connection: 'close' },
        body: JSON.stringify({ items: null }), signal: AbortSignal.timeout(5000),
    });
    assert.equal(response.status, 500);
    assert.equal((await response.json()).error, 'TypeError');
}

async function expressRequest(handler, pick) {
    const express = require('express');
    const app = express();
    app.use(express.json());
    app.post('/pick', (req, res) => res.json(pick(req.body.items)));
    app.use(handler.expressErrorHandler());
    app.use((error, req, res, next) => res.status(500).json({ error: error.name }));
    const server = app.listen(0, '127.0.0.1');
    try {
        await once(server, 'listening');
        await request(`http://127.0.0.1:${server.address().port}`);
    } finally {
        await server[Symbol.asyncDispose]();
    }
}

async function fastifyRequest(handler, pick) {
    const app = require('fastify')();
    try {
        app.register(require('fastify-plugin')(handler.fastifyPlugin, { name: 'autocure' }));
        app.post('/pick', async req => pick(req.body.items));
        app.setErrorHandler((error, req, reply) => reply.code(500).send({ error: error.name }));
        const origin = await app.listen({ host: '127.0.0.1', port: 0 });
        await request(origin);
    } finally {
        await app.close();
    }
}

function direct(client, pick) {
    try {
        pick(null);
    } catch (error) {
        assert.ok(error instanceof TypeError);
        client.error(error.message, { operation: 'lookup' }, { error });
        return;
    }
    assert.fail('Expected the null lookup to fail');
}

async function send(uid, wsUrl, sourceRoot) {
    assert.ok(['node-direct', 'express', 'fastify'].includes(uid));
    assert.match(wsUrl, /^ws:\/\/127\.0\.0\.1:\d+\/ws\/logs\//);
    const pick = require(path.join(sourceRoot, 'processor.js'));
    const handler = require('../src/websocket_client/autocure_handler');
    const { createClient } = require('../src/websocket_client/js_client');
    const options = { serviceName: uid, sourceRoot, autoReconnect: false };
    const client = uid === 'node-direct' ? createClient(uid, { ...options, serverUrl: wsUrl })
        : handler.attach({ ...options, wsUrl });
    try {
        if (uid === 'express') await expressRequest(handler, pick);
        else if (uid === 'fastify') await fastifyRequest(handler, pick);
        else direct(client, pick);

        // A fast server may have answered before the framework request returned.
        const signal = AbortSignal.timeout(20000);
        while (!client.lastResult) await once(client, 'message', { signal });
        const result = client.lastResult;
        assert.equal(result.type, 'analysis_complete');
        assert.equal(result.user_id, uid);
        assert.ok(result.payload.report_id);
        return result.payload.report_id;
    } finally {
        if (uid === 'node-direct') client.disconnect();
        else handler.detach();
        assert.equal(client.connected, false);
    }
}

if (process.argv[2] === '--check') {
    try {
        checkInstall();
    } catch (error) {
        if (!['ERR_ASSERTION', 'MODULE_NOT_FOUND'].includes(error.code)) throw error;
        console.error(`${error.message}\nUse Node 24, npm ci and npm ci --prefix integration. Check for shadowed installs.`);
        process.exitCode = 2;
    }
} else {
    process.exitCode = 1; // An early disconnect can leave no handles before completion.
    send(...process.argv.slice(2)).then(reportId => {
        console.log(reportId);
        process.exitCode = 0;
    }).catch(error => console.error(error));
}
