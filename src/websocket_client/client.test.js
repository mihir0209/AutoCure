'use strict';

const assert = require('node:assert/strict');
const { once } = require('node:events');
const { test } = require('node:test');
const { WebSocketServer } = require('ws');
const Client = require('./js_client');
const handler = require('./autocure_handler');

async function peer(t, receive) {
    const server = new WebSocketServer({ host: '127.0.0.1', port: 0 });
    t.after(() => {
        for (const socket of server.clients) socket.terminate();
        server.close();
    });
    server.on('connection', socket => {
        socket.on('message', data => receive(JSON.parse(data), socket));
    });
    await once(server, 'listening');
    return `ws://127.0.0.1:${server.address().port}/ws/logs/demo`;
}

test('bounded queue, source mapping, reconnect and manual restart', { timeout: 6000 }, async t => {
    const received = [];
    const serverUrl = await peer(t, (data, socket) => {
        received.push(data);
        if (received.length === 2) socket.close();
        if (received.length === 3) {
            socket.send('invalid JSON');
            socket.send(JSON.stringify({ type: 'analysis_complete', payload: { report_id: 'fixture' } }));
        }
    });
    const client = new Client({ serverUrl, sourceRoot: __dirname, capacity: 2, reconnectDelay: 25 });
    t.after(() => client.disconnect());
    client.info('evicted');
    client.info('first');
    client.error('lookup failed', { test: true }, { error: new TypeError('invalid id'), responseStatus: 500 });
    assert.equal(client.dropped, 1);
    const disconnected = once(client, 'disconnected');
    client.connect();
    client.connect();
    await disconnected;
    assert.deepEqual(received.map(item => item.message), ['first', 'lookup failed']);
    assert.equal(received[1].source_file, 'client.test.js');
    assert.equal(received[1].response_status, 500);
    assert.ok(received[1].stack_trace.includes(`client.test.js:${received[1].line_number}:`));
    client.warning('after reconnect', null, { sourceFile: 'lib/job.js', lineNumber: 12 });
    const [message] = await once(client, 'message');
    assert.equal(message.payload.report_id, 'fixture');
    assert.equal(received[2].source_file, 'lib/job.js');
    client.disconnect();
    assert.equal(client.connected, false);
    client.connect();
    await once(client, 'connected');
    assert.equal(client.autoReconnect, true);
});

test('handler detaches and Express forwards errors with replay markers', { timeout: 5000 }, async t => {
    const before = process.listenerCount('uncaughtExceptionMonitor');
    const fatal = process.listenerCount('uncaughtException');
    const received = [];
    const wsUrl = await peer(t, (data, socket) => {
        received.push(data);
        socket.send(JSON.stringify({ type: 'error_received' }));
    });
    t.after(handler.detach);
    const stream = handler.attach({ wsUrl, serviceName: 'billing', sourceRoot: __dirname });
    assert.equal(handler.attach({ wsUrl }), stream);
    assert.equal(process.listenerCount('uncaughtExceptionMonitor'), before + 1);
    assert.equal(process.listenerCount('uncaughtException'), fatal);
    const err = new Error('fixture');
    const req = { path: '/checkout', method: 'POST', headers: { 'autocure-try': 'true' } };
    let forwarded;
    handler.expressErrorHandler()(err, req, {}, e => { forwarded = e; });
    assert.equal(forwarded, err);
    await once(stream, 'message');
    assert.equal(received.length, 1);
    assert.equal(received[0].source, 'billing');
    assert.equal(received[0].api_endpoint, '/checkout');
    assert.equal(received[0].is_autocure_try, true);
    handler.detach();
    handler.detach();
    assert.equal(process.listenerCount('uncaughtExceptionMonitor'), before);
    assert.equal(stream.connected, false);
});

test('an outage leaves no pending reconnect after disconnect', { timeout: 5000 }, async t => {
    const serverUrl = await peer(t, (_, socket) => socket.terminate());
    const stream = new Client({ serverUrl });
    t.after(() => stream.disconnect());
    stream.connect();
    stream.info('close');
    await once(stream, 'disconnected');
    assert.ok(stream.reconnectTimeout);
    stream.disconnect();
    assert.equal(stream.reconnectTimeout, null);
    stream.connect();
    stream.disconnect();
    assert.equal(stream.connected, false);
});

test('bearer token option and env header without leakage', { timeout: 6000 }, async t => {
    const seen = [];
    const server = new WebSocketServer({ host: '127.0.0.1', port: 0 });
    t.after(() => {
        for (const socket of server.clients) socket.terminate();
        server.close();
    });
    server.on('connection', (socket, req) => {
        seen.push(req.headers.authorization);
        socket.close();
    });
    await once(server, 'listening');
    const serverUrl = `ws://127.0.0.1:${server.address().port}/ws/logs/token`;
    const token = 'acs_node_secret_marker';

    const client = new Client({ serverUrl, token, autoReconnect: false });
    const clientClosed = once(client, 'disconnected');
    client.connect();
    await clientClosed;
    assert.equal(seen[0], `Bearer ${token}`);
    assert.ok(!JSON.stringify(client.lastError || {}).includes(token));

    const plain = new Client({ serverUrl, autoReconnect: false });
    const plainClosed = once(plain, 'disconnected');
    plain.connect();
    await plainClosed;
    assert.equal(seen[1], undefined);

    const previous = process.env.AUTOCURE_SERVICE_TOKEN;
    process.env.AUTOCURE_SERVICE_TOKEN = token;
    t.after(() => {
        handler.detach();
        if (previous === undefined) delete process.env.AUTOCURE_SERVICE_TOKEN;
        else process.env.AUTOCURE_SERVICE_TOKEN = previous;
    });
    const stream = handler.attach({ wsUrl: serverUrl, serviceName: 'token-job' });
    const attachedClosed = once(stream, 'disconnected');
    await attachedClosed;
    assert.equal(seen[2], `Bearer ${token}`);
    handler.detach();
});
