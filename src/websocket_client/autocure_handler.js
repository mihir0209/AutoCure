'use strict';

const SelfHealerClient = require('./js_client');
let client = null;

function sendError(error, metadata = {}, request) {
    if (!client) return;
    const err = error instanceof Error ? error : new Error(String(error));
    const fields = request ? SelfHealerClient.requestFields(request) : {};
    client.error(`${err.name}: ${err.message}`, { type: err.name, ...metadata }, { ...fields, error: err });
}

function observeFailure(error, origin) {
    sendError(error, { trigger: origin });
}

function attach(options = {}) {
    if (client) return client;
    const serverUrl = options.wsUrl || process.env.AUTOCURE_WS_URL;
    if (!serverUrl) return null;
    const token = options.token || process.env.AUTOCURE_SERVICE_TOKEN;
    const stream = new SelfHealerClient({ ...options, serverUrl,
        serviceName: options.serviceName || process.env.AUTOCURE_SERVICE || 'node-service',
        ...(token ? { token } : {}) });
    stream.connect();
    client = stream;
    // Observe fatal errors without overriding Node's normal exit behavior.
    process.on('uncaughtExceptionMonitor', observeFailure);
    return client;
}

function detach() {
    process.off('uncaughtExceptionMonitor', observeFailure);
    client?.disconnect();
    client = null;
}

function expressErrorHandler() {
    return (error, req, res, next) => {
        sendError(error, { method: req.method, path: req.originalUrl || req.url, trigger: 'expressMiddleware' }, req);
        next(error);
    };
}

function fastifyPlugin(fastify, options, done) {
    fastify.addHook('onError', (request, reply, error, next) => {
        sendError(error, { method: request.method, path: request.url, trigger: 'fastifyErrorHandler' }, request);
        next();
    });
    done();
}

module.exports = { attach, detach, sendError, expressErrorHandler, fastifyPlugin };
