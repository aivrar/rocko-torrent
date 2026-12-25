/**
 * rocko-app-bridge v1 client for Rocko Torrent.
 * Safe for sandboxed Canvas iframes with origin "null".
 */

export const BRIDGE_PROTOCOL = 'rocko-app-bridge';
export const BRIDGE_VERSION = 1;
export const MAX_BRIDGE_BYTES = 256 * 1024; // 256 KiB
export const REQUEST_ID_PATTERN = /^[A-Za-z0-9._-]{1,64}$/;
export const REVISION_CONFLICT_CODE = 'apps.revision_conflict';

const DEFAULT_INVOKE_TIMEOUT_MS = 60000;
const encoder = typeof TextEncoder !== 'undefined' ? new TextEncoder() : null;

export class BridgeError extends Error {
  constructor(message, code = 'bridge.error', details = null) {
    super(message || code || 'Bridge error');
    this.name = 'BridgeError';
    this.code = String(code || 'bridge.error');
    this.details = details;
    this.isRevisionConflict =
      this.code === REVISION_CONFLICT_CODE ||
      /revision[._-]?conflict/i.test(this.code);
  }
}

export function isValidRequestId(id) {
  return typeof id === 'string' && REQUEST_ID_PATTERN.test(id);
}

export function utf8ByteLength(text) {
  if (encoder) {
    return encoder.encode(text).length;
  }
  let bytes = 0;
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    if (code <= 0x7f) bytes += 1;
    else if (code <= 0x7ff) bytes += 2;
    else if (code >= 0xd800 && code <= 0xdbff) {
      bytes += 4;
      i += 1;
    } else bytes += 3;
  }
  return bytes;
}

function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

/**
 * Unwraps either a raw tool response object or a `{ ok, result }` envelope.
 * Throws BridgeError when `ok === false`.
 */
export function unwrapResponse(raw) {
  if (!isPlainObject(raw)) {
    return raw;
  }
  if (raw.ok === false) {
    const errObj = isPlainObject(raw.error) ? raw.error : {};
    const code = errObj.code || raw.code || 'tool.error';
    const message =
      errObj.message ||
      (typeof raw.error === 'string' ? raw.error : null) ||
      raw.message ||
      code;
    const details =
      errObj.details ??
      raw.details ??
      (errObj.current_revision !== undefined ? { current_revision: errObj.current_revision } : null);
    throw new BridgeError(message, code, details);
  }
  if (isPlainObject(raw.result)) {
    const inner = raw.result;
    if (inner.ok === false) {
      const errObj = isPlainObject(inner.error) ? inner.error : {};
      const code = errObj.code || inner.code || 'tool.error';
      const message =
        errObj.message ||
        (typeof inner.error === 'string' ? inner.error : null) ||
        inner.message ||
        code;
      const details =
        errObj.details ??
        inner.details ??
        (errObj.current_revision !== undefined ? { current_revision: errObj.current_revision } : null);
      throw new BridgeError(message, code, details);
    }
    return inner;
  }
  return raw;
}

function extractNonce(msg) {
  if (typeof msg.session_nonce === 'string' && msg.session_nonce.length > 0) {
    return msg.session_nonce;
  }
  if (
    isPlainObject(msg.payload) &&
    typeof msg.payload.session_nonce === 'string' &&
    msg.payload.session_nonce.length > 0
  ) {
    return msg.payload.session_nonce;
  }
  return null;
}

function applyHostHints(msg) {
  const payload = isPlainObject(msg.payload) ? msg.payload : msg;
  const theme = payload.theme || msg.theme;
  if (typeof theme === 'string' && theme.length > 0 && typeof document !== 'undefined') {
    document.documentElement.dataset.theme = theme;
  }
  const mode = payload.mode || payload.viewport_mode || msg.mode;
  if (typeof mode === 'string' && mode.length > 0 && typeof document !== 'undefined' && document.body) {
    document.body.dataset.mode = mode;
  } else if (isPlainObject(payload.viewport) && typeof document !== 'undefined' && document.body) {
    const { width, height } = payload.viewport;
    if (typeof width === 'number' && width < 760) {
      document.body.dataset.mode = 'compact';
    } else if (typeof height === 'number' && height < 560) {
      document.body.dataset.mode = 'short';
    } else {
      document.body.dataset.mode = 'regular';
    }
  }
}

/**
 * Connects to the Agent Rocko Canvas host over postMessage (`rocko-app-bridge` v1).
 */
export function connect(appId = 'rocko-torrent', handlers = {}) {
  const safeAppId = typeof appId === 'string' && appId.trim() ? appId.trim() : 'rocko-torrent';
  const pending = new Map();
  let sessionNonce = null;
  let ready = false;
  let closed = false;
  let reqSeq = 0;

  function makeRequestId(prefix = 'req') {
    reqSeq += 1;
    const cleanPrefix = String(prefix || 'req').replace(/[^A-Za-z0-9._-]/g, '').slice(0, 12) || 'req';
    const ts = Date.now().toString(36);
    const seq = reqSeq.toString(36);
    const rand = Math.floor(Math.random() * 0xffffff).toString(36);
    const candidate = `${cleanPrefix}_${ts}_${seq}_${rand}`.slice(0, 64);
    if (!isValidRequestId(candidate)) {
      return `req_${reqSeq}`;
    }
    return candidate;
  }

  function postToParent(message) {
    const target = typeof window !== 'undefined' ? window.parent : null;
    if (!target || typeof target.postMessage !== 'function') {
      throw new BridgeError('Parent window bridge is unavailable.', 'bridge.no_parent');
    }
    const serialized = JSON.stringify(message);
    const byteLen = utf8ByteLength(serialized);
    if (byteLen > MAX_BRIDGE_BYTES) {
      throw new BridgeError(
        `Bridge payload (${Math.ceil(byteLen / 1024)} KiB) exceeds the 256 KiB limit.`,
        'bridge.payload_too_large',
        { byte_length: byteLen, max_bytes: MAX_BRIDGE_BYTES }
      );
    }
    target.postMessage(message, '*');
  }

  function rejectPending(requestId, err) {
    const entry = pending.get(requestId);
    if (!entry) return;
    pending.delete(requestId);
    clearTimeout(entry.timer);
    entry.reject(err);
  }

  function resolvePending(requestId, value) {
    const entry = pending.get(requestId);
    if (!entry) return;
    pending.delete(requestId);
    clearTimeout(entry.timer);
    entry.resolve(value);
  }

  function onMessage(event) {
    if (closed) return;
    if (typeof window === 'undefined' || event.source !== window.parent) {
      return;
    }
    const msg = event.data;
    if (!isPlainObject(msg)) return;
    if (msg.protocol !== BRIDGE_PROTOCOL || msg.version !== BRIDGE_VERSION) return;
    if (msg.app_id !== safeAppId) return;
    if (typeof msg.type !== 'string' || !msg.type.startsWith('host.')) return;

    const incomingNonce = extractNonce(msg);

    if (msg.type === 'host.init') {
      if (sessionNonce !== null && incomingNonce !== sessionNonce) {
        return;
      }
      if (incomingNonce !== null) {
        sessionNonce = incomingNonce;
      }
      ready = true;
      applyHostHints(msg);
      if (typeof handlers.onInit === 'function') {
        handlers.onInit(msg);
      }
      return;
    }

    if (sessionNonce !== null && incomingNonce !== sessionNonce) {
      return;
    }

    if (msg.type === 'host.invoke.result') {
      const requestId = msg.request_id;
      if (!isValidRequestId(requestId) || !pending.has(requestId)) return;
      try {
        const rawPayload = 'result' in msg ? msg.result : ('payload' in msg ? msg.payload : msg);
        if (msg.ok === false) {
          const errObj = isPlainObject(msg.error) ? msg.error : {};
          throw new BridgeError(
            errObj.message || msg.message || errObj.code || 'Tool invocation failed',
            errObj.code || msg.code || 'tool.error',
            errObj.details ?? msg.details ?? null
          );
        }
        const unwrapped = unwrapResponse(rawPayload);
        resolvePending(requestId, unwrapped);
      } catch (err) {
        const bridgeErr =
          err instanceof BridgeError
            ? err
            : new BridgeError(err?.message || 'Failed to parse host result', 'bridge.parse_error');
        rejectPending(requestId, bridgeErr);
      }
      return;
    }

    if (msg.type === 'host.invoke.error') {
      const requestId = msg.request_id;
      if (!isValidRequestId(requestId) || !pending.has(requestId)) return;
      const errObj = isPlainObject(msg.error) ? msg.error : {};
      const code = errObj.code || msg.code || 'host.invoke.error';
      const message =
        errObj.message ||
        (typeof msg.error === 'string' ? msg.error : null) ||
        msg.message ||
        `Host error (${code})`;
      const details = errObj.details ?? msg.details ?? null;
      rejectPending(requestId, new BridgeError(message, code, details));
      return;
    }

    if (msg.type === 'host.state.changed') {
      if (typeof handlers.onState === 'function') {
        handlers.onState(msg);
      }
      return;
    }

    if (msg.type === 'host.theme.changed') {
      applyHostHints(msg);
      if (typeof handlers.onTheme === 'function') {
        handlers.onTheme(msg);
      }
      return;
    }

    if (msg.type === 'host.viewport.changed') {
      applyHostHints(msg);
      if (typeof handlers.onViewport === 'function') {
        handlers.onViewport(msg);
      }
    }
  }

  function invoke(tool, args = {}, options = {}) {
    if (closed) {
      return Promise.reject(new BridgeError('Bridge connection is closed.', 'bridge.closed'));
    }
    if (typeof tool !== 'string' || !tool.trim()) {
      return Promise.reject(new BridgeError('Tool name must be a non-empty string.', 'bridge.invalid_tool'));
    }
    const requestId =
      options.requestId && isValidRequestId(options.requestId)
        ? options.requestId
        : makeRequestId(tool.slice(0, 8));

    const envelope = {
      protocol: BRIDGE_PROTOCOL,
      version: BRIDGE_VERSION,
      type: 'app.invoke',
      app_id: safeAppId,
      request_id: requestId,
      tool: tool.trim(),
      arguments: isPlainObject(args) ? args : {},
    };
    if (sessionNonce !== null) {
      envelope.session_nonce = sessionNonce;
    }

    const timeoutMs =
      typeof options.timeoutMs === 'number' && options.timeoutMs > 0
        ? options.timeoutMs
        : DEFAULT_INVOKE_TIMEOUT_MS;

    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        if (pending.has(requestId)) {
          pending.delete(requestId);
          reject(
            new BridgeError(
              `Timed out waiting for host response to "${envelope.tool}".`,
              'bridge.timeout',
              { tool: envelope.tool, request_id: requestId }
            )
          );
        }
      }, timeoutMs);

      pending.set(requestId, { resolve, reject, timer, tool: envelope.tool });

      try {
        postToParent(envelope);
      } catch (err) {
        pending.delete(requestId);
        clearTimeout(timer);
        reject(err instanceof BridgeError ? err : new BridgeError(err?.message || 'postMessage failed', 'bridge.post_failed'));
      }
    });
  }

  function requestState(extra = {}) {
    if (closed) return;
    const envelope = {
      protocol: BRIDGE_PROTOCOL,
      version: BRIDGE_VERSION,
      type: 'app.state.request',
      app_id: safeAppId,
      request_id: makeRequestId('state'),
    };
    if (isPlainObject(extra) && Object.keys(extra).length > 0) {
      envelope.payload = extra;
    }
    if (sessionNonce !== null) {
      envelope.session_nonce = sessionNonce;
    }
    try {
      postToParent(envelope);
    } catch (_err) {
      // Non-fatal if host is not attached yet.
    }
  }

  function disconnect() {
    if (closed) return;
    closed = true;
    if (typeof window !== 'undefined') {
      window.removeEventListener('message', onMessage);
    }
    for (const [reqId, entry] of pending.entries()) {
      clearTimeout(entry.timer);
      entry.reject(new BridgeError('Bridge disconnected.', 'bridge.disconnected'));
      pending.delete(reqId);
    }
  }

  if (typeof window !== 'undefined') {
    window.addEventListener('message', onMessage);
    try {
      postToParent({
        protocol: BRIDGE_PROTOCOL,
        version: BRIDGE_VERSION,
        type: 'app.ready',
        app_id: safeAppId,
      });
    } catch (_err) {
      // Allow standalone rendering without throwing during module startup.
    }
  }

  return {
    appId: safeAppId,
    invoke,
    requestState,
    disconnect,
    isReady: () => ready,
    getSessionNonce: () => sessionNonce,
  };
}
