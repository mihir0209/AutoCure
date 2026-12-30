'use strict';

const { EventEmitter } = require('node:events');
const path = require('node:path');
const { fileURLToPath } = require('node:url');
const WebSocket = require('ws');

function sourceName(file, root) {
    if (!file) return null;
    if (file.startsWith('file:')) file = fileURLToPath(file);
    if (path.isAbsolute(file)) {
        const relative = path.relative(root, file);
        if (!relative.startsWith('..' + path.sep) && !path.isAbsolute(relative)) file = relative;
    }
    return file.replaceAll('\\', '/');
}

function location(stack, root) {
    const fields = { stack_trace: null };
    if (!stack) return fields;
    fields.stack_trace = stack.split('\n').map(line => {
        const frame = line.match(/^(\s*at (?:.*? \()?)(.+):(\d+):(\d+)(\)?)$/);
        if (!frame || frame[2].startsWith('node:')) return line;
        const file = sourceName(frame[2], root);
        if (!fields.source_file && !file.split('/').includes('node_modules')) {
            fields.source_file = file;
            fields.line_number = Number(frame[3]);
        }
        return `${frame[1]}${file}:${frame[3]}:${frame[4]}${frame[5]}`;
    }).join('\n');
    return fields;
}

function requestFields(req) {
    return {
        endpoint: req.path || req.url, method: req.method,
        payload: req.body && typeof req.body === 'object' && !Array.isArray(req.body) ? req.body : null,
        isAutocureTry: req.headers?.['autocure-try'] === 'true' || req.body?.['autocure-try'] === true
            || req.query?.['autocure-try'] === 'true',
    };
}

class SelfHealerClient extends EventEmitter {
    constructor({ serverUrl, serviceName = 'unknown', autoReconnect = true, reconnectDelay = 5000,
                  capacity = 256, sourceRoot = process.cwd(), token = null }) {
        super();
        if (!Number.isInteger(capacity) || capacity < 1 || !Number.isFinite(reconnectDelay) || reconnectDelay <= 0) {
            throw new RangeError('Expected positive capacity and reconnectDelay');
        }
        if (token != null && typeof token !== 'string') {
            throw new TypeError('token must be a string');
        }
        this.serverUrl = serverUrl;
        this.serviceName = serviceName;
        this.sourceRoot = path.resolve(sourceRoot);
        this.token = token || null;
        this.autoReconnect = autoReconnect;
        this.reconnectDelay = reconnectDelay;
        this.capacity = capacity;
        this.messageQueue = [];
        this.dropped = 0;
        this.ws = null;
        this.reconnectTimeout = null;
        this.lastResult = null;
        this.lastError = null;
        this._sending = false;
    }

    get connected() { return this.ws?.readyState === WebSocket.OPEN; }

    connect() {
        if (this.ws) return;
        clearTimeout(this.reconnectTimeout);
        this.reconnectTimeout = null;
        const options = { handshakeTimeout: 3000 };
        if (this.token) options.headers = { Authorization: `Bearer ${this.token}` };
        const socket = new WebSocket(this.serverUrl, options);
        this.ws = socket;
        socket.on('open', () => {
            if (socket !== this.ws) return;
            this.lastError = null;
            this._flushQueue();
            this.emit('connected');
        });
        socket.on('message', raw => {
            if (socket !== this.ws) return;
            let event;
            try { event = JSON.parse(raw.toString()); } catch { return; }
            if (typeof event?.type !== 'string') return;
            if (event.type !== 'error_received') this.lastResult = event;
            this.emit('message', event);
        });
        socket.on('error', error => {
            if (socket === this.ws) this.lastError = error;
        });
        socket.once('close', () => {
            if (socket !== this.ws) return;
            this.ws = null;
            this._sending = false;
            if (this.autoReconnect) {
                this.reconnectTimeout = setTimeout(() => this.connect(), this.reconnectDelay);
                this.reconnectTimeout.unref();
            }
            this.emit('disconnected');
        });
    }

    disconnect() {
        clearTimeout(this.reconnectTimeout);
        this.reconnectTimeout = null;
        const socket = this.ws;
        this.ws = null;
        this._sending = false;
        this.messageQueue.length = 0;
        if (socket) {
            socket.close();
            const deadline = setTimeout(() => socket.terminate(), 1000);
            deadline.unref();
            socket.once('close', () => clearTimeout(deadline));
        }
    }

    _flushQueue() {
        if (this._sending || !this.connected || !this.messageQueue.length) return;
        const socket = this.ws;
        const entry = this.messageQueue[0];
        this._sending = true;
        socket.send(entry.data, error => {
            if (socket !== this.ws) return;
            this._sending = false;
            if (error) {
                this.lastError = error;
                socket.terminate();
                return;
            }
            if (this.messageQueue[0] === entry) this.messageQueue.shift();
            this._flushQueue();
        });
    }

    _log(level, message, metadata, options = {}) {
        let data;
        try {
            const trace = location(options.error?.stack || options.stackTrace, this.sourceRoot);
            data = JSON.stringify({
                timestamp: new Date().toISOString(), level, message: String(message), source: this.serviceName,
                metadata, payload: options.payload, api_endpoint: options.endpoint || options.apiEndpoint,
                http_method: options.method || options.httpMethod, response_status: options.responseStatus,
                is_autocure_try: options.isAutocureTry === true, stack_trace: trace.stack_trace,
                source_file: trace.source_file || sourceName(options.sourceFile, this.sourceRoot),
                line_number: trace.line_number ?? options.lineNumber,
            });
        } catch (error) {
            this.lastError = error;
            this.dropped++;
            return;
        }
        if (this.messageQueue.length >= this.capacity) {
            this.messageQueue.shift();
            this.dropped++;
        }
        this.messageQueue.push({ data });
        this._flushQueue();
    }

    debug(message, metadata, options) { this._log('DEBUG', message, metadata, options); }
    info(message, metadata, options) { this._log('INFO', message, metadata, options); }
    warning(message, metadata, options) { this._log('WARNING', message, metadata, options); }
    error(message, metadata, options) { this._log('ERROR', message, metadata, options); }
    critical(message, metadata, options) { this._log('CRITICAL', message, metadata, options); }

    expressMiddleware() {
        return (req, res, next) => {
            const start = Date.now();
            res.once('finish', () => {
                const level = res.statusCode >= 500 ? 'ERROR' : res.statusCode >= 400 ? 'WARNING' : 'INFO';
                this._log(level, `${req.method} ${req.path} - ${res.statusCode}`, {
                    duration: `${Date.now() - start}ms`, userAgent: req.get('user-agent'), ip: req.ip,
                }, { ...requestFields(req), responseStatus: res.statusCode });
            });
            next();
        };
    }

    expressErrorHandler() {
        return (err, req, res, next) => {
            this.error(err.message, { path: req.path, method: req.method }, { ...requestFields(req), error: err });
            next(err);
        };
    }
}

function createClient(userId, options = {}) {
    const host = options.serverHost || '127.0.0.1';
    const port = options.serverPort || 9292;
    const client = new SelfHealerClient({ serviceName: 'node-service', ...options,
        serverUrl: options.serverUrl || `ws://${host}:${port}/ws/logs/${encodeURIComponent(userId)}` });
    client.connect();
    return client;
}

module.exports = SelfHealerClient;
module.exports.createClient = createClient;
module.exports.requestFields = requestFields;
